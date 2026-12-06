"""RunPod's Serverless GPU types as aivo offers (price per hour of worker time, memory, stock)."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable
from typing import Any

from aivo.config import EnvSettings
from aivo.providers.base import ConfigError, GpuOffer, RegionMeta
from aivo.providers.regions import region_meta, register_regions
from aivo.providers.runpod.api import RunPodAPI
from aivo.providers.runpod.sizes import BY_ID, SIZES, GpuSize

log = logging.getLogger(__name__)

# RunPod GPU names -> aivo GPU classes (catalog/gpu_classes.yaml), most specific first
_GPU_CLASSES: list[tuple[str, str]] = [
    (r"h200", "h200"),
    (r"h100", "h100"),
    (r"b200", "b200"),
    (r"a100", "a100"),
    (r"pro 6000|pro6000", "rtxpro6000"),
    (r"6000 ada", "rtx6000ada"),
    (r"l40s", "l40s"),
    (r"\bl40\b", "l40"),
    (r"a6000", "a6000"),
    (r"\ba40\b", "a40"),
    (r"5090", "rtx5090"),
    (r"4090", "rtx4090"),
    (r"3090", "rtx3090"),
    (r"a5000", "a5000"),
    (r"a4500", "a4500"),
    (r"a4000", "a4000"),
    (r"4000 ada", "rtx4000ada"),
    (r"\bl4\b", "l4"),
]


def gpu_class_of(*names: str | None) -> str | None:
    for n in names:
        low = (n or "").lower()
        for pattern, cls in _GPU_CLASSES:
            if re.search(pattern, low):
                return cls
    return None


def dc_country(dc_id: str) -> str | None:
    """The country of a RunPod data center, from its id: EU-NL-1 -> NL, EUR-IS-2 -> IS, US-CA-2 -> US (California),
    CA-MTL-1 -> CA. RunPod's data center list has no country field."""
    parts = dc_id.upper().split("-")
    if len(parts) < 2:
        return None
    if parts[0] in ("US", "CA"):
        return parts[0]
    if len(parts[1]) == 2:
        return parts[1]
    return parts[0] if len(parts[0]) == 2 else None


SLUG_MAX = 40


def gpu_slug(type_id: str) -> str:
    """Short name for endpoint names: "NVIDIA RTX 6000 Ada Generation" -> "rtx-6000-ada-generation".

    Too long a name loses middle words, longest first, rather than its end: cutting it off gave both
    "RTX PRO 6000 Blackwell Server Edition MIG 1g.24gb" and "... MIG 2g.48gb" the same name.
    """
    s = re.sub(r"^nvidia\s+(geforce\s+)?", "", type_id.lower())
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w]
    while len("-".join(words)) > SLUG_MAX and len(words) > 4:
        middle = range(2, len(words) - 2)
        words.pop(max(middle, key=lambda i: (len(words[i]), i)))
    return "-".join(words)[:SLUG_MAX].strip("-") or "gpu"


CATALOG_MAX_AGE_S = 3600  # the full GPU list and the data center list change rarely


class GpuCatalog:
    """Fetches RunPod's GPU types and offers GPU sizes (sizes.py): one endpoint each, on several GPU pools.

    An endpoint's settings must not follow stock: every change makes a new RunPod release, and its workers start
    over. So a size's GPU types come from the full catalog (the country-filtered one lists only types with stock
    right now), and endpoints may use every data center in the allowed countries (RunPod starts workers only where
    there is stock anyway). Stock only decides whether a size is available and its likely price.
    """

    def __init__(self, api: RunPodAPI, env: EnvSettings):
        self.api = api
        self.env = env
        self.region = env.runpod_region
        self.types: dict[str, dict[str, Any]] = {}  # GPU type id -> catalog entry
        self.pool_types: dict[str, list[str]] = {}  # pool -> all GPU type ids in it, with stock or not
        self.dcs: dict[str, list[str]] = {}  # GPU type id -> data centers with stock (for availability)
        self.allowed_dcs: list[str] = []  # where endpoints may run: stable, sorted
        self._seen_dcs: set[str] = set()
        self._ram: dict[str, float] = {}  # GPU type -> RunPod's RAM for one GPU (kept: only listed while in stock)
        self._all: list[dict[str, Any]] = []
        self._dc_ids: list[str] = []
        self._fetched_at = -1e18
        self._volume_dc: str | None = None
        self._volume_checked = False
        base = region_meta(self.region)
        register_regions({self.region: RegionMeta(self.region, f"{base.name} (RunPod)", base.lat, base.lon)})

    async def volume_dc(self) -> str | None:
        vid = self.env.runpod_network_volume_id
        if not vid:
            return None
        if not self._volume_checked:
            vol = await self.api.network_volume(vid)
            if vol is None:
                raise ConfigError(f"RunPod network volume {vid} not found (AIVO_RUNPOD_NETWORK_VOLUME_ID)")
            self._volume_dc = vol.get("dataCenter") or vol.get("dataCenterId")
            self._volume_checked = True
        return self._volume_dc

    async def _stable_catalogs(self) -> None:
        """Every GPU type (for pools) and every data center, refreshed hourly; failures keep the last lists."""
        if time.monotonic() - self._fetched_at < CATALOG_MAX_AGE_S:
            return
        try:
            self._all = await self.api.gpu_types({})
        except Exception as e:
            log.info("could not list all RunPod GPU types: %s", e)
        try:
            self._dc_ids = sorted({str(d["id"]) for d in await self.api.data_centers() if d.get("id")})
        except Exception as e:
            log.info("could not list RunPod data centers: %s", e)
        self._fetched_at = time.monotonic()

    def _allowed(self, explicit: list[str], volume_dc: str | None, stocked: set[str]) -> list[str]:
        if volume_dc:
            return [volume_dc]
        if explicit:
            return sorted(set(explicit))
        countries = {c.strip().upper() for c in self.env.runpod_countries if c.strip()}
        picked = {d for d in self._dc_ids if not countries or dc_country(d) in countries}
        # RunPod filtered the stock list by country itself, so a data center with stock is allowed; and one that
        # was allowed stays in the list when its stock runs out (no change, no new release)
        self._seen_dcs |= picked | stocked
        return sorted(self._seen_dcs)

    async def offers(self, denied: Iterable[str] = ()) -> list[GpuOffer]:
        """One offer per GPU size (sizes.py): what every GPU the size may run on has at least, and its likely price.

        ``denied``: GPU types never to use (Settings); they're left out of every size.
        """
        params: dict[str, Any] = {"include": "AVAILABILITY", "product": "SERVERLESS"}
        explicit = [d.strip() for d in self.env.runpod_data_centers if d.strip()]
        if self.env.runpod_countries and not explicit:
            params["countryCodes"] = ",".join(c.strip().upper() for c in self.env.runpod_countries if c.strip())
        gpus = await self.api.gpu_types(params)
        await self._stable_catalogs()
        volume_dc = await self.volume_dc()
        types: dict[str, dict[str, Any]] = {}
        pools: dict[str, list[str]] = {}
        for g in self._all:
            if g.get("id") and g.get("pool"):
                types[g["id"]] = g
                pools.setdefault(g["pool"], []).append(g["id"])
        dcs_by_type: dict[str, list[str]] = {}
        for g in gpus:  # stock in the allowed countries, and RunPod's RAM per GPU (only listed with stock)
            tid, pool = g.get("id"), g.get("pool")
            if not tid or not pool:
                continue
            types[tid] = {**types.get(tid, {}), **g}
            if tid not in pools.setdefault(pool, []):
                pools[pool].append(tid)
            if g.get("minRam"):
                self._ram[tid] = float(g["minRam"])
            dcs = [
                d["id"]
                for d in g.get("dataCenters") or []
                if d.get("id") and str(d.get("availability", "NONE")).upper() != "NONE"
            ]
            if explicit:
                dcs = [d for d in dcs if d in explicit]
            if volume_dc:
                dcs = [d for d in dcs if d == volume_dc]
            dcs_by_type[tid] = dcs
        self.types, self.pool_types, self.dcs = types, pools, dcs_by_type
        stocked = {d for ds in dcs_by_type.values() for d in ds}
        self.allowed_dcs = self._allowed(explicit, volume_dc, stocked)
        return [o for size in SIZES if (o := self._size_offer(size, denied)) is not None]

    def included(self, size: GpuSize, denied: Iterable[str] = ()) -> list[str]:
        """The GPU types a size may run on, in its pools' order: NVIDIA (the worker image is built for CUDA), not
        excluded by the size, not denied in Settings, and in AIVO_RUNPOD_GPU_TYPES when that's set."""
        allow = {a.strip().lower() for a in self.env.runpod_gpu_types if a.strip()}
        no = {d.strip().lower() for d in denied if d.strip()} | {x.lower() for x in size.exclude}
        out = []
        for pool in size.pools:
            for tid in sorted(self.pool_types.get(pool, [])):
                g = self.types.get(tid, {})
                name = str(g.get("name") or tid).lower()
                if str(g.get("manufacturer", "NVIDIA")).upper() != "NVIDIA" or tid.lower() in no or name in no:
                    continue
                if allow and tid.lower() not in allow and name not in allow:
                    continue
                out.append(tid)
        return out

    def _size_offer(self, size: GpuSize, denied: Iterable[str]) -> GpuOffer | None:
        inside = self.included(size, denied)
        priced = [t for t in inside if (self.types[t].get("price") or {}).get("serverless") is not None]
        if not priced:
            return None
        stocked = [t for t in priced if self.dcs.get(t)]
        likely = (stocked or priced)[0]  # the first GPU in the size's priority order that has stock
        mem = min(float(self.types[t].get("memory") or 0) for t in priced)

        def ram(t: str) -> float:  # RunPod lists RAM only with stock; when unknown, assume twice the GPU memory
            return self._ram.get(t) or 2 * float(self.types[t].get("memory") or 0)

        g = self.types[likely]
        return GpuOffer(
            provider="runpod",
            size_slug=size.id,
            region=self.region,
            gpu_model=size.label,
            gpu_class=gpu_class_of(g.get("name"), likely),
            gpu_count=1,
            vram_gb=mem,
            vcpus=min(int(self.types[t].get("minVcpuCount") or 0) for t in priced),
            ram_gb=min(ram(t) for t in priced),
            disk_gb=float(self.env.runpod_disk_gb),
            scratch_gb=0.0,
            price_hourly=float(g["price"]["serverless"]),
            vendor="nvidia",
            available=bool(stocked),
            gpus=tuple(str(self.types[t].get("name") or t) for t in priced),
        )

    def gpu_selection(self, size_id: str, denied: Iterable[str] = ()) -> dict[str, Any]:
        """The endpoint's ``gpu`` block: the size's pools (those with a GPU it may use), minus every other type in
        them. Sorted, so it only changes when the size's GPUs do (each change is a new RunPod release)."""
        size = BY_ID.get(size_id)
        if size is None:
            raise ConfigError(f"unknown GPU size {size_id}")
        inside = set(self.included(size, denied))
        pools = [p for p in size.pools if inside & set(self.pool_types.get(p, []))]
        if not pools:
            raise ConfigError(f"no GPU type is left for the {size.label} (see Never use these GPU types)")
        excluded = sorted(t for p in pools for t in self.pool_types.get(p, []) if t not in inside)
        return {"pools": pools, "count": 1, **({"excludedTypes": excluded} if excluded else {})}

    def gpu_type(self, name: str | None) -> dict[str, Any] | None:
        """RunPod's entry for the GPU a worker reports (nvidia-smi's name is RunPod's GPU type id)."""
        if not name:
            return None
        low = name.strip().lower()
        for tid, g in self.types.items():
            if low in (tid.lower(), str(g.get("name") or "").lower()):
                return {**g, "id": tid}
        return None

    def data_centers(self, size_id: str) -> list[str]:
        """Where a size's endpoint may run: the same stable list for every size (see the class)."""
        stocked = sorted({d for ds in self.dcs.values() for d in ds})
        return self.allowed_dcs or stocked or [d for d in self.env.runpod_data_centers if d]
