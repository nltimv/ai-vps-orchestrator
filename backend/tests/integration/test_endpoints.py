"""RunPod endpoints change only when their settings do: each change is a new RunPod release, and its workers
start over (a FlashBoot-prepared worker is lost)."""

from __future__ import annotations

from urllib.parse import quote

import pytest
from sqlalchemy import text

from aivo.controller.common import get_offers
from aivo.providers.runpod.catalog import gpu_slug
from tests.integration.harness import Harness


def releases(rp) -> list:  # type: ignore[no-untyped-def]
    """Updates that make a new RunPod release (anything but the worker counts)."""
    return [u for u in rp.updates if u[1] != ["workers"]]


async def test_stock_moving_between_data_centers_changes_nothing_and_keep_ready_only_the_workers(env):
    async with Harness(env) as h:
        await h.setup_admin()
        a = (await h.client.post("/api/v1/jobs", json={"kind": "image", "prompt": "a fox", "quality": "draft"})).json()
        assert (await h.wait_job(a["id"]))["state"] == "succeeded"
        rp = h.runpod
        [ep] = rp.endpoints.values()
        size = ep.body["env"]["AIVO_GPU_TYPE"]
        assert size == "24gb"
        # every data center in the allowed countries, whether it has stock now or not; none elsewhere
        assert ep.body["dataCenterIds"] == ["EU-NL-1", "EU-RO-1", "EUR-IS-1"]
        sync = h.ctx.controller.housekeeping.endpoints.sync
        await sync()
        assert releases(rp) == []

        # its GPUs' stock moved from the Netherlands to Iceland, and one ran out
        rp.stock = {"NVIDIA GeForce RTX 4090": ["EUR-IS-1"], "NVIDIA RTX A5000": []}
        await get_offers(h.ctx, force=True)
        await sync()
        assert releases(rp) == [], "a stock change must not update the endpoint"

        r = await h.client.post(f"/api/v1/machines/gpus/{quote(size)}/keep-warm", json={"minutes": 30})
        assert r.status_code == 200, r.text
        assert releases(rp) == [] and ep.body["workers"]["min"] == 1 and ep.body["workers"]["max"] >= 1
        n = len(rp.updates)
        await sync()
        assert len(rp.updates) == n


async def test_an_endpoint_deleted_at_runpod_is_made_again_under_a_free_name(env):
    """RunPod keeps a deleted endpoint's name taken ("endpoint template names must be unique")."""
    async with Harness(env) as h:
        await h.setup_admin()
        body = {"kind": "image", "prompt": "a fox", "quality": "draft"}
        a = (await h.client.post("/api/v1/jobs", json=body)).json()
        assert (await h.wait_job(a["id"]))["state"] == "succeeded"
        rp = h.runpod
        [first] = rp.endpoints.values()
        name = first.body["name"]
        assert (await h.sql("SELECT name FROM gpu_endpoints"))[0][0] == name
        rp.endpoints.pop(first.id)  # deleted in the RunPod console
        await h.ctx.controller.housekeeping.endpoints.sync()
        b = (await h.client.post("/api/v1/jobs", json=body)).json()
        assert (await h.wait_job(b["id"]))["state"] == "succeeded", "the name being taken must not fail creations"
        [again] = rp.endpoints.values()
        assert again.body["name"] == f"{name}-2"
        assert (await h.sql("SELECT name FROM gpu_endpoints"))[0][0] == f"{name}-2"


async def test_an_existing_endpoint_keeps_its_name(env):
    """Endpoints made before aivo kept names (or under an older naming) aren't renamed."""
    async with Harness(env) as h:
        await h.setup_admin()
        a = (await h.client.post("/api/v1/jobs", json={"kind": "image", "prompt": "a fox", "quality": "draft"})).json()
        assert (await h.wait_job(a["id"]))["state"] == "succeeded"
        rp = h.runpod
        [ep] = rp.endpoints.values()
        ep.body["name"] = "aivo-older-name-cut-off-at-forty-charact"
        async with h.ctx.sessionmaker() as s, s.begin():
            await s.execute(text("UPDATE gpu_endpoints SET name = NULL, config_hash = 'from an older version'"))
        await h.ctx.controller.housekeeping.endpoints.sync()
        assert all("name" not in fields for _, fields in rp.updates), rp.updates
        assert (await h.sql("SELECT name FROM gpu_endpoints"))[0][0] == "aivo-older-name-cut-off-at-forty-charact"
        await h.ctx.controller.housekeeping.endpoints.sync()
        assert len(rp.updates) <= 1  # settled: the next sync sends nothing


async def peak_workers(h: Harness, until) -> int:  # type: ignore[no-untyped-def]
    """The most workers running at once (all sizes together) until ``until()`` is true."""
    import asyncio

    peak = 0
    while not await until():
        peak = max(peak, sum(len(e.workers) for e in h.runpod.endpoints.values()))
        await asyncio.sleep(0.02)
    return peak


async def test_the_worker_limit_follows_the_creations_across_sizes(env):
    """Three endpoints share the account's limit: a burst of pictures gets every worker, and a video that comes
    after gets one as soon as a picture's worker is free, never more than the limit at once."""
    from aivo.providers.runpod.fake import FakeRunPod

    rp = FakeRunPod(boot_seconds=env.fake_boot_seconds, job_seconds=1.0, max_workers_total=3)
    async with Harness(env, runpod=rp, settings={"max_workers": 3, "keep_warm_s": 5}) as h:
        await h.setup_admin()
        img = {"kind": "image", "prompt": "a cat", "quality": "draft", "enhance": False}
        video = {"kind": "video", "prompt": "waves", "quality": "draft", "model_id": "wan22-a14b", "enhance": False}
        ids = [(await h.client.post("/api/v1/jobs", json=img)).json()["id"] for _ in range(3)]
        ids.append((await h.client.post("/api/v1/jobs", json=video)).json()["id"])

        async def all_done() -> bool:
            rows = await h.sql("SELECT count(*) FROM jobs WHERE state IN ('succeeded', 'failed', 'cancelled')")
            return rows[0][0] == len(ids)

        peak = await peak_workers(h, all_done)
        done = [await h.wait_job(i) for i in ids]
        assert all(d["state"] == "succeeded" for d in done), [d["error"] for d in done]
        assert peak <= 3
        sizes = sorted(e.body["env"]["AIVO_GPU_TYPE"] for e in rp.endpoints.values())
        assert sizes == ["24gb", "48gb"]  # one endpoint per size, not per GPU type
        assert h.ctx.endpoint_state.worker_cap is None  # RunPod never had to refuse more workers
        assert all(u[1] == ["workers"] for u in rp.updates)  # sharing changes only the worker counts


@pytest.mark.parametrize("clamps", [False, True], ids=["refuses", "sets-fewer"])
async def test_a_lower_limit_at_runpod_is_learned_and_creations_still_finish(env, clamps):
    """Over the account's limit, RunPod refuses the change, or (it isn't known which) sets fewer than asked."""
    from aivo.providers.runpod.fake import FakeRunPod

    rp = FakeRunPod(boot_seconds=env.fake_boot_seconds, job_seconds=2.0, max_workers_total=2, quota_clamps=clamps)
    async with Harness(env, runpod=rp, settings={"max_workers": 10}) as h:
        await h.setup_admin()
        img = {"kind": "image", "prompt": "a cat", "quality": "draft", "enhance": False}
        ids = [(await h.client.post("/api/v1/jobs", json=img)).json()["id"] for _ in range(4)]
        done = [await h.wait_job(i, timeout=60) for i in ids]
        assert all(d["state"] == "succeeded" for d in done), [d["error"] for d in done]
        assert h.ctx.endpoint_state.worker_cap == 2
        gpus = (await h.client.get("/api/v1/machines")).json()
        assert gpus["worker_cap"] == 2 and gpus["max_workers"] == 10  # the GPUs page says why fewer run


async def test_endpoints_from_before_sizes_go_once_nothing_runs_on_them(env):
    async with Harness(env) as h:
        await h.setup_admin()
        a = (await h.client.post("/api/v1/jobs", json={"kind": "image", "prompt": "a fox", "quality": "draft"})).json()
        await h.wait_job(a["id"])
        rp = h.runpod
        body = {
            "name": "aivo-old-l40s",
            "type": "QUEUE",
            "gpu": {"pools": ["ADA_48_PRO"]},
            "workers": {"min": 0, "max": 2},
            "env": {"AIVO_DEPLOYMENT_ID": str(h.ctx.deployment_id), "AIVO_GPU_TYPE": "NVIDIA L40S"},
        }
        old = (await rp.create_endpoint(body))["id"]
        async with h.ctx.sessionmaker() as s, s.begin():  # an endpoint per GPU type, with a creation running on it
            row_id = (
                await s.execute(
                    text(
                        "INSERT INTO gpu_endpoints (id, gpu_type, gpu_name, runpod_id, status, flashboot, vram_gb, "
                        "price_hourly) VALUES (gen_random_uuid(), 'NVIDIA L40S', 'L40S', :r, 'ready', true, 48, 1.91) "
                        "RETURNING id"
                    ),
                    {"r": old},
                )
            ).scalar()
            await s.execute(
                text("UPDATE jobs SET endpoint_id = :e, state = 'running' WHERE id = :j"), {"e": row_id, "j": a["id"]}
            )
        sync = h.ctx.controller.housekeeping.endpoints.sync
        await sync()
        assert old in rp.endpoints  # kept while a creation runs on it
        async with h.ctx.sessionmaker() as s, s.begin():
            await s.execute(text("UPDATE jobs SET state = 'succeeded' WHERE id = :j"), {"j": a["id"]})
        await sync()
        assert old not in rp.endpoints and old in rp.deleted
        assert (await h.sql("SELECT count(*) FROM gpu_endpoints WHERE gpu_type = 'NVIDIA L40S'"))[0][0] == 0


async def test_endpoints_from_before_sizes_holding_the_whole_limit_make_room(env):
    """After the upgrade, the old per-type endpoints hold the account's whole worker limit. RunPod deletes an
    endpoint only once its workers are 0: aivo must lower them first, or the size endpoints never get a worker."""
    from aivo.providers.runpod.fake import FakeRunPod

    rp = FakeRunPod(boot_seconds=env.fake_boot_seconds, job_seconds=0.5, max_workers_total=4)
    async with Harness(env, runpod=rp, settings={"max_workers": 4}) as h:
        await h.setup_admin()
        for gpu in ("NVIDIA L40S", "NVIDIA GeForce RTX 4090"):
            body = {
                "name": f"aivo-old-{gpu_slug(gpu)}",
                "type": "QUEUE",
                "gpu": {"pools": ["ADA_48_PRO"]},
                "workers": {"min": 0, "max": 2},
                "env": {"AIVO_DEPLOYMENT_ID": str(h.ctx.deployment_id), "AIVO_GPU_TYPE": gpu},
            }
            old = (await rp.create_endpoint(body))["id"]
            async with h.ctx.sessionmaker() as s, s.begin():
                await s.execute(
                    text(
                        "INSERT INTO gpu_endpoints (id, gpu_type, gpu_name, runpod_id, status, flashboot, vram_gb, "
                        "price_hourly) VALUES (gen_random_uuid(), :g, :g, :r, 'ready', true, 48, 1.91)"
                    ),
                    {"g": gpu, "r": old},
                )
        a = (await h.client.post("/api/v1/jobs", json={"kind": "image", "prompt": "a fox", "quality": "draft"})).json()
        assert (await h.wait_job(a["id"], timeout=30))["state"] == "succeeded"
        assert all(e.body["env"]["AIVO_GPU_TYPE"] in ("24gb", "48gb", "80gb") for e in rp.endpoints.values())
        assert (await h.sql("SELECT count(*) FROM gpu_endpoints WHERE gpu_type LIKE 'NVIDIA%'"))[0][0] == 0


async def test_an_endpoint_being_made_is_not_swept_away_as_left_over(env):
    """Housekeeping removes endpoints of this deployment that aivo doesn't know. One that RunPod just made, but
    whose record isn't saved yet (another task or process is still at it), must not count as left over."""
    import asyncio

    async with Harness(env) as h:
        await h.setup_admin()
        rp = h.runpod
        made = asyncio.Event()
        create = rp.create_endpoint

        async def slow_create(body):  # type: ignore[no-untyped-def]
            out = await create(body)
            made.set()
            await asyncio.sleep(0.5)  # the endpoint exists at RunPod; aivo hasn't saved it yet
            return out

        rp.create_endpoint = slow_create
        a = (await h.client.post("/api/v1/jobs", json={"kind": "image", "prompt": "a fox", "quality": "draft"})).json()
        await asyncio.wait_for(made.wait(), 20)
        await h.ctx.controller.housekeeping.endpoints.sync()  # right then
        assert rp.deleted == [], "a new endpoint was deleted as left over"
        assert (await h.wait_job(a["id"]))["state"] == "succeeded"


async def test_workers_held_outside_aivo_are_explained_and_creations_start_once_freed(env):
    """Another endpoint on the RunPod account holds the whole worker limit: the creation waits, the GPUs page says
    why, and it starts once that endpoint's workers are freed. Then the size keeps one worker allowed."""
    import asyncio

    from aivo.controller.endpoints import SHARE_NOTE
    from aivo.providers.runpod.fake import FakeRunPod

    rp = FakeRunPod(boot_seconds=env.fake_boot_seconds, job_seconds=0.5, max_workers_total=2)
    async with Harness(env, runpod=rp, settings={"max_workers": 2}) as h:
        await h.setup_admin()
        other = {"name": "not-aivo", "type": "QUEUE", "gpu": {"pools": ["ADA_24"]}, "workers": {"min": 0, "max": 2}}
        other_id = (await rp.create_endpoint({**other, "env": {}}))["id"]
        a = (await h.client.post("/api/v1/jobs", json={"kind": "image", "prompt": "a fox", "quality": "draft"})).json()
        notes: list[str] = []
        for _ in range(200):
            gpus = (await h.client.get("/api/v1/machines")).json()["gpus"]
            notes = [g["error"] for g in gpus if g["error"]]
            if notes:
                break
            await asyncio.sleep(0.05)
        assert notes and notes[0].startswith(SHARE_NOTE), notes
        assert (await h.client.get(f"/api/v1/jobs/{a['id']}")).json()["state"] == "assigned"  # still waiting

        rp.endpoints[other_id].body["workers"]["max"] = 0  # freed in the RunPod console
        await h.ctx.controller.housekeeping.endpoints.sync()
        assert (await h.wait_job(a["id"], timeout=30))["state"] == "succeeded"
        gpus = (await h.client.get("/api/v1/machines")).json()["gpus"]
        assert [g["error"] for g in gpus] == [None]
        await h.ctx.controller.housekeeping.endpoints.sync()
        [ep] = [e for e in rp.endpoints.values() if e.id != other_id]
        assert ep.body["workers"]["max"] >= 1  # the minimum: the next creation starts a worker without a change
