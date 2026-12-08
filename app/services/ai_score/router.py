"""AI damage score tab: calls the platform's POST /api/ai_damage_score/<uuid> for many assessments in parallel and
shows the answers (scores, conditions, stored or not, comments, every damage with car angle / area / sub_area).

The API does all the work and stores its result in its own MongoDB. The token (request body or the remembered
one in data/ai_score/token) is held in memory for the run only — never in run files, audit or responses.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError

from app.core import audit, context

from app.core.jobs import JobConflict

from . import commands, explain_merge, store, token_store
from . import images as img
from .api_runner import IMAGE_FIELDS, SCOPES, runs, summary
from .settings import TAG_VALUES
from .images import make_thumb
from .uuids import MAX_UUIDS, parse_uuids, valid_uuid

SERVICE_ID = "ai-score"
EXPLAIN_LOCK = f"{SERVICE_ID}:explain"
TOKEN_KINDS = ("score", "aicdb")

router = APIRouter()


def _settings() -> dict:
    return context.service_settings(SERVICE_ID)


def _clamp(v, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(int(v), hi))
    except (TypeError, ValueError):
        return default


def _opts(s: dict, body: "RunRequest | None" = None) -> dict:
    tag = (body.tag_value if body and body.tag_value else s.get("tag_value")) or "both"
    load_images = bool(s.get("load_images", True)) if body is None or body.load_images is None else bool(body.load_images)
    explain = bool(s.get("explain", True)) if body is None or body.explain is None else bool(body.explain)
    return {
        "explain": explain,
        "load_images": load_images,
        "aicdb_base_url": str(s.get("aicdb_base_url") or "").strip().rstrip("/"),
        "image_workers": _clamp(s.get("image_workers"), 1, 64, 16),
        "max_image_mb": _clamp(s.get("max_image_mb"), 1, 200, 25),
        "base_url": str(s.get("score_api_base_url") or "").strip().rstrip("/"),
        "breakdown": bool(s.get("breakdown")) if body is None or body.breakdown is None else bool(body.breakdown),
        "tag_value": tag if tag in TAG_VALUES else "both",
        "concurrency": _clamp(s.get("concurrency"), 1, 32, 8),
        "timeout_s": _clamp(s.get("timeout_s"), 10, 3600, 300),
    }


def _validated(model: type[BaseModel], payload: Any) -> BaseModel:
    """Validate a body that may carry the token WITHOUT FastAPI's automatic 422 (its details echo the body)."""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, "the request body must be a JSON object")
    try:
        return model.model_validate(payload)
    except ValidationError as e:
        msgs = "; ".join(f"{'.'.join(map(str, err.get('loc') or ())) or 'body'}: {err.get('msg')}"
                         for err in e.errors(include_input=False, include_url=False, include_context=False))
        raise HTTPException(400, f"invalid request — {msgs}"[:400]) from None


def _public(run: dict, *, results: bool = True) -> dict:
    out = {k: run.get(k) for k in ("id", "created_at", "finished_at", "elapsed_s", "uuids", "options")}
    out["running"] = runs.running(run["id"])
    out["status"] = "running" if out["running"] else (run.get("status") or "interrupted")
    out["counts"] = summary(run)
    out["explain"] = _explain_state(run)
    if results:
        out["results"] = run.get("results") or {}
        exp = {}
        for u in run.get("uuids", []):
            sm = explain_merge.summary(store.explain_detail(run["id"], u))
            if sm:
                exp[u] = sm
        out["explain_results"] = exp
    return out


def _explain_job(run: dict):
    jid = run.get("explain_job_id")
    return context.jobs.get(jid) if jid else None


def _explain_state(run: dict) -> dict:
    """off | running | done | failed | lost (server restarted while it ran) + how many assessments are explained."""
    if not run.get("explain_job_id"):
        if (run.get("options") or {}).get("explain") and runs.running(run["id"]):
            return {"state": "waiting", "explained": 0, "error": None}
        if run.get("explain_error"):
            return {"state": "failed", "explained": 0, "error": run["explain_error"]}
        return {"state": "off"}
    job = _explain_job(run)
    try:
        n = len(list(store.explain_dir(run["id"]).glob("*.json")))
    except (OSError, KeyError):
        n = 0
    if job is None:
        state = "done" if n >= len(run.get("uuids", [])) else "lost"
    else:
        state = {"running": "running", "succeeded": "done"}.get(job.status, "failed")
    return {"state": state, "explained": n, "job_id": run.get("explain_job_id"),
            "error": None if job is None or job.status in ("running", "succeeded") else _job_tail(job)}


def _job_tail(job) -> str:
    out = job.output_since(0)
    lines = [ln for ln in out.get("lines", []) if ln.strip()][-4:]
    return "\n".join(lines)[-600:]


def _run_or_404(run_id: str) -> dict:
    run = store.load(run_id)
    if run is None:
        raise HTTPException(404, "no such run")
    return run


# ---- status + token -------------------------------------------------------------------------------------------
@router.get("/status")
def status():
    s = _settings()
    return {**_opts(s), "tokens": {k: token_store.status(k) for k in TOKEN_KINDS}, "running": runs.running(),
            "max_uuids": MAX_UUIDS, "platform_dir": str(commands.platform_dir(s)),
            "platform_dir_ok": commands.platform_dir(s).is_dir(), "platform_python": commands.python_info(s)}


class TokenBody(BaseModel):
    token: str = ""


def _kind(kind: str) -> str:
    if kind not in TOKEN_KINDS:
        raise HTTPException(400, "kind must be score or aicdb")
    return kind


@router.get("/token")
def token_status(kind: str = "score"):
    return token_store.status(_kind(kind))


@router.post("/token")
def token_save(payload: Any = Body(None), kind: str = "score"):
    kind = _kind(kind)
    body = _validated(TokenBody, payload)
    if len(body.token) > token_store.MAX_LEN + 16:
        raise HTTPException(400, "that does not look like a token (too long)")
    try:
        token_store.save(body.token, kind)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    audit.record(SERVICE_ID, "token-save", target=f"{kind} token (remembered on this computer)")
    return token_store.status(kind)


@router.delete("/token")
def token_forget(kind: str = "score"):
    kind = _kind(kind)
    if token_store.forget(kind):
        audit.record(SERVICE_ID, "token-forget", target=f"{kind} token")
    return token_store.status(kind)


# ---- runs -----------------------------------------------------------------------------------------------------
class UuidText(BaseModel):
    text: str = Field("", max_length=400_000)


@router.post("/uuids/check")
def uuids_check(req: UuidText):
    return parse_uuids(req.text)


class RunRequest(BaseModel):  # lengths are checked in the handler, never echoing the body
    uuids: str = ""
    token: str | None = None          # score API token
    aicdb_token: str | None = None    # AICDB token (images + explainer); empty = the remembered one, else the score token
    explain: bool | None = None
    breakdown: bool | None = None     # None = the setting
    tag_value: str | None = None
    load_images: bool | None = None


@router.post("/runs")
def create_run(payload: Any = Body(None)):
    body = _validated(RunRequest, payload)
    if len(body.uuids) > 400_000:
        raise HTTPException(400, "too much text in the uuid box")
    parsed = parse_uuids(body.uuids)
    if not parsed["uuids"]:
        raise HTTPException(400, "no valid assessment uuids found")
    token = token_store.clean(body.token) or token_store.load("score")
    if not token:
        raise HTTPException(400, "the score API needs a token — paste it in the Score API token field")
    if not token_store.plausible(token):
        raise HTTPException(400, "the score API token does not look like a token")
    aicdb_token = token_store.clean(body.aicdb_token) or token_store.load("aicdb") or token
    if not token_store.plausible(aicdb_token):
        raise HTTPException(400, "the AICDB token does not look like a token")
    s = _settings()
    opts = _opts(s, body)
    if not opts["base_url"].startswith(("http://", "https://")):
        raise HTTPException(400, "set the Score API base URL first (e.g. http://localhost:8001/au)")
    if opts["load_images"] and not opts["aicdb_base_url"].startswith(("http://", "https://")):
        raise HTTPException(400, "set the AICDB base URL for images (⚙ Settings) or untick Load images")
    if runs.running():
        raise HTTPException(409, "another run is still in progress — wait for it or cancel it")
    if opts["explain"]:
        if not opts["aicdb_base_url"].startswith(("http://", "https://")):
            raise HTTPException(400, "the rule explainer needs the AICDB base URL (⚙ Settings) — or untick Explain rules")
        if not commands.platform_dir(s).is_dir() or not commands.python_info(s)["found"]:
            raise HTTPException(400, "the rule explainer needs the platform server folder and its python (⚙ Settings → "
                                     "Explain) — or untick Explain rules")

    run = {"id": store.new_id(), "created_at": time.time(), "uuids": parsed["uuids"], "options": opts,
           "results": {}, "status": "running"}
    store.save(run)
    after = (lambda: _start_explain(run, s, opts, aicdb_token)) if opts["explain"] else None
    try:
        runs.start(run, token, opts, aicdb_token, after_scores=after)
    except RuntimeError as e:
        store.delete(run["id"])
        raise HTTPException(409, str(e)) from e
    audit.record(SERVICE_ID, "run", target=f"run {run['id']}",
                 detail={"count": len(parsed["uuids"]), "base_url": opts["base_url"], "breakdown": opts["breakdown"],
                         "tag_value": opts["tag_value"]})
    store.prune(lambda r: runs.running(r["id"]))
    return {**_public(run), "rejected": parsed["rejected"], "duplicates": parsed["duplicates"]}


def _start_explain(run: dict, s: dict, opts: dict, aicdb_token: str) -> None:
    """The read-only rule explainer (runner.py, platform venv) for the same uuids; the AICDB token goes only into
    the job's environment. Failing to start it never fails the score run (the page shows why)."""
    pdir = commands.platform_dir(s)
    angles = store.all_angles(run["id"])   # the car angles the score API used, per uuid
    input_path = store.write_input(run["id"], {
        "angle_rows": {u: a.get("rows") or [] for u, a in angles.items()},
        "angle_rows_source": {u: a.get("source") for u, a in angles.items()},
        "uuids": run["uuids"], "scopes": opts["tag_value"], "aicdb_base_url": opts["aicdb_base_url"],
        "image_aicdb_base_url": opts["aicdb_base_url"], "concurrency": opts["concurrency"],
        "timeout_s": opts["timeout_s"], "angle_labels_mode": "skip" if s.get("angle_labels_mode") == "skip" else "platform",
        "platform_dir": str(pdir.resolve()), "load_images": False,
    })
    out = store.explain_dir(run["id"])
    out.mkdir(parents=True, exist_ok=True)
    cmd = commands.run(s, input_path, out, len(run["uuids"]))
    try:
        job = context.jobs.start(cmd.title, cmd.script, display=cmd.display, cwd=str(pdir),
                                 env={"EU_AICDB_TOKEN": aicdb_token, "PYTHONUNBUFFERED": "1"},
                                 lock_key=EXPLAIN_LOCK, meta={"step": "ai-score-explain", "run": run["id"]})
    except JobConflict as e:
        with store.lock:                      # update the saved run (it holds the score answers by now)
            fresh = store.load(run["id"]) or run
            fresh["explain_error"] = str(e)
            store.save(fresh)
        return
    with store.lock:
        fresh = store.load(run["id"]) or run
        fresh["explain_job_id"] = job.id
        store.save(fresh)
        run["explain_job_id"] = job.id


@router.get("/runs")
def list_runs():
    return [_public(r, results=False) for r in store.all_runs()]


@router.get("/runs/{run_id}")
def get_run(run_id: str):
    return _public(_run_or_404(run_id))


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str):
    run = _run_or_404(run_id)
    job = _explain_job(run)
    if job is not None and job.status == "running":
        context.jobs.cancel(job.id)
    return {"cancelled": runs.cancel(run_id)}


@router.get("/runs/{run_id}/assessments/{uuid}")
def get_assessment(run_id: str, uuid: str):
    run = _run_or_404(run_id)
    uuid = uuid.lower()
    if uuid not in run["uuids"]:
        raise HTTPException(404, "that assessment is not in this run")
    data = store.detail(run_id, uuid)
    if data is None:
        raise HTTPException(404, "no answer yet for this assessment")
    st = _explain_state(run)["state"]
    ex = store.explain_detail(run_id, uuid)
    state = "off" if st == "off" else ("done" if ex else ("running" if st == "running" else "missing"))
    return explain_merge.merge(data, ex, state)


# ---- downloaded images ----------------------------------------------------------------------------------------
IMAGE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
IMAGE_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
IMAGE_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
                 "Content-Security-Policy": "default-src 'none'; sandbox"}


def _image_dir(run_id: str, uuid: str) -> Path:
    """runs/<run>/out/images/<uuid>/ — validated ids; no symlink on the way."""
    if not store.RUN_ID_RE.match(run_id or "") or not valid_uuid(uuid) or uuid != uuid.lower():
        raise HTTPException(404, "image not found")
    run = store.load(run_id)
    if run is None or uuid not in run.get("uuids", []):
        raise HTTPException(404, "image not found")
    out = store.out_dir(run_id)
    d = out / "images" / uuid
    for part in (store.run_dir(run_id), out, out / "images", d):
        if part.is_symlink():
            raise HTTPException(404, "image not found")
    if not d.is_dir():
        raise HTTPException(404, "image not found")
    return d


def _regular(path: Path, folder: Path) -> bool:
    try:
        real = Path(os.path.realpath(path))
        return (path.is_file() and not path.is_symlink() and real.parent == Path(os.path.realpath(folder))
                and real.is_file())
    except OSError:
        return False


@router.get("/runs/{run_id}/assessments/{uuid}/images/{image_key}")
def get_image(run_id: str, uuid: str, image_key: str, size: str = "full"):
    if size not in ("full", "thumb"):
        raise HTTPException(400, "size must be full or thumb")
    if not IMAGE_KEY_RE.match(image_key or ""):
        raise HTTPException(404, "image not found")
    d = _image_dir(run_id, uuid)
    full = next((d / f"{image_key}.{ext}" for ext in IMAGE_TYPES if _regular(d / f"{image_key}.{ext}", d)), None)
    if size == "thumb":
        thumb = d / f"{image_key}.thumb.jpg"
        if not thumb.is_symlink() and not thumb.is_file() and full is not None:
            make_thumb(full, thumb)
        if _regular(thumb, d):
            return FileResponse(thumb, media_type="image/jpeg", headers=dict(IMAGE_HEADERS))
    if full is None:
        raise HTTPException(404, "image not downloaded")
    return FileResponse(full, media_type=IMAGE_TYPES[full.suffix[1:]], headers=dict(IMAGE_HEADERS))


class FetchImageRequest(BaseModel):
    aicdb_token: str | None = None    # empty = the remembered AICDB token, else the remembered score token


_fetch_locks: dict = {}
_fetch_locks_guard = threading.Lock()


def _fetch_lock(*key) -> threading.Lock:
    with _fetch_locks_guard:
        return _fetch_locks.setdefault(key, threading.Lock())


@router.post("/runs/{run_id}/assessments/{uuid}/images/{image_key}/fetch")
def fetch_image(run_id: str, uuid: str, image_key: str, payload: Any = Body(None)):
    """Downloads one image NOW (the one the user clicked) instead of waiting for the queue. Returns the image
    entry's download fields (file, thumb, sizes, download, download_error)."""
    body = _validated(FetchImageRequest, payload or {})
    if not IMAGE_KEY_RE.match(image_key or "") or not valid_uuid(uuid) or uuid != uuid.lower():
        raise HTTPException(404, "image not found")
    run = _run_or_404(run_id)
    if uuid not in run.get("uuids", []):
        raise HTTPException(404, "image not found")
    if runs.running(run_id):                      # live run: jump the queue on the run's own client and token
        res = runs.fetch_now(run_id, uuid, image_key)
        if res is None:
            raise HTTPException(409, "this assessment's image list is still being prepared — try again in a moment")
        return res
    opts = run.get("options") or {}
    base = str(opts.get("aicdb_base_url") or _settings().get("aicdb_base_url") or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise HTTPException(400, "set the AICDB base URL (⚙ Settings) to download images")
    token = token_store.clean(body.aicdb_token) or token_store.load("aicdb") or token_store.load("score")
    if not token:
        raise HTTPException(400, "downloading an image needs the AICDB token — paste it in the AICDB token field")
    if not token_store.plausible(token):
        raise HTTPException(400, "the AICDB token does not look like a token")
    with _fetch_lock(run_id, uuid, image_key):    # two clicks on the same image download it once
        d = store.detail(run_id, uuid) or {}
        group = [e for sc in (d.get("scopes") or {}).values() for e in sc.get("images") or []
                 if isinstance(e, dict) and e.get("file_key") == image_key]
        if not group:
            raise HTTPException(404, "image not found in this assessment")
        if group[0].get("download") == "ok" and group[0].get("file"):
            return {k: group[0].get(k) for k in IMAGE_FIELDS}
        headers = {"accept": "application/json", "Authorization": f"Bearer {token}"}
        with httpx.Client(timeout=httpx.Timeout(60, connect=10), follow_redirects=True) as client:
            res = img.download_one(client, base, headers, store.out_dir(run_id), uuid, group[0],
                                   _clamp(opts.get("max_image_mb"), 1, 200, 25) * 1048576)
        if res.get("download_error"):
            res["download_error"] = str(res["download_error"]).replace(token, "***")
        with _fetch_lock(run_id, uuid):           # re-read: other clicks may have updated other images meanwhile
            d = store.detail(run_id, uuid) or d
            for sc in (d.get("scopes") or {}).values():
                for e in sc.get("images") or []:
                    if isinstance(e, dict) and e.get("file_key") == image_key:
                        e.update(res)
            store.write_detail(run_id, uuid, d)
    audit.record(SERVICE_ID, "image-fetch", target=f"run {run_id}", status=res.get("download"),
                 detail={"uuid": uuid})
    return {k: res.get(k, group[0].get(k)) for k in IMAGE_FIELDS}


@router.delete("/runs/{run_id}")
def delete_run(run_id: str):
    run = _run_or_404(run_id)
    job = _explain_job(run)
    if runs.running(run_id) or (job is not None and job.status == "running"):
        raise HTTPException(409, "this run is still running — cancel it first")
    store.delete(run_id)
    audit.record(SERVICE_ID, "delete", target=f"run {run_id}", detail={"count": len(run["uuids"])})
    return {"deleted": run_id}


# ---- export ---------------------------------------------------------------------------------------------------
EXPORT_COLUMNS = ("uuid", "status", "error", "scope", "score", "condition", "persisted", "complete",
                  "labeler_override_enabled", "comment", "image_name", "damage_type", "severity", "part_name",
                  "car_angle", "area", "sub_area", "bounding_box", "deduction", "suppressed")


def export_rows(run: dict) -> list[list]:
    rows: list[list] = []
    for u in run["uuids"]:
        d = store.detail(run["id"], u) or {}
        if d.get("status") != "ok":
            rows.append([u, d.get("status") or "pending", d.get("error") or ""] + [""] * (len(EXPORT_COLUMNS) - 3))
            continue
        body = d.get("response") or {}
        head = [u, "ok", "", ]
        for s, sc in (d.get("scopes") or {}).items():
            comment = (body.get("additional_comments") or {}).get(s) if isinstance(body.get("additional_comments"), dict) else ""
            base = head + [s, sc.get("score"), sc.get("condition"), body.get("persisted"), body.get("complete"),
                           body.get("labeler_override_enabled"), comment or ""]
            if not sc.get("damages"):
                rows.append(base + [""] * 10)
            for x in sc.get("damages") or []:
                rows.append(base + [x.get("image_name"), x.get("damage_type"), x.get("severity"), x.get("part_name"),
                                    x.get("car_angle"), x.get("area"), x.get("sub_area"),
                                    json.dumps(x.get("bounding_box")) if x.get("bounding_box") else "",
                                    x.get("deduction"), x.get("suppressed")])
    return rows


@router.get("/runs/{run_id}/export")
def export_run(run_id: str, format: str = "csv"):
    run = _run_or_404(run_id)
    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(EXPORT_COLUMNS)
        w.writerows([["" if v is None else v for v in r] for r in export_rows(run)])
        body, media = buf.getvalue(), "text/csv"
    elif format == "json":
        body = json.dumps({"run": _public(run, results=False),
                           "assessments": [store.detail(run_id, u) for u in run["uuids"]]},
                          ensure_ascii=False, indent=1, default=str)
        media = "application/json"
    else:
        raise HTTPException(400, "format must be csv or json")
    return PlainTextResponse(body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="ai-score-{run_id}.{format}"'})


# ---- global search (Ctrl+K) -----------------------------------------------------------------------------------
def search(query: str, limit: int = 20) -> list[dict]:
    q = (query or "").strip().lower()
    if len(q) < 4:
        return []
    out = []
    for run in store.all_runs():
        date = time.strftime("%Y-%m-%d %H:%M", time.localtime(run.get("created_at", 0)))
        for u in run.get("uuids", []):
            if q not in u:
                continue
            r = (run.get("results") or {}).get(u) or {}
            ext = r.get("exterior") or {}
            bits = [f"exterior {ext.get('score')}" if ext.get("score") is not None else "", r.get("status") or "pending"]
            out.append({"title": u, "subtitle": f"AI damage score · {date} · " + " · ".join(b for b in bits if b),
                        "icon": "🧮", "ref": f"run:{run['id']}:{u}"})
            if len(out) >= limit:
                return out
    return out


__all__ = ["router", "search", "SERVICE_ID", "SCOPES"]
