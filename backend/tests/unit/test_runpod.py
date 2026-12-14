"""RunPod pieces: the HTTP client (paths, errors), the endpoint aivo creates per GPU type, worker start-up."""

from __future__ import annotations

import collections
import json
import uuid

import httpx
import pytest

from aivo.config import EnvSettings, RuntimeSettings
from aivo.controller.endpoints import EndpointManager
from aivo.providers.base import AuthError, ConfigError, QuotaError, RateLimited, UnknownOutcome
from aivo.providers.runpod.api import HttpRunPod
from aivo.providers.runpod.catalog import GpuCatalog, gpu_class_of, gpu_slug
from aivo.providers.runpod.client import classify
from aivo.providers.runpod.fake import FakeRunPod


@pytest.mark.parametrize(
    ("status", "body", "creating", "kind"),
    [
        (401, {"title": "Unauthorized"}, False, AuthError),
        (429, {"title": "Too Many Requests"}, False, RateLimited),
        (502, "bad gateway", True, UnknownOutcome),
        (400, {"detail": "max workers limit exceeded for your account"}, True, QuotaError),
        (400, {"detail": "insufficient balance"}, True, QuotaError),
        (422, {"detail": "invalid image reference"}, True, ConfigError),
    ],
)
def test_api_errors_are_classified(status, body, creating, kind):
    assert isinstance(classify(status, body, creating=creating), kind)


@pytest.mark.parametrize(
    ("name", "cls"),
    [
        ("NVIDIA L40S", "l40s"),
        ("NVIDIA L40", "l40"),
        ("NVIDIA RTX 6000 Ada Generation", "rtx6000ada"),
        ("NVIDIA RTX PRO 6000 Blackwell Server Edition", "rtxpro6000"),
        ("NVIDIA H100 80GB HBM3", "h100"),
        ("NVIDIA GeForce RTX 4090", "rtx4090"),
        ("NVIDIA RTX A5000", "a5000"),
        ("NVIDIA L4", "l4"),
        ("NVIDIA RTX 4000 Ada Generation", "rtx4000ada"),
        ("Something New", None),
    ],
)
def test_gpu_names_map_to_catalog_classes(name, cls):
    assert gpu_class_of(name) == cls


def test_every_runpod_gpu_class_exists_in_the_catalog():
    from aivo.catalog.loader import Catalog
    from aivo.config import REPO_ROOT
    from aivo.providers.runpod.catalog import _GPU_CLASSES

    cat = Catalog.load(REPO_ROOT / "catalog")
    assert not {cls for _, cls in _GPU_CLASSES} - set(cat.gpu_classes)


async def test_queue_calls_go_to_the_job_api_and_endpoints_to_the_rest_api():
    seen: list[tuple[str, str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        seen.append((request.method, request.url.host, request.url.path, body))
        assert request.headers["authorization"] == "Bearer rp-key"
        path = request.url.path
        if path.endswith("/run"):
            return httpx.Response(200, json={"id": "job-1", "status": "IN_QUEUE"})
        if "/status/" in path:
            return httpx.Response(200, json={"id": "job-1", "status": "COMPLETED", "executionTime": 1200})
        if path.endswith("/health"):
            return httpx.Response(200, json={"jobs": {"inQueue": 0}, "workers": {"idle": 1, "running": 0}})
        if "/cancel/" in path:
            return httpx.Response(200, json={"id": "job-1", "status": "CANCELLED"})
        if path == "/v2/serverless" and request.method == "POST":
            return httpx.Response(201, json={"id": "ep1", **body})
        if path == "/v2/serverless/ep1" and request.method == "PATCH":
            return httpx.Response(200, json={"id": "ep1", **body})
        return httpx.Response(404, json={"title": "Not Found", "status": 404, "detail": "nope"})

    api = HttpRunPod(
        "rp-key",
        api_base="https://api.runpod.io",
        queue_base="https://api.runpod.ai",
        transport=httpx.MockTransport(handler),
    )
    assert await api.run("ep1", {"job_id": "x"}, {"ttl": 1000}) == "job-1"
    assert (await api.status("ep1", "job-1"))["status"] == "COMPLETED"
    assert (await api.health("ep1"))["workers"]["idle"] == 1
    await api.cancel("ep1", "job-1")
    assert (await api.create_endpoint({"name": "n"}))["id"] == "ep1"
    await api.update_endpoint("ep1", {"workers": {"max": 2}})
    assert await api.get_endpoint("missing") is None
    await api.aclose()
    assert seen[0] == ("POST", "api.runpod.ai", "/v2/ep1/run", {"input": {"job_id": "x"}, "policy": {"ttl": 1000}})
    assert [(m, h, p) for m, h, p, _ in seen[1:4]] == [
        ("GET", "api.runpod.ai", "/v2/ep1/status/job-1"),
        ("GET", "api.runpod.ai", "/v2/ep1/health"),
        ("POST", "api.runpod.ai", "/v2/ep1/cancel/job-1"),
    ]
    assert {h for _, h, p, _ in seen if p.startswith("/v2/serverless")} == {"api.runpod.io"}


class _App:
    """Just enough of AppContext for EndpointManager.desired()."""

    def __init__(self, env: EnvSettings, gpus: GpuCatalog):
        from aivo.context import EndpointState

        self.env = env
        self.gpus = gpus
        self.deployment_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
        self.endpoint_state = EndpointState()


async def test_one_queue_endpoint_per_gpu_size_without_secrets():
    env = EnvSettings(_env_file=None, worker_image="ghcr.io/x/aivo-worker:0.2.57", runpod_network_volume_id="vol1")
    gpus = GpuCatalog(FakeRunPod(), env)
    await gpus.offers()
    em = EndpointManager(_App(env, gpus))  # type: ignore[arg-type]
    rs = RuntimeSettings(keep_warm_s=45, job_timeout_s=1800)
    body = em.desired("24gb", rs, warm=False, max_workers=3)
    assert body["name"] == "aivo-12345678-24gb"
    assert body["type"] == "QUEUE" and body["image"] == "ghcr.io/x/aivo-worker:0.2.57"
    # the size's pools in their order, without the types it never uses (the L4 is slow)
    assert body["gpu"] == {"pools": ["ADA_24", "AMPERE_24"], "count": 1, "excludedTypes": ["NVIDIA L4"]}
    assert body["workers"] == {"min": 0, "max": 3, "idleTimeout": 45, "initTimeout": 1800}
    assert body["scaling"]["type"] == "QUEUE_DELAY"  # idle timeout isn't allowed with request-count scaling
    assert body["mounts"] == {"global": [], "network": [{"volumeId": "vol1"}]} and body["dataCenterIds"] == ["EU-NL-1"]
    assert set(body["env"]) == {"AIVO_DEPLOYMENT_ID", "AIVO_GPU_TYPE"}  # no tokens or keys
    assert em.desired("24gb", rs, warm=True)["workers"] == {**body["workers"], "min": 1, "max": 1}
    # a new endpoint allows one worker: its first creation starts one without a change first
    assert em.desired("24gb", rs, warm=False)["workers"]["max"] == 1
    # ...or none when other endpoints hold the account's whole limit (sharing gives it workers later)
    assert em.desired("24gb", rs, warm=False, max_workers=0)["workers"]["max"] == 0
    assert em.config_hash(body) != em.config_hash(em.desired("24gb", rs, warm=True, max_workers=3))
    # a pool whose GPUs the size doesn't use (the A40 has too little RAM) isn't listed at all
    assert em.desired("48gb", rs, warm=False)["gpu"] == {"pools": ["ADA_48_PRO"], "count": 1}
    assert gpu_slug("NVIDIA GeForce RTX 4090") == "rtx-4090"


async def test_each_size_offers_what_all_its_gpus_have_at_least():
    env = EnvSettings(_env_file=None, worker_image="x")
    rp = FakeRunPod()
    gpus = GpuCatalog(rp, env)
    by = {o.size_slug: o for o in await gpus.offers()}
    assert list(by) == ["24gb", "48gb", "80gb"]
    small = by["24gb"]
    assert small.gpus == ("RTX 4090", "RTX A5000") and small.gpu_model == "24 GB GPU"
    assert (small.vram_gb, small.ram_gb) == (24, 46)  # the RTX A5000 has the least RAM
    assert small.price_hourly == 1.10 and small.gpu_class == "rtx4090"  # the first in the size's order
    assert by["80gb"].gpus == ("RTX PRO 6000", "H100 SXM") and by["80gb"].vram_gb == 80
    # stock decides only whether a size is available and its likely price
    rp.stock = {"NVIDIA GeForce RTX 4090": []}
    small = next(o for o in await gpus.offers() if o.size_slug == "24gb")
    assert small.available and small.price_hourly == 0.68 and small.gpus == ("RTX 4090", "RTX A5000")
    rp.stock = {"NVIDIA GeForce RTX 4090": [], "NVIDIA RTX A5000": []}
    assert not next(o for o in await gpus.offers() if o.size_slug == "24gb").available
    # Never use these GPU types: gone from every size; a size with none left isn't offered
    rp.stock = None
    by = {o.size_slug: o for o in await gpus.offers(denied=["NVIDIA RTX A5000"])}
    assert by["24gb"].gpus == ("RTX 4090",) and by["24gb"].ram_gb == 62
    assert gpus.gpu_selection("24gb", ["NVIDIA RTX A5000"]) == {"pools": ["ADA_24"], "count": 1}
    assert "80gb" not in {o.size_slug for o in await gpus.offers(denied=["RTX PRO 6000", "NVIDIA H100 80GB HBM3"])}
    # a worker's GPU is billed at its own price
    assert gpus.gpu_type("NVIDIA H100 80GB HBM3")["price"]["serverless"] == 4.18
    assert gpus.gpu_type("Mock GPU") is None


def test_the_worker_limit_goes_to_busy_waiting_then_idle():
    from datetime import UTC, datetime, timedelta

    from aivo.controller.endpoints import SizeLoad, share_workers

    t = datetime(2026, 11, 30, tzinfo=UTC)
    small = SizeLoad("24gb", busy=2, waiting=[t + timedelta(seconds=5), t + timedelta(seconds=9)], idle=0)
    mid = SizeLoad("48gb", busy=1, waiting=[t], idle=0, ready=1)
    big = SizeLoad("80gb", idle=2)
    # everything fits: busy + kept ready, waiting, then the idle workers stay
    assert share_workers(10, [small, mid, big]) == {"24gb": 4, "48gb": 3, "80gb": 2}
    # tight: busy and kept-ready first, then the oldest waiting creation, whatever its size; idle ones go
    assert share_workers(5, [small, mid, big]) == {"24gb": 2, "48gb": 3, "80gb": 0}
    assert share_workers(6, [small, mid, big]) == {"24gb": 3, "48gb": 3, "80gb": 0}
    # never below what's busy, even if the limit was lowered meanwhile
    assert share_workers(1, [small, mid, big]) == {"24gb": 2, "48gb": 2, "80gb": 0}
    # idle workers that a waiting creation will use don't need a slot of their own
    assert share_workers(10, [SizeLoad("24gb", waiting=[t], idle=1)]) == {"24gb": 1}
    # every size allows at least one worker (MIN_WORKERS): its next creation needs no change at RunPod
    sizes = [SizeLoad("24gb"), SizeLoad("48gb"), SizeLoad("80gb")]
    assert share_workers(10, sizes, floor=1) == {"24gb": 1, "48gb": 1, "80gb": 1}
    # ...which a waiting creation or an idle worker uses first: one creation needs no change
    assert share_workers(10, [SizeLoad("24gb", waiting=[t]), SizeLoad("48gb", idle=1)], floor=1) == {
        "24gb": 1,
        "48gb": 1,
    }
    # ...also in a burst: twelve pictures get the 8 workers the other sizes leave
    burst = [SizeLoad("24gb", waiting=[t] * 12), SizeLoad("48gb"), SizeLoad("80gb")]
    assert share_workers(10, burst, floor=1) == {"24gb": 8, "48gb": 1, "80gb": 1}
    # ...and on top of it, what's busy or kept ready
    assert share_workers(10, [SizeLoad("24gb", busy=3), SizeLoad("48gb", ready=1)], floor=1) == {"24gb": 3, "48gb": 1}


async def test_endpoint_settings_do_not_follow_stock():
    """Stock changes all the time; every endpoint change is a RunPod release that restarts its workers."""
    env = EnvSettings(_env_file=None, worker_image="ghcr.io/x/aivo-worker:0.2.57")
    rp = FakeRunPod()
    rp.stock = {"NVIDIA L4": []}  # none in stock in the allowed countries right now
    gpus = GpuCatalog(rp, env)
    await gpus.offers()
    em = EndpointManager(_App(env, gpus))  # type: ignore[arg-type]
    rs = RuntimeSettings()
    body = em.desired("24gb", rs, warm=False)
    # excluded although the filtered catalog doesn't list it now: the pools come from the full catalog
    assert body["gpu"]["excludedTypes"] == ["NVIDIA L4"]
    assert body["dataCenterIds"] == ["EU-NL-1", "EU-RO-1", "EUR-IS-1"]  # the allowed countries, stock or not
    rp.stock = {"NVIDIA GeForce RTX 4090": ["EUR-IS-1"], "NVIDIA RTX A5000": []}
    await gpus.offers()
    assert em.config_hash(em.desired("24gb", rs, warm=False)) == em.config_hash(body)
    exact = EnvSettings(_env_file=None, worker_image="x", runpod_data_centers=["EU-RO-1", "EU-NL-1"])
    egpus = GpuCatalog(FakeRunPod(), exact)
    await egpus.offers()
    assert egpus.data_centers("24gb") == ["EU-NL-1", "EU-RO-1"]


def test_long_gpu_names_stay_distinct():
    mig1 = gpu_slug("NVIDIA RTX PRO 6000 Blackwell Server Edition MIG 1g.24gb")
    mig2 = gpu_slug("NVIDIA RTX PRO 6000 Blackwell Server Edition MIG 2g.48gb")
    assert mig1 == "rtx-pro-6000-server-edition-mig-1g-24gb" and mig1 != mig2 and len(mig2) <= 40
    assert gpu_slug("NVIDIA RTX PRO 6000 Blackwell Server Edition") == "rtx-pro-6000-blackwell-server-edition"


def test_data_center_countries():
    from aivo.providers.runpod.catalog import dc_country

    cases = {"EU-NL-1": "NL", "EUR-IS-2": "IS", "US-CA-2": "US", "CA-MTL-1": "CA", "AP-JP-1": "JP", "OC-AU-1": "AU"}
    assert {d: dc_country(d) for d in cases} == cases


def test_only_settings_that_differ_from_the_live_endpoint_count():
    from aivo.controller.endpoints import differs

    want = {"pools": ["ADA_48_PRO"], "count": 1, "excludedTypes": ["B", "A"]}
    live = {
        "allowedCudaVersions": [],
        "minCudaVersion": "12.0",
        "pools": ["ADA_48_PRO"],
        "count": 1,
        "excludedTypes": ["A", "B"],
    }
    assert not differs(want, live)  # RunPod's own fields, and the order of names, don't matter
    assert differs({**want, "excludedTypes": ["A"]}, live)
    assert not differs(["EU-RO-1", "EU-NL-1"], ["EU-NL-1", "EU-RO-1"])
    assert differs({"min": 1, "max": 2}, {"min": 0, "max": 2, "idleTimeout": 60})
    assert not differs(3600000, 3600000.0) and differs("FLASHBOOT", "OFF") and differs({"a": 1}, None)
    assert differs({"network": [], "global": [{"volumeId": "gv"}]}, {"network": [], "global": []})


def test_worker_keeps_jobs_in_ram_only_when_it_is_big_enough(tmp_path, monkeypatch):
    import aivo_worker.main as wm

    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(wm.shutil, "disk_usage", lambda p: usage(64 * 1024**2, 0, 64 * 1024**2))
    assert wm.pick_job_dir(str(tmp_path / "shm" / "jobs"), fallback="/fallback") == "/fallback"  # Docker's 64 MB
    monkeypatch.setattr(wm.shutil, "disk_usage", lambda p: usage(32 * 1024**3, 0, 32 * 1024**3))
    assert wm.pick_job_dir(str(tmp_path / "shm" / "jobs"), fallback="/fallback") == str(tmp_path / "shm" / "jobs")


def test_worker_keeps_models_on_the_network_volume(tmp_path, monkeypatch):
    import aivo_worker.main as wm

    monkeypatch.setattr(wm, "NETWORK_VOLUME", tmp_path / "missing")
    assert wm.default_models_dir() == "/var/lib/aivo/models"
    monkeypatch.setattr(wm, "NETWORK_VOLUME", tmp_path)
    assert wm.default_models_dir() == str(tmp_path / "aivo" / "models")


async def test_worker_refuses_input_that_is_not_a_ticket(tmp_path):
    from aivo_worker.engines.mock import MockEngine
    from aivo_worker.runtime import WorkerRuntime

    rt = WorkerRuntime(MockEngine(0.1), models_dir=tmp_path / "m", job_dir=tmp_path / "j", simulate_files=True)
    assert "not an aivo ticket" in (await rt.handle({"input": {"prompt": "hi"}}))["error"]
    old = {"aivo_url": "http://x", "job_id": "j", "token": "t", "protocol": "1.0"}
    assert "protocol" in (await rt.handle({"input": old}))["error"]


async def test_a_global_volume_is_mounted_in_any_data_center_and_the_worker_is_told():
    import pydantic

    env = EnvSettings(_env_file=None, worker_image="ghcr.io/x/aivo-worker:0.2.57", runpod_global_volume_id="gv1")
    gpus = GpuCatalog(FakeRunPod(), env)
    await gpus.offers()
    body = EndpointManager(_App(env, gpus)).desired("48gb", RuntimeSettings(), warm=False)  # type: ignore[arg-type]
    assert body["mounts"] == {"network": [], "global": [{"volumeId": "gv1"}]}
    assert body["env"]["AIVO_VOLUME_KIND"] == "global"
    plain = EnvSettings(_env_file=None, worker_image="ghcr.io/x/aivo-worker:0.2.57")
    pgpus = GpuCatalog(FakeRunPod(), plain)
    await pgpus.offers()
    unpinned = EndpointManager(_App(plain, pgpus)).desired("48gb", RuntimeSettings(), warm=False)  # type: ignore[arg-type]
    assert body["dataCenterIds"] == unpinned["dataCenterIds"]  # wherever the GPUs are, unlike a network volume
    with pytest.raises(pydantic.ValidationError):
        EnvSettings(_env_file=None, runpod_global_volume_id="gv1", runpod_network_volume_id="nv1")


def test_worker_keeps_working_copies_on_its_disk_with_a_global_volume(tmp_path, monkeypatch):
    import aivo_worker.main as wm

    vol = tmp_path / "runpod-volume"
    vol.mkdir()
    monkeypatch.setattr(wm, "NETWORK_VOLUME", vol)
    monkeypatch.delenv("AIVO_VOLUME_KIND", raising=False)
    assert wm.default_models_dir() == str(vol / "aivo" / "models") and wm.shared_models_dir() is None  # network
    monkeypatch.setenv("AIVO_VOLUME_KIND", "global")
    assert wm.default_models_dir() == "/var/lib/aivo/models" and wm.shared_models_dir() == vol / "aivo" / "models"
