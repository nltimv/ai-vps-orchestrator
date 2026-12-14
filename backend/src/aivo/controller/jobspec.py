"""From a job to what a worker runs: the resolved parameters and the ``WorkSpec`` the worker fetches."""

from __future__ import annotations

import json
import logging
import random
import re
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aivo.catalog.music import music_meta
from aivo.catalog.presets import (
    LYRICS_MARKER,
    PROMPT_MARKER,
    TEXT_PARAMS,
    FriendlyParams,
    Plan,
    describe,
    lyrics_input,
    plan,
    render_workflow,
    rewrite_for,
    rewrite_input,
    runs,
    text_params,
    workflow_params,
    writes_lyrics,
)
from aivo.config import RuntimeSettings
from aivo.context import AppContext
from aivo.db.models import Asset, Job
from aivo.placement.request import build_request
from aivo.placement.scorer import Request
from aivo.safety import minors_mentioned
from aivo_protocol.catalog_types import FileSpec, Rewriter
from aivo_protocol.worker_api import FileFetch, FileSource, OutputSpec, RewriteSpec, WorkSpec

log = logging.getLogger(__name__)

FRIENDLY_ERRORS = {
    "oom": "The GPU ran out of memory for this request.",
    "timeout": "Creating this took too long and was stopped.",
    "missing_files": "The AI model could not be downloaded to the GPU.",
    "engine": "Something went wrong while creating this.",
    "lost": "The GPU worker stopped responding.",
    "bad_request": "The GPU worker could not understand this request.",
}


def hf_url(f: FileSpec) -> str:
    return f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.path}"


def friendly_from_job(app: AppContext, job: Job) -> FriendlyParams:
    kr = app.keyring
    return FriendlyParams.model_validate(
        {
            **job.friendly_params,
            "prompt": kr.open(job.prompt_enc, job.id.bytes) or "",
            "avoid": kr.open(job.avoid_enc, job.id.bytes),
            "lyrics": kr.open(job.lyrics_enc, job.id.bytes),
        }
    )


def job_request(app: AppContext, job: Job, rs: RuntimeSettings) -> tuple[FriendlyParams, Plan, Request]:
    fp = friendly_from_job(app, job)
    pl = plan(app.catalog, fp, app.enabled_models(rs) | {job.model_id})
    req = build_request(pl, job.preference, min_vram_override=job.min_vram_gb, hf_token=app.env.hf_token is not None)
    return fp, pl, req


async def resolve(
    app: AppContext, s: AsyncSession, job: Job, fp: FriendlyParams, pl: Plan, variant_id: str, rs: RuntimeSettings
) -> dict[str, Any]:
    """Everything the worker needs, fixed at submission (the seed too, so a retry makes the same picture)."""
    variant = pl.model.manifest.variant(variant_id)
    prefix = f"aivo_{job.id.hex[:10]}"
    old_seed = (job.resolved or {}).get("seed")
    params = workflow_params(
        app.catalog, pl, fp, variant, seed=old_seed if old_seed is not None else random.randrange(2**32), prefix=prefix
    )
    inputs: list[dict[str, Any]] = []
    for aid in job.input_asset_ids or []:
        a = (await s.execute(select(Asset).where(Asset.id == aid))).scalar_one_or_none()
        if a is None:
            continue
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(a.media_type, ".png")
        name = f"ref-{job.id.hex[:12]}{ext}"
        inputs.append({"name": name, "asset_id": str(a.id), "storage_path": a.storage_path})
        params["reference_image"] = name
    return {
        "variant_id": variant_id,
        "mode": pl.mode,
        "quality": pl.quality,
        # the user's words stay sealed: work_spec() adds them back from the job's encrypted fields
        "params": {k: v for k, v in params.items() if k not in TEXT_PARAMS},
        "output": pl.output.model_dump(),
        "units": pl.units,
        "inputs": inputs,
        "seed": params.get("seed"),
        # the time limit is per run (one batch of pictures, one video): a creation of 4 videos gets 4x
        "timeout_s": rs.job_timeout_s * len(runs(pl.model.manifest, pl.output.count)),
    }


def _hf_source_url(app: AppContext, f: FileSpec) -> str:
    url = hf_url(f)
    if f.gated and app.env.hf_token:
        # resolve to a short-lived signed CDN link so the worker never holds the Hugging Face token
        try:
            r = httpx.get(
                url,
                headers={"Authorization": f"Bearer {app.env.hf_token.get_secret_value()}", "Range": "bytes=0-0"},
                follow_redirects=False,
                timeout=20,
            )
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                return r.headers["location"]
        except httpx.HTTPError as e:
            log.warning("could not resolve gated download: %s", e)
    return url


def _fetch(app: AppContext, f: FileSpec) -> FileFetch:
    return FileFetch(
        dest=f.dest,
        bytes=f.bytes if f.sha256 else None,
        sha256=f.sha256,
        sources=[FileSource(kind="hf", url=_hf_source_url(app, f))],
    )


def prompts_used(app: AppContext, job: Job) -> list[str | None]:
    """The improved descriptions a creation was made with, one per run (None where it kept the user's words)."""
    if not job.prompt_used_enc:
        return []
    raw = app.keyring.open(job.prompt_used_enc, job.id.bytes) or ""
    try:
        got = json.loads(raw)
    except ValueError:
        return [raw]  # before protocol 2.3: one text
    return [t if isinstance(t, str) else None for t in got] if isinstance(got, list) else [raw]


def keep_prompt_used(app: AppContext, job: Job, index: int, text: str | None) -> None:
    """Seal the improved description of run ``index`` with the creation (the caller commits)."""
    texts = prompts_used(app, job)
    texts += [None] * (index + 1 - len(texts))
    texts[index] = text
    job.prompt_used_enc = app.keyring.seal(json.dumps(texts), job.id.bytes) if any(texts) else None


def work_spec(
    app: AppContext, job: Job, *, can_rewrite: bool = True, can_batch: bool = True, can_vary: bool = True
) -> WorkSpec:
    """What the worker runs.

    ``can_rewrite``: the worker knows how to improve the description (protocol 2.1); ``can_batch``: it runs
    further batches (2.2); ``can_vary``: it writes a description per run (2.3). Older workers make the first
    batch only, or give every run the same description.
    """
    resolved = job.resolved or {}
    cm = app.catalog.get(job.model_id)
    mf = cm.manifest
    mode = resolved["mode"]
    variant = mf.variant(resolved["variant_id"])
    files = list(mf.files_for(variant, mode))
    fp = friendly_from_job(app, job)
    count = OutputSpec.model_validate(resolved["output"]).count
    # the language model writes a song's empty lyrics, or improves a description
    lyrics = can_rewrite and writes_lyrics(app.catalog, mf, fp)
    rid = None if lyrics else rewrite_for(app.catalog, mf, mode, fp) if can_rewrite else None
    # several results with improved descriptions: one result per run, each with its own description, so they
    # differ in more than the noise
    vary = bool(rid) and can_vary and can_batch and count > 1
    batches = [1] * count if vary else runs(mf, count) if can_batch else [resolved["params"].get("batch", 1)]
    seed = int(resolved["params"].get("seed") or resolved.get("seed") or 0)
    used = prompts_used(app, job) if (rid or lyrics) else []
    rewrite: RewriteSpec | None = None
    texts: list[dict[str, Any]]
    if lyrics and used and len(used) >= len(batches) and all(used[: len(batches)]):
        # written on an earlier attempt: sing the same words again
        texts = [text_params(app.catalog, mf, fp, lyrics=used[i]) for i in range(len(batches))]
    elif lyrics:
        rw = app.catalog.rewriter
        assert rw is not None and rw.lyrics is not None
        texts = [text_params(app.catalog, mf, fp, lyrics=LYRICS_MARKER)] * len(batches)
        have = {f.dest for f in files}
        files = [f for f in rw.files if f.dest not in have] + files  # the language model first
        seconds = float(OutputSpec.model_validate(resolved["output"]).duration_s or 60)
        writers = [
            render_workflow(
                app.catalog.rewriter_workflow,
                {
                    **rw.params,
                    **rw.lyrics.params,
                    "text": lyrics_input(app.catalog, fp, seconds, k),
                    "seed": (seed + k) % 2**32,
                },
            )
            for k in range(len(batches) if can_vary else 1)  # each song its own lyrics
        ]
        rewrite = RewriteSpec(
            workflow=writers[0],
            more=writers[1:],
            output_node=rw.output_node,
            marker=LYRICS_MARKER,
            fallback="[instrumental]",
            files=[f.dest for f in rw.files],
        )
    elif rid and used and all(used[: len(batches)]) and len(used) >= (len(batches) if vary else 1):
        # improved on an earlier attempt: create with the same words again
        texts = [text_params(app.catalog, mf, fp, prompt=used[i if vary else 0]) for i in range(len(batches))]
    elif rid:
        rw = app.catalog.rewriter
        assert rw is not None
        marked = text_params(app.catalog, mf, fp, prompt=PROMPT_MARKER)
        texts = [marked] * len(batches)
        have = {f.dest for f in files}
        files = [f for f in rw.files if f.dest not in have] + files  # the language model first
        writers = [
            render_workflow(
                app.catalog.rewriter_workflow,
                {**rw.params, "text": rewrite_input(app.catalog, mf, rid, fp, k), "seed": (seed + k) % 2**32},
            )
            for k in range(len(batches) if vary else 1)
        ]
        rewrite = RewriteSpec(
            workflow=writers[0],
            more=writers[1:],
            output_node=rw.output_node,
            marker=PROMPT_MARKER,
            fallback=describe(app.catalog, mf, fp),
            files=[f.dest for f in rw.files],
        )
    else:
        texts = [text_params(app.catalog, mf, fp)] * len(batches)

    def run_params(i: int, n: int) -> dict[str, Any]:
        run_seed = (seed + i) % 2**32
        out = {**resolved["params"], **texts[i], "batch": n, "seed": run_seed}
        if mf.kind == "music":  # each song its own tempo and key (from the user's words, so made here)
            out.update(music_meta(describe(app.catalog, mf, fp), fp.lyrics, fp.instrumental, run_seed))
        return out

    workflows = [render_workflow(cm.workflows[mode], run_params(i, n)) for i, n in enumerate(batches)]
    return WorkSpec(
        job_id=str(job.id),
        model_id=job.model_id,
        workflow=workflows[0],
        more=workflows[1:],
        files=[_fetch(app, f) for f in files],
        inputs=[i["name"] for i in resolved.get("inputs", [])],
        output=OutputSpec.model_validate(resolved["output"]),
        timeout_s=int(resolved.get("timeout_s", 3600)),
        rewrite=rewrite,
    )


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_SPECIAL = re.compile(r"<\|[a-z_]+\|>|</?think>")
_LABEL = re.compile(r"^\**\s*(?:improved |detailed |final |video |image )?prompt\s*\**\s*:\s*\**\s*", re.IGNORECASE)


_QUOTED = re.compile(r'"([^"]{2,})"|“([^”]{2,})”|(?<!\w)\'([^\']{2,}?)\'(?!\w)')
_SENTENCE = re.compile(r"(?<=[.!?])\s+|(?<=[\u3002\uff01\uff1f])\s*")  # also after full-width stops
# Chinese, Japanese and Korean script (and full-width punctuation): Qwen3 sometimes switches language mid-sentence
_CJK = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")


def _without_invented_text(text: str, original: str) -> str:
    """Drop sentences that put words in quotes the user never wrote (engines like FLUX.2 render them), and
    sentences that slipped into Chinese, Japanese or Korean when the user didn't write in it."""
    own = " ".join(original.lower().split())
    foreign = _CJK.search(original) is None
    keep = []
    for sentence in _SENTENCE.split(text):
        quoted = [next(g for g in m.groups() if g) for m in _QUOTED.finditer(sentence)]
        if any(" ".join(q.lower().split()) not in own for q in quoted):
            continue
        if foreign and _CJK.search(sentence):
            continue
        keep.append(sentence)
    return " ".join(k for k in keep if k)


_SECTION = re.compile(
    r"^\[?\s*((?:final |last )?(?:intro|verse|pre-?chorus|chorus|post-?chorus|hook|refrain|bridge|interlude|"
    r"breakdown|outro))(\s*\d+)?\s*\]?\s*:?$",
    re.IGNORECASE,
)
_TAG = re.compile(r"^\[[^\]\n]{1,40}\]$")
_NOT_SUNG = re.compile(r"^(?:title|song title|lyrics|song)\s*:", re.IGNORECASE)


def accept_lyrics(
    rw: Rewriter, text: str | None, *, adult: bool, original: str | None = None
) -> tuple[str | None, str]:
    """Lyrics the language model wrote, tidied, if they can be sung; else ``None`` and why not.

    Kept: the lines and section tags ([Verse], [Chorus], ...). Dropped: titles, notes in parentheses, Markdown,
    and lines that slipped into Chinese, Japanese or Korean when the description isn't in it.
    """
    lw = rw.lyrics
    assert lw is not None
    if not text:
        return None, "the language model wrote nothing"
    if "<think>" in text and "</think>" not in text:
        return None, "the language model didn't finish"
    t = _SPECIAL.sub("", _THINK.sub("", text))
    foreign = original is not None and _CJK.search(original) is None
    lines: list[str] = []
    for raw in t.splitlines():
        line = raw.strip().strip("*_#`>").strip().strip('"“”').strip()
        if not line:
            if lines and lines[-1]:
                lines.append("")
            continue
        if _NOT_SUNG.match(line) or (line.startswith("(") and line.endswith(")")):
            continue
        if foreign and _CJK.search(line):
            continue
        m = _SECTION.match(line)
        if m:
            name = " ".join(w.capitalize() for w in m.group(1).replace("prechorus", "pre-chorus").split())
            name = "-".join(part[:1].upper() + part[1:] for part in name.split("-"))
            line = f"[{name}{m.group(2) or ''}]"
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    sung = [ln for ln in lines if ln and not _TAG.match(ln)]
    if not sung or any(sung[0].lower().startswith(r) for r in rw.refusals):
        return (None, "the language model declined") if sung else (None, "the language model wrote no lyrics")
    if len(sung) < 2 or len(" ".join(sung)) < lw.min_chars:
        return None, "the lyrics were too short"
    out = "\n".join(lines)
    if len(out) > lw.max_chars:  # end at a whole line, not on a section tag
        cut = out[: lw.max_chars].rsplit("\n", 1)[0].rstrip().split("\n")
        while cut and (not cut[-1] or _TAG.match(cut[-1])):
            cut.pop()
        out = "\n".join(cut)
    if adult and minors_mentioned(out):
        return None, "the lyrics broke the adult content rules"
    return out, ""


def accept_rewrite(
    rw: Rewriter, text: str | None, *, adult: bool, original: str | None = None
) -> tuple[str | None, str]:
    """The language model's text, tidied, if it can be used; else ``None`` and why not.

    ``original``: the user's description; quoted text that isn't in it is removed.
    """
    if not text:
        return None, "the language model wrote nothing"
    if "<think>" in text and "</think>" not in text:
        return None, "the language model didn't finish"
    t = _THINK.sub("", text)
    t = _SPECIAL.sub("", t).strip()
    t = _LABEL.sub("", t).strip()
    t = " ".join(t.split())  # one paragraph
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'“”":
        t = t[1:-1].strip()
    if t.startswith("“") and t.endswith("”"):
        t = t[1:-1].strip()
    if original is not None:
        t = _without_invented_text(t, original)
    if len(t) < rw.min_chars:
        return None, "the language model's text was too short"
    low = t.lower()
    if any(low.startswith(r) for r in rw.refusals):
        return None, "the language model declined"
    if len(t) > rw.max_chars:
        cut = t[: rw.max_chars]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        t = cut[: end + 1] if end > rw.min_chars else cut
    if adult and minors_mentioned(t):
        return None, "the improved text broke the adult content rules"
    return t, ""


def job_files(app: AppContext, job: Job) -> list[FileSpec]:
    try:
        resolved = job.resolved or {}
        mf = app.catalog.get(job.model_id).manifest
        return list(mf.files_for(mf.variant(resolved["variant_id"]), resolved["mode"]))
    except Exception:
        return []


def download_error(message: str, files: list[FileSpec]) -> str:
    """A job-facing message for model files that couldn't be downloaded.

    ``message`` is the worker's report: ``"<dest>: <error>; <dest>: <error>"``.
    """
    refused = [part.split(":", 1)[0].strip() for part in message.split(";") if "HTTP 401" in part or "HTTP 403" in part]
    detail = message[:300]
    if refused:
        gated = {f.dest for f in files if f.gated}
        if any(d in gated for d in refused):
            return (
                "This engine's model files need a Hugging Face token: accept the model's license on "
                f"huggingface.co and set AIVO_HF_TOKEN. ({detail})"
            )
        return f"Hugging Face refused to download this engine's model files (moved, or now gated). ({detail})"
    return f"The AI model's files couldn't be downloaded. ({detail})"
