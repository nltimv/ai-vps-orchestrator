"""Check every workflow aivo can send against a real ComfyUI, without a GPU or model files.

ComfyUI validates a workflow before it runs it: every node must exist and get each required input, with an
allowed value. A newer ComfyUI adds required inputs now and then. A workflow that lacks one fails on every
worker ("Required input is missing: keyscale", seen with ComfyUI 0.32). This starts ComfyUI on the CPU with an
empty stand-in for each model file in the catalog, sends it every workflow aivo renders (each engine, mode,
quality and variant, and the description improver's), and lists what ComfyUI refuses. Nothing is generated.

Use the ComfyUI version the worker image pins (worker/Dockerfile, COMFYUI_REF), in a venv of its own:

    git clone --depth 1 --branch v0.32.0 https://github.com/comfyanonymous/ComfyUI.git /tmp/ComfyUI
    uv venv /tmp/comfy-venv -p 3.12
    VIRTUAL_ENV=/tmp/comfy-venv uv pip install torch torchvision torchaudio \\
        --index-url https://download.pytorch.org/whl/cpu
    VIRTUAL_ENV=/tmp/comfy-venv uv pip install -r /tmp/ComfyUI/requirements.txt
    uv run python scripts/check_comfyui_workflows.py /tmp/ComfyUI /tmp/comfy-venv/bin/python /tmp/comfy-work

Exits with 1 when ComfyUI refuses a workflow. CI runs it when the catalog or the pinned version changes.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from aivo.catalog.loader import Catalog
from aivo.catalog.presets import REFERENCE_INPUT_NAME, FriendlyParams, plan, render_workflow, workflow_params
from aivo.config import REPO_ROOT

# the worker's model folders (aivo_worker/engines/comfy.py)
FOLDERS = (
    "checkpoints diffusion_models unet text_encoders clip vae loras clip_vision upscale_models audio_encoders "
    "model_patches latent_upscale_models frame_interpolation"
).split()
PORT = 8199


def workflows(cat: Catalog) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for m in cat.models.values():
        for mode, wf in m.workflows.items():
            for q in ("draft", "standard", "high", "best"):
                ref = uuid.uuid4() if cat.mode_needs_reference(mode) else None
                fp = FriendlyParams(
                    kind=m.manifest.kind,
                    prompt="a quiet harbour at dawn",
                    model_id=m.id,
                    quality=q,
                    mode=mode,
                    reference_asset_id=ref,
                    lyrics="I walk alone tonight, and the city sleeps without you",
                )
                pl = plan(cat, fp, set(cat.models))
                for v in m.manifest.variants:
                    out.append(
                        (f"{m.id}/{mode}/{q}/{v.id}", render_workflow(wf, workflow_params(cat, pl, fp, v, seed=7)))
                    )
    if cat.rewriter:
        params = {**cat.rewriter.params, "text": "a fox", "seed": 1}
        out.append(("description improver", render_workflow(cat.rewriter_workflow, params)))
        if cat.rewriter.lyrics:
            params = {**params, **cat.rewriter.lyrics.params}
            out.append(("lyrics writer", render_workflow(cat.rewriter_workflow, params)))
    return out


def prepare(cat: Catalog, work: Path) -> Path:
    models = work / "models"
    for f in FOLDERS:
        (models / f).mkdir(parents=True, exist_ok=True)
    dests = {f.dest for m in cat.models.values() for f in m.manifest.files}
    if cat.rewriter:
        dests |= {f.dest for f in cat.rewriter.files}
    for d in dests:  # ComfyUI only checks that a file of that name is there
        (models / d).parent.mkdir(parents=True, exist_ok=True)
        (models / d).touch()
    for d in ("input", "output", "temp", "user"):
        (work / d).mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 64), "gray").save(work / "input" / REFERENCE_INPUT_NAME)
    cfg = work / "extra_model_paths.yaml"
    cfg.write_text(f"aivo:\n  base_path: {models}\n" + "".join(f"  {f}: {f}/\n" for f in FOLDERS))
    return cfg


def main() -> int:
    if len(sys.argv) != 4:
        print(__doc__)
        return 2
    comfy, python, work = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    cat = Catalog.load(REPO_ROOT / "catalog")
    cfg = prepare(cat, work)
    log = (work / "comfyui.log").open("w")
    args = [python, str(comfy / "main.py"), "--cpu", "--listen", "127.0.0.1", "--port", str(PORT)]
    for d in ("input", "output", "temp", "user"):
        args += [f"--{d}-directory", str(work / d)]
    args += ["--extra-model-paths-config", str(cfg), "--disable-auto-launch", "--disable-metadata"]
    proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, cwd=comfy)
    c = httpx.Client(base_url=f"http://127.0.0.1:{PORT}", timeout=60)
    try:
        for _ in range(300):
            if proc.poll() is not None:
                print(f"ComfyUI exited; see {work / 'comfyui.log'}")
                return 2
            try:
                if c.get("/system_stats").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            print(f"ComfyUI didn't start; see {work / 'comfyui.log'}")
            return 2
        seen: set[str] = set()
        refused = 0
        for name, wf in workflows(cat):
            key = json.dumps(wf, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            r = c.post("/prompt", json={"prompt": wf})
            c.post("/queue", json={"clear": True})  # don't run it: the model files are empty
            c.post("/interrupt")
            if r.status_code == 200:
                print(f"ok      {name}")
                continue
            refused += 1
            body = r.json()
            errors = {
                f"node {nid} ({wf.get(nid, {}).get('class_type')})": [
                    f"{e.get('message')}: {e.get('details')}" for e in ne.get("errors", [])
                ]
                for nid, ne in (body.get("node_errors") or {}).items()
            }
            print(f"REFUSED {name}: {body.get('error', {}).get('message')} {json.dumps(errors)}")
        print(f"{len(seen)} distinct workflows, {refused} refused by ComfyUI")
        return 1 if refused else 0
    finally:
        proc.terminate()
        proc.wait(30)


if __name__ == "__main__":
    sys.exit(main())
