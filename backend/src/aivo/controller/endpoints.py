"""One RunPod queue-based endpoint per GPU size (providers/runpod/sizes.py), each on several GPU pools: created on
first use, kept in step with the settings.

An endpoint costs nothing while no worker runs, and RunPod keeps a worker prepared on a host for it, so
endpoints are kept rather than deleted. RunPod's queue starts workers when jobs wait (up to the endpoint's max
workers), gives each one job at a time, and stops a worker after it waited ``keep_warm_s`` for a next job.

RunPod's account limit counts the max workers of all endpoints together. aivo shares "GPUs at the same time"
(``max_workers``) out among the sizes by demand (share_workers), and changes only the endpoints' worker counts for
that: such an update makes no new RunPod release, so no worker starts over.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from aivo.config import RuntimeSettings
from aivo.context import AppContext
from aivo.controller.common import get_offers, offer_for, utcnow
from aivo.db.models import GpuEndpoint, Instance, Job
from aivo.providers.base import ConfigError, GpuOffer, QuotaError
from aivo.providers.runpod.catalog import gpu_slug
from aivo.providers.runpod.sizes import BY_ID

log = logging.getLogger(__name__)
# "This account's plan allows 3 endpoints with FlashBoot; turn it off for this endpoint or upgrade the plan."
FLASHBOOT_LIMIT = re.compile(r"endpoints with flashboot|flashboot.*(plan|limit)", re.IGNORECASE)
# "endpoint template names must be unique. check that you do not already have an endpoint with a similar
# template." RunPod never frees a name: not when the endpoint is renamed, nor when it's deleted.
NAME_TAKEN = re.compile(r"names? must be unique|similar template", re.IGNORECASE)

ACTIVE = ("assigned", "preparing", "running", "fetching")
ON_A_WORKER = ("preparing", "running", "fetching")
CAP_KEEP_S = 3600  # how long a worker limit RunPod enforced is kept before the setting is tried again
ORPHAN_GRACE_S = 600  # an endpoint of this deployment that aivo doesn't know is left alone this long after it's made
SHARE_NOTE = "RunPod allowed no more workers for this size"  # starts the GPUs page note while that's so
# every size's endpoint allows at least this many workers, so its next creation starts a worker without a change
# first. Nothing is billed for it while no worker runs; it only holds that many of the account's limit.
MIN_WORKERS = 1


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


@dataclass
class SizeLoad:
    """What one GPU size's endpoint needs workers for right now."""

    key: str
    busy: int = 0  # creations on a worker: never taken away
    waiting: list[datetime] = field(default_factory=list)  # submitted creations no worker has yet (when)
    idle: int = 0  # workers waiting for a next creation (kept while there's room: no cold start)
    ready: int = 0  # workers kept on ("Keep one ready")


def share_workers(limit: int, loads: list[SizeLoad], floor: int = 0) -> dict[str, int]:
    """Each size's max workers, together at most ``limit`` (unless more are busy than that already).

    In order: workers busy on a creation or kept ready, and at least ``floor`` for each size (MIN_WORKERS); then
    waiting creations, oldest first, whatever size they need; then idle workers. Waiting creations and idle
    workers first use what a size's floor allows beyond its busy and kept-ready workers.
    """
    out: dict[str, int] = {}
    room: dict[str, int] = {}  # allowed by the floor, not used by busy or kept-ready workers
    for ld in loads:
        out[ld.key] = max(ld.busy + ld.ready, floor)
        room[ld.key] = out[ld.key] - ld.busy - ld.ready
    free = limit - sum(out.values())
    for _, key in sorted((t, ld.key) for ld in loads for t in ld.waiting):
        if room[key] > 0:
            room[key] -= 1
        elif free > 0:
            out[key] += 1
            free -= 1
    for ld in loads:
        # idle workers that no waiting creation will use, beyond what the floor allows
        extra = max(0, ld.idle - len(ld.waiting) - ld.ready - room[ld.key])
        give = min(extra, max(free, 0))
        out[ld.key] += give
        free -= give
    return out


def differs(want: Any, have: Any) -> bool:
    """Whether the live endpoint's value ``have`` differs from ``want``. RunPod adds fields of its own (e.g.
    ``gpu.minCudaVersion``), so only what aivo sets is compared; lists of names in any order count as equal."""
    if isinstance(want, dict):
        return not isinstance(have, dict) or any(differs(v, have.get(k)) for k, v in want.items())
    if isinstance(want, list):
        if not isinstance(have, list) or len(want) != len(have):
            return True
        if all(not isinstance(x, (dict, list)) for x in want):
            return sorted(map(str, want)) != sorted(map(str, have))
        return any(differs(a, b) for a, b in zip(want, have, strict=True))
    if isinstance(want, (int, float)) and not isinstance(want, bool) and isinstance(have, (int, float)):
        return float(want) != float(have)
    return bool(want != have)


class EndpointManager:
    def __init__(self, app: AppContext):
        self.app = app

    def _lock(self, key: str) -> asyncio.Lock:
        """Shared by every EndpointManager of this process (the job runner's and housekeeping's)."""
        lock: asyncio.Lock = self.app.endpoint_state.locks.setdefault(key, asyncio.Lock())
        return lock

    def name_for(self, gpu_type: str) -> str:
        return f"aivo-{str(self.app.deployment_id)[:8]}-{gpu_slug(gpu_type)}"

    def desired(
        self,
        gpu_type: str,
        rs: RuntimeSettings,
        *,
        warm: bool,
        flashboot: bool = True,
        name: str | None = None,
        max_workers: int | None = None,
    ) -> dict[str, Any]:
        """The endpoint for GPU size ``gpu_type``. ``max_workers``: its share of the worker limit right now (None:
        MIN_WORKERS, as a new endpoint gets)."""
        env = self.app.env
        gpus = self.app.gpus
        share = MIN_WORKERS if max_workers is None else max_workers
        body: dict[str, Any] = {
            "name": name or self.name_for(gpu_type),
            "type": "QUEUE",
            "image": env.worker_image,
            "gpu": gpus.gpu_selection(gpu_type, rs.denied_sizes),
            "workers": {
                "min": 1 if warm else 0,
                "max": max(1, share) if warm else share,
                "idleTimeout": max(5, min(3600, rs.keep_warm_s)),
                "initTimeout": 1800,
            },
            # add a worker as soon as a job waits a second: each waiting job gets its own worker (up to max)
            "scaling": {"type": "QUEUE_DELAY", "queueDelay": 1},
            "disk": env.runpod_disk_gb,
            "env": {
                "AIVO_DEPLOYMENT_ID": str(self.app.deployment_id),
                "AIVO_GPU_TYPE": gpu_type,
            },
            # the longest a job may run on a worker: the creation itself plus downloading the model
            "timeout": (rs.job_timeout_s + 1200) * 1000,
            # quicker cold starts; RunPod plans allow it on a few endpoints only (see FLASHBOOT_LIMIT)
            "flashboot": "FLASHBOOT" if flashboot else "OFF",
        }
        dcs = gpus.data_centers(gpu_type)
        if dcs:
            body["dataCenterIds"] = dcs
        if env.runpod_global_volume_id:
            # any data center; sending both lists switches an endpoint that had a network volume
            body["mounts"] = {"network": [], "global": [{"volumeId": env.runpod_global_volume_id}]}
            body["env"]["AIVO_VOLUME_KIND"] = "global"  # the worker keeps working copies on its own disk
        elif env.runpod_network_volume_id:
            body["mounts"] = {"global": [], "network": [{"volumeId": env.runpod_network_volume_id}]}
        return body

    @staticmethod
    def config_hash(body: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    async def ensure(self, offer: GpuOffer) -> GpuEndpoint:
        """The endpoint for this GPU size, created or updated if needed. Raises ProviderError."""
        gpu_type = offer.size_slug
        if gpu_type not in BY_ID:
            raise ConfigError(f"unknown GPU size {gpu_type}")
        # also the sharing lock: its share must not change meanwhile, or a stale one is sent or saved
        async with self._lock(gpu_type), self._lock("share"):
            app = self.app
            rs = await app.runtime()
            if not app.gpus.types:
                await get_offers(app, force=True)
            async with app.sessionmaker() as s, s.begin():
                row = (
                    await s.execute(select(GpuEndpoint).where(GpuEndpoint.gpu_type == gpu_type).with_for_update())
                ).scalar_one_or_none()
                if row is None:
                    row = GpuEndpoint(
                        gpu_type=gpu_type, gpu_name=offer.gpu_model[:64], status="creating", flashboot=True
                    )
                    s.add(row)
                row.gpu_class = offer.gpu_class
                row.vram_gb = offer.vram_gb
                row.price_hourly = offer.price_hourly
                warm = row.keep_warm_until is not None and row.keep_warm_until > utcnow()
                runpod_id, old_hash, flashboot = row.runpod_id, row.config_hash, row.flashboot is not False
                name, share = row.name, row.max_workers
            body = self.desired(gpu_type, rs, warm=warm, flashboot=flashboot, name=name, max_workers=share)
            h = self.config_hash(body)
            error: str | None = None
            try:
                for attempt in range(3):
                    try:
                        runpod_id = await self._apply(runpod_id, old_hash, body, h, gpu_type)
                        break
                    except Exception as e:
                        if attempt == 2:
                            raise
                        if flashboot and FLASHBOOT_LIMIT.search(str(e)):
                            # the plan's FlashBoot endpoints are taken: this one starts without it
                            log.info("RunPod allows no more FlashBoot endpoints; %s goes without (%s)", gpu_type, e)
                            flashboot = False
                        elif isinstance(e, QuotaError) and share != 0 and not warm:
                            # other endpoints hold the account's whole worker limit: start with none allowed;
                            # sharing gives it its workers once some are free
                            log.info("RunPod allows no more workers now (%s); %s starts with none", e, gpu_type)
                            share = 0
                        else:
                            raise
                        body = self.desired(gpu_type, rs, warm=warm, flashboot=flashboot, name=name, max_workers=share)
                        h = self.config_hash(body)
                h = self.config_hash(body)  # with the name the endpoint has at RunPod
            except Exception as e:
                error = str(e)[:1000]
                raise
            finally:
                async with app.sessionmaker() as s, s.begin():
                    row = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.gpu_type == gpu_type))).scalar_one()
                    row.flashboot = flashboot
                    if error is None:
                        row.runpod_id, row.config_hash, row.status, row.error = runpod_id, h, "ready", None
                        row.name, row.max_workers = body["name"], body["workers"]["max"]
                        row.last_used_at = utcnow()
                    else:
                        row.status, row.error = ("error" if not row.runpod_id else row.status), error
            async with app.sessionmaker() as s:
                return (await s.execute(select(GpuEndpoint).where(GpuEndpoint.gpu_type == gpu_type))).scalar_one()

    async def _apply(
        self, runpod_id: str | None, old_hash: str | None, body: dict[str, Any], h: str, gpu_type: str
    ) -> str:
        """Create the endpoint, or update it when its configuration changed. Returns its RunPod id; ``body["name"]``
        ends up as the name the endpoint has at RunPod.

        An update sends only the settings that differ from the live endpoint: each update makes a new RunPod
        release, and its workers start over. The name is never changed (a rename frees nothing at RunPod).
        """
        app = self.app
        if runpod_id and old_hash != h:
            live = await app.runpod.get_endpoint(runpod_id)
            if live is None:
                runpod_id = None
            else:
                body["name"] = live.get("name") or body["name"]
                changed = {k: v for k, v in body.items() if k not in ("type", "name") and differs(v, live.get(k))}
                if changed:
                    log.info("updating RunPod endpoint %s for %s: %s", runpod_id, gpu_type, ", ".join(sorted(changed)))
                    await app.runpod.update_endpoint(runpod_id, changed)
        if not runpod_id:
            base = self.name_for(gpu_type)  # a kept name belonged to an endpoint that's gone; RunPod keeps it taken
            for n in range(1, 10):
                body["name"] = base if n == 1 else f"{base}-{n}"
                try:
                    created = await app.runpod.create_endpoint(body)
                    break
                except Exception as e:
                    if not NAME_TAKEN.search(str(e)):
                        raise
                    # an endpoint of that name existed once (deleted or renamed since): RunPod keeps the name
                    log.info("RunPod endpoint name %s is taken; trying another", body["name"])
            else:
                raise ConfigError(f"RunPod refused every endpoint name tried for {gpu_type} (all taken)")
            runpod_id = str(created.get("id") or "")
            if not runpod_id:
                raise ConfigError(f"RunPod did not return an endpoint id: {created}")
            log.info("created RunPod endpoint %s (%s) for %s", runpod_id, body["name"], gpu_type)
        return runpod_id

    async def set_keep_warm(self, gpu_type: str, minutes: int) -> GpuEndpoint:
        """Keep one worker of this GPU size running (billed continuously) for a while, or stop doing so."""
        async with self.app.sessionmaker() as s, s.begin():
            row = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.gpu_type == gpu_type))).scalar_one()
            row.keep_warm_until = utcnow() + timedelta(minutes=minutes) if minutes > 0 else None
        offers = await get_offers(self.app)
        offer = offer_for(offers, gpu_type)
        if offer is None:
            raise ConfigError(f"{gpu_type} is not offered right now")
        ep = await self.ensure(offer)
        await self.rebalance()
        return ep

    async def sync(self) -> None:
        """Keep endpoints in step: settings or a new release changed (new config), keep-warm ended, or RunPod
        lowered an endpoint's workers after days without use. Removes endpoints from before GPU sizes once
        nothing runs on them, and this deployment's endpoints aivo no longer knows. Then shares the workers out.

        Changes reach RunPod only when an endpoint's own settings changed, and only the fields that differ: on
        RunPod (Nov 2026), changing the GPU, data centers, image or environment makes a new release whose
        workers start over, while worker counts and timeouts change without one."""
        app = self.app
        await self.retire_old()
        async with app.sessionmaker() as s:
            rows = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.gpu_type.in_(BY_ID)))).scalars().all()
            busy = set(
                (await s.execute(select(Job.endpoint_id).where(Job.state.in_(ACTIVE), Job.endpoint_id.is_not(None))))
                .scalars()
                .all()
            )
        rs = await app.runtime()
        try:
            offers = await get_offers(app)
        except Exception as e:
            log.info("endpoint sync skipped: %s", e)
            return
        for row in rows:
            if not row.runpod_id:
                continue
            offer = offer_for(offers, row.gpu_type)
            if offer is None:
                continue
            warm = row.keep_warm_until is not None and row.keep_warm_until > utcnow()
            try:
                want = self.desired(
                    row.gpu_type, rs, warm=warm, flashboot=row.flashboot, name=row.name, max_workers=row.max_workers
                )
                if self.config_hash(want) != row.config_hash and row.id not in busy:
                    await self.ensure(offer)
                    continue
                async with self._lock("share"):  # the share isn't changed meanwhile
                    live = await app.runpod.get_endpoint(row.runpod_id)
                    async with app.sessionmaker() as s, s.begin():
                        r = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.id == row.id))).scalar_one()
                        if live is None:  # deleted in the RunPod console: made again on next use
                            r.runpod_id, r.config_hash, r.status = None, None, "creating"
                            r.name = None  # a new one gets the usual name if RunPod has it free, or a numbered one
                            r.max_workers = None
                            continue
                        have = (live.get("workers") or {}).get("max")
                        if have is not None and int(have) != r.max_workers:
                            # RunPod changed it (it lowers the workers of endpoints unused for days, and to 0 after
                            # a week): share again from there
                            log.info("%s: RunPod has %s max worker(s), aivo had %s", r.gpu_type, have, r.max_workers)
                            r.max_workers = int(have)
            except Exception as e:
                log.warning("could not sync endpoint %s: %s", row.gpu_type, e)
        await self.rebalance()
        async with app.sessionmaker() as s:
            known = set(
                (await s.execute(select(GpuEndpoint.runpod_id).where(GpuEndpoint.runpod_id.is_not(None)))).scalars()
            )
        await self._delete_orphans(known)

    async def retire_old(self) -> int:
        """Remove endpoints from before GPU sizes (one per GPU type) once no creation runs on them: their max
        workers count against the account's limit. Returns how many are left."""
        app = self.app
        async with app.sessionmaker() as s:
            old = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.gpu_type.not_in(BY_ID)))).scalars().all()
            busy = set(
                (await s.execute(select(Job.endpoint_id).where(Job.state.in_(ACTIVE), Job.endpoint_id.is_not(None))))
                .scalars()
                .all()
            )
        left = 0
        for row in old:
            if row.id in busy:
                left += 1
                continue
            try:
                if row.runpod_id:
                    await self._remove(row.runpod_id)
                    log.info("removed RunPod endpoint %s for %s: aivo uses GPU sizes now", row.runpod_id, row.gpu_type)
            except Exception as e:
                log.warning("could not remove endpoint %s (%s): %s", row.runpod_id, row.gpu_type, e)
                async with app.sessionmaker() as s, s.begin():
                    r = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.id == row.id))).scalar_one_or_none()
                    if r is not None:
                        r.error = f"Couldn't remove this old endpoint at RunPod (aivo keeps trying): {e}"[:1000]
                left += 1
                continue
            async with app.sessionmaker() as s, s.begin():
                r = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.id == row.id))).scalar_one_or_none()
                if r is not None:
                    await s.delete(r)
        return left

    async def loads(self) -> tuple[list[GpuEndpoint], list[SizeLoad]]:
        app = self.app
        now = utcnow()
        async with app.sessionmaker() as s:
            rows = list(
                (
                    await s.execute(
                        select(GpuEndpoint).where(GpuEndpoint.gpu_type.in_(BY_ID), GpuEndpoint.runpod_id.is_not(None))
                    )
                )
                .scalars()
                .all()
            )
            rows.sort(key=lambda r: list(BY_ID).index(r.gpu_type))  # smallest size first: the same order every time
            ids = [r.id for r in rows]
            jobs = (
                await s.execute(
                    select(Job.endpoint_id, Job.state, Job.submitted_at, Job.runpod_job_id).where(
                        Job.state.in_(ACTIVE), Job.endpoint_id.in_(ids)
                    )
                )
            ).all()
            idle = dict(
                (
                    await s.execute(
                        select(Instance.endpoint_id, func.count())
                        .where(Instance.provider == "runpod", Instance.state == "ready", Instance.endpoint_id.in_(ids))
                        .group_by(Instance.endpoint_id)
                    )
                ).all()
            )
        by_id = {
            r.id: SizeLoad(
                key=str(r.id),
                idle=int(idle.get(r.id, 0)),
                ready=1 if r.keep_warm_until is not None and r.keep_warm_until > now else 0,
            )
            for r in rows
        }
        for ep_id, state, submitted, rp_job in jobs:
            ld = by_id[ep_id]
            if state in ON_A_WORKER:
                ld.busy += 1
            elif rp_job is not None:  # in RunPod's queue: it needs a worker
                ld.waiting.append(submitted or now)
        return rows, list(by_id.values())

    async def rebalance(self) -> None:
        """Share the worker limit out among the sizes (share_workers), lowering before raising so the total never
        goes over. Only the worker counts change: no new RunPod release."""
        app = self.app
        st = app.endpoint_state
        async with self._lock("share"):
            rs = await app.runtime()
            old_left = await self.retire_old()
            rows, loads = await self.loads()
            if not rows:
                return
            if st.worker_cap is not None and time.monotonic() > st.worker_cap_until:
                st.worker_cap = None
            limit = max(1, rs.max_workers if st.worker_cap is None else min(rs.max_workers, st.worker_cap))
            target = share_workers(limit, loads, floor=MIN_WORKERS)
            have = {str(r.id): r.max_workers if r.max_workers is not None else MIN_WORKERS for r in rows}
            for row in sorted(rows, key=lambda r: target[str(r.id)] - have[str(r.id)]):  # lower first
                key = str(row.id)
                if target[key] == have[key]:
                    continue
                warm = row.keep_warm_until is not None and row.keep_warm_until > utcnow()

                def body_for(n: int, row: GpuEndpoint = row, warm: bool = warm) -> dict[str, Any]:
                    return self.desired(
                        row.gpu_type, rs, warm=warm, flashboot=row.flashboot, name=row.name, max_workers=n
                    )

                rid = str(row.runpod_id)
                want = body_for(target[key])["workers"]["max"]
                refused: str | None = None
                try:
                    got: int | None = await self._ask(rid, body_for(target[key]))
                    if got is not None and got < want:  # accepted, but RunPod kept fewer than asked
                        refused = f"RunPod set {got} max worker(s) when asked for {want}"
                except QuotaError as e:
                    got, refused = None, str(e)
                except Exception as e:
                    log.warning("could not change the workers of %s: %s", row.gpu_type, e)
                    if target[key] > have[key]:
                        await self._note(row, f"{SHARE_NOTE}: {e}")
                    continue
                if refused is None:
                    have[key] = want
                    await self._keep_share(row, body_for(target[key]))
                    continue
                if got is None:  # refused outright: as many as RunPod accepts, one step down at a time
                    for n in range(target[key] - 1, have[key], -1):
                        try:
                            said = await self._ask(rid, body_for(n))
                        except QuotaError:
                            continue
                        got = body_for(n)["workers"]["max"] if said is None else said
                        break
                if got is not None and got != have[key]:
                    have[key] = got
                    await self._keep_share(row, body_for(got))
                log.warning("RunPod allowed no more workers for %s (%s at most): %s", row.gpu_type, have[key], refused)
                if target[key] > have[key]:
                    await self._note(
                        row,
                        f"{SHARE_NOTE}: {refused}. Its creations wait until a worker of another size is free, or "
                        "until endpoints outside aivo free some of your RunPod account's workers.",
                    )
                if not old_left:  # endpoints from before sizes hold part of the limit: don't learn from that
                    st.worker_cap, st.worker_cap_until = sum(have.values()), time.monotonic() + CAP_KEEP_S
                    log.warning("RunPod allows %s workers at the same time on this account", st.worker_cap)
                break

    async def _ask(self, runpod_id: str, body: dict[str, Any]) -> int | None:
        """Send an endpoint's worker settings. Returns the max workers RunPod says it has now (None: not said)."""
        resp = await self.app.runpod.update_endpoint(runpod_id, {"workers": body["workers"]})
        got = ((resp or {}).get("workers") or {}).get("max")
        return None if got is None else int(got)

    async def _keep_share(self, row: GpuEndpoint, body: dict[str, Any]) -> None:
        async with self.app.sessionmaker() as s, s.begin():
            r = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.id == row.id))).scalar_one()
            r.max_workers, r.config_hash = body["workers"]["max"], self.config_hash(body)
            if r.error and r.error.startswith(SHARE_NOTE):
                r.error = None
        log.info("%s: %s worker(s) at most", row.gpu_type, body["workers"]["max"])

    async def _note(self, row: GpuEndpoint, message: str) -> None:
        """Shown on the GPUs page (admins): why this size gets no more workers."""
        async with self.app.sessionmaker() as s, s.begin():
            r = (await s.execute(select(GpuEndpoint).where(GpuEndpoint.id == row.id))).scalar_one()
            r.error = message[:1000]

    async def _delete_orphans(self, known: set[str]) -> None:
        dep = str(self.app.deployment_id)
        try:
            endpoints = await self.app.runpod.list_endpoints()
        except Exception as e:
            log.info("could not list RunPod endpoints: %s", e)
            return
        now = utcnow()
        for ep in endpoints:
            env = ep.get("env") or {}
            if env.get("AIVO_DEPLOYMENT_ID") != dep or str(ep.get("id")) in known:
                continue
            made = _when(ep.get("createdAt"))
            if made is not None and (now - made).total_seconds() < ORPHAN_GRACE_S:
                # just made: its record may not be saved yet (another task or process is still creating it)
                continue
            log.warning("deleting RunPod endpoint %s (%s): aivo no longer uses it", ep.get("id"), ep.get("name"))
            try:
                await self._remove(str(ep["id"]))
            except Exception as e:
                log.warning("could not delete endpoint %s: %s", ep.get("id"), e)

    async def _remove(self, runpod_id: str) -> None:
        """Delete an endpoint at RunPod. RunPod deletes one only once its min and max workers are 0, so they're
        lowered first: that also gives its share of the account's worker limit back, even if the delete fails."""
        app = self.app
        live = await app.runpod.get_endpoint(runpod_id)
        if live is None:
            return
        workers = live.get("workers") or {}
        if workers.get("min") or workers.get("max"):
            await app.runpod.update_endpoint(runpod_id, {"workers": {**workers, "min": 0, "max": 0}})
        await app.runpod.delete_endpoint(runpod_id)
