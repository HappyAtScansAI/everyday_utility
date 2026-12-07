"""AI Damage Score Explainer: runs the platform's AI damage scoring path read-only for many assessments (in parallel,
as one background job) and explains which damage was removed by which rule.

The platform's own POST /api/ai_damage_score writes to the shared MongoDB with bot credentials, so it is never
called. Instead runner.py (executed by the platform's python) mirrors its internal path step by step with the
user's AICDB token. Nothing is written to any database; results live in data/ai_score/runs/<id>/.

The token: request body or data/ai_score/token -> job env EU_AICDB_TOKEN only. Never in run files, audit, the
job's command line or any response (only a masked preview).
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path

from typing import Any

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError

from app.core import audit, context
from app.core.jobs import RUNNING, JobConflict
from app.core.platform import no_window_kwargs

from . import commands, store, token_store
from .settings import LEGACY_IMAGE_AICDB_BASE_URL
from .uuids import MAX_UUIDS, parse_uuids, valid_uuid

SERVICE_ID = "ai-score"
LOCK_KEY = f"{SERVICE_ID}:run"
SCOPE_CHOICES = ("both", "exterior", "interior")

router = APIRouter()


def _settings() -> dict:
    return context.service_settings(SERVICE_ID)


def _base_url(s: dict) -> str:
    return str(s.get("aicdb_base_url") or "").strip().rstrip("/")


def _image_base_url(s: dict) -> str:
    """Empty (the default) -> the AICDB base URL. A stored value equal to the old shipped default (localhost) is
    treated as not set too: it was never chosen by the user and sent every presign to localhost."""
    raw = str(s.get("image_aicdb_base_url") or "").strip().rstrip("/")
    if raw.endswith("/imagesdata"):
        raw = raw[:-len("/imagesdata")].rstrip("/")
    if raw == LEGACY_IMAGE_AICDB_BASE_URL:
        raw = ""
    return raw or _base_url(s)


def _bool(v, default: bool = True) -> bool:
    if isinstance(v, bool):
        return v
    if v is None or v == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ---- job output -> results ----------------------------------------------------------------------------------
def _recovered_status(job_id: str) -> str:
    for e in audit.recent(20, kind="job", query=job_id):
        if e.get("action") == "finish" and (e.get("detail") or {}).get("job") == job_id and e.get("status"):
            return str(e["status"])
    return "lost"


def _job_output(job_id: str) -> tuple[list[str], bool, str]:
    job = context.jobs.get(job_id)
    log_path = context.jobs.log_dir / f"{job_id}.log"
    if job is not None:
        status = job.status  # first: output read after "done" is complete
        out = job.output_since(0)
        if out["start"] == 0 or not log_path.is_file():
            return out["lines"] + ([out["partial"]] if out["partial"] else []), status != RUNNING, status
    if log_path.is_file():
        lines = log_path.read_text(encoding="utf-8", errors="replace").split("\n")
        if lines and lines[0].startswith("$ "):
            lines = lines[2:]
        status = job.status if job is not None else _recovered_status(job_id)
        return lines, status != RUNNING, status
    return [], True, _recovered_status(job_id)


def parse_output(lines: list[str]) -> dict:
    results: dict[str, dict] = {}
    done = fatal = images = None
    for line in lines:
        if line.startswith("AI_SCORE_RESULT "):
            try:
                r = json.loads(line[len("AI_SCORE_RESULT "):])
            except ValueError:
                continue
            if isinstance(r, dict) and valid_uuid(str(r.get("uuid", ""))):
                results[r["uuid"]] = r
        elif line.startswith("AI_SCORE_DONE "):
            try:
                done = json.loads(line[len("AI_SCORE_DONE "):])
            except ValueError:
                done = {}
        elif line.startswith("AI_SCORE_IMG_PROGRESS "):
            try:
                p = json.loads(line[len("AI_SCORE_IMG_PROGRESS "):])
            except ValueError:
                continue
            if isinstance(p, dict):   # numbers only: nothing else of the line reaches the browser
                images = {k: p.get(k) for k in ("done", "total", "ok", "failed", "bytes", "kbps")
                          if isinstance(p.get(k), (int, float)) and not isinstance(p.get(k), bool)}
        elif line.startswith(("PLATFORM_IMPORT_ERROR ", "AI_SCORE_FATAL ")):
            fatal = line.strip()[:600]
    return {"results": results, "done": done, "fatal": fatal, "images": images}


def _refresh(run: dict) -> dict:
    """Merge the job's machine lines into the run; finalize (and persist) once the job is over."""
    if run.get("finalized"):
        return run
    lines, done, status = _job_output(run["job_id"])
    parsed = parse_output(lines)
    run["results"] = {**run.get("results", {}), **parsed["results"]}
    if parsed["fatal"]:
        run["fatal"] = parsed["fatal"]
    if parsed["images"]:
        run["images"] = parsed["images"]
    if done:
        for u in run["uuids"]:
            if u not in run["results"]:
                run["results"][u] = {"uuid": u, "status": "error", "stage": "job",
                                     "error": run.get("fatal") or f"no result (job {status})"}
        run.update(finalized=True, job_status=status, finished_at=time.time())
        store.save(run)
        c = _counts(run)
        audit.record(SERVICE_ID, "finish", target=f"run {run['id']}", status=status,
                     detail={"count": len(run["uuids"]), "ok": c["ok"], "error": c["error"] + c["timeout"],
                             "mismatch": c["mismatch"]})
    return run


def _counts(run: dict) -> dict:
    res = run.get("results", {})
    c = {"total": len(run["uuids"]), "done": len(res), "ok": 0, "error": 0, "timeout": 0, "mismatch": 0}
    for r in res.values():
        st = r.get("status")
        c["ok" if st == "ok" else "timeout" if st == "timeout" else "error"] += 1
        c["mismatch"] += bool(r.get("attribution_mismatch"))
    c["pending"] = c["total"] - c["done"]
    return c


def _rules(run: dict) -> list[dict]:
    """Rule counts across the run. kind: "removed" (a scoring-code rule removed the damage), "suppressed" (kept, not
    deducted) or "upstream" (on an AICDB-side list — never entered the scoring code; shown apart)."""
    agg: dict[str, dict] = {}
    for r in run.get("results", {}).values():
        for field, upstream in (("rules", False), ("upstream", True)):
            for rid, v in (r.get(field) or {}).items():
                kind = "upstream" if upstream else "suppressed" if rid == "suppressed" else "removed"
                a = agg.setdefault(rid, {"rule_id": rid, "label": v.get("label") or rid, "kind": kind, "n": 0,
                                         "assessments": 0})
                a["n"] += int(v.get("n") or 0)
                a["assessments"] += 1
    return sorted(agg.values(), key=lambda a: (-a["n"], a["label"]))


def _job_view(run: dict) -> dict:
    job = context.jobs.get(run["job_id"])
    if job is not None:
        return job.to_dict()
    return {"id": run["job_id"], "status": run.get("job_status") or "lost", "gone": True}


def _running(run: dict) -> bool:
    job = context.jobs.get(run.get("job_id") or "")
    return job is not None and not job.done


def _public(run: dict, *, results: bool = True) -> dict:
    out = {k: run.get(k) for k in ("id", "created_at", "finished_at", "scopes", "aicdb_base_url", "concurrency",
                                   "fatal", "job_id", "load_images", "images")}
    out["count"] = len(run["uuids"])
    out["job"] = _job_view(run)
    out["running"] = out["job"].get("status") == RUNNING
    out["counts"] = _counts(run)
    if results:
        res = run.get("results", {})
        out["results"] = [res.get(u) or {"uuid": u, "status": "pending"} for u in run["uuids"]]
        out["rules"] = _rules(run)
    else:
        out["uuids_preview"] = run["uuids"][:3]
    return out


def _run_or_404(run_id: str) -> dict:
    run = store.load(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    return run


# ---- status / check / token ---------------------------------------------------------------------------------
@router.get("/status")
def status():
    s = _settings()
    pdir = commands.platform_dir(s)
    return {
        "platform_dir": {"path": str(pdir), "exists": pdir.is_dir(),
                         "looks_right": (pdir / "main.py").is_file() and (pdir / "services" / "pipeline.py").is_file()},
        "python": commands.python_info(s),
        "runner": {"path": str(commands.RUNNER), "exists": commands.RUNNER.is_file()},
        "aicdb_base_url": _base_url(s),
        "image_aicdb_base_url": _image_base_url(s),
        "token": token_store.status(),
        "concurrency": commands.clamp(s.get("concurrency"), 1, 32, 6),
        "timeout_s": commands.clamp(s.get("timeout_s"), 5, 3600, 180),
        "angle_labels_mode": s.get("angle_labels_mode"),
        "load_images": _bool(s.get("load_images")),
        "image_workers": commands.clamp(s.get("image_workers"), 1, 64, 16),
        "image_chunks": commands.clamp(s.get("image_chunks"), 1, 16, 4),
        "max_image_mb": commands.clamp(s.get("max_image_mb"), 1, 200, 25),
        "max_uuids": MAX_UUIDS,
    }


@router.post("/check")
def check():
    """Imports the platform modules with the platform python (no .env, no network) — wrong dir / venv show up here."""
    s = _settings()
    pdir, py = commands.platform_dir(s), commands.python_path(s)
    if not pdir.is_dir():
        return {"ok": False, "output": f"platform folder not found: {pdir}"}
    if not commands.python_info(s)["found"]:
        return {"ok": False, "output": f"python not found: {py}"}
    env = {k: v for k, v in os.environ.items() if k != "EU_AICDB_TOKEN"}
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        r = subprocess.run([str(py), "-c", commands.PROBE], cwd=str(pdir), env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=90, **no_window_kwargs())
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "the import probe timed out (90 s)"}
    except OSError as e:
        return {"ok": False, "output": f"could not start python: {e}"}
    text = (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
    tail = "\n".join(text.splitlines()[-12:])
    return {"ok": r.returncode == 0 and "ok:" in r.stdout, "output": tail or f"exit {r.returncode}"}


class TokenBody(BaseModel):
    token: str = ""


def _validated(model: type[BaseModel], payload: Any) -> BaseModel:
    """Validate a body that may carry the token WITHOUT FastAPI's automatic 422: its error details echo the request
    body ("input"), token included. Errors here name only the field and the problem."""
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


@router.get("/token")
def token_status():
    return token_store.status()


@router.post("/token")
def token_save(payload: Any = Body(None)):
    body = _validated(TokenBody, payload)
    if len(body.token) > token_store.MAX_LEN + 16:
        raise HTTPException(400, "that does not look like a token (too long)")
    try:
        token_store.save(body.token)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    audit.record(SERVICE_ID, "token-save", target="AICDB token (remembered on this computer)")
    return token_store.status()


@router.delete("/token")
def token_forget():
    existed = token_store.forget()
    if existed:
        audit.record(SERVICE_ID, "token-forget", target="AICDB token")
    return token_store.status()


# ---- runs ---------------------------------------------------------------------------------------------------
class UuidText(BaseModel):
    text: str = Field("", max_length=400_000)


@router.post("/uuids/check")
def uuids_check(req: UuidText):
    return parse_uuids(req.text)


class RunRequest(BaseModel):  # no length limits here: they are checked in the handler, never echoing the body
    uuids: str = ""
    token: str | None = None
    scopes: str = "both"
    load_images: bool | None = None   # None = the setting


@router.post("/runs")
def create_run(payload: Any = Body(None)):
    req = _validated(RunRequest, payload)
    if len(req.uuids) > 400_000:
        raise HTTPException(400, "the uuid text is too long (400 000 characters at most)")
    if req.token is not None and len(req.token) > token_store.MAX_LEN + 16:
        raise HTTPException(400, "that does not look like a token (too long)")
    s = _settings()
    if req.scopes not in SCOPE_CHOICES:
        raise HTTPException(400, f"scopes must be one of {', '.join(SCOPE_CHOICES)}")
    parsed = parse_uuids(req.uuids)
    if not parsed["uuids"]:
        extra = f" (rejected: {', '.join(parsed['rejected'][:5])})" if parsed["rejected"] else ""
        raise HTTPException(400, f"no valid assessment uuids found{extra}")
    if parsed["too_many"]:
        raise HTTPException(400, f"too many uuids ({len(parsed['uuids'])}); at most {MAX_UUIDS} per run")
    token = token_store.clean(req.token) or token_store.load()
    if not token:
        raise HTTPException(400, "an AICDB token is required — paste it in the Token field")
    if not token_store.plausible(token):
        raise HTTPException(400, "that does not look like a token")
    base = _base_url(s)
    if not base.startswith(("http://", "https://")):
        raise HTTPException(400, "the AICDB base URL must start with http:// or https://")
    load_images = _bool(s.get("load_images")) if req.load_images is None else bool(req.load_images)
    image_base = _image_base_url(s)
    if load_images and not image_base.startswith(("http://", "https://")):
        raise HTTPException(400, "the image presign AICDB base URL must start with http:// or https://")
    pdir = commands.platform_dir(s)
    if not pdir.is_dir():
        raise HTTPException(400, f"platform folder not found: {pdir} — set it in ⚙ Settings")
    if not commands.python_info(s)["found"]:
        raise HTTPException(400, f"platform python not found: {commands.python_path(s)} — check ⚙ Settings")
    for j in context.jobs.list():
        if j.lock_key == LOCK_KEY and not j.done:
            raise HTTPException(409, f"an explain run is already running (job {j.id}) — wait or cancel it")

    uuids = parsed["uuids"]
    concurrency = commands.clamp(s.get("concurrency"), 1, 32, 6)
    run_id = store.new_id()
    input_path = store.write_input(run_id, {
        "uuids": uuids, "scopes": req.scopes, "aicdb_base_url": base, "image_aicdb_base_url": image_base,
        "concurrency": concurrency,
        "timeout_s": commands.clamp(s.get("timeout_s"), 5, 3600, 180),
        "angle_labels_mode": "skip" if s.get("angle_labels_mode") == "skip" else "platform",
        "platform_dir": str(pdir.resolve()),
        "load_images": load_images, "image_workers": commands.clamp(s.get("image_workers"), 1, 64, 16),
        "image_chunks": commands.clamp(s.get("image_chunks"), 1, 16, 4),
        "max_image_mb": commands.clamp(s.get("max_image_mb"), 1, 200, 25),
        "image_timeout_s": commands.clamp(s.get("image_timeout_s"), 30, 7200, 900),
        "images_wait_s": commands.clamp(s.get("images_wait_s"), 60, 86400, 3600),
    })
    out = store.out_dir(run_id)
    out.mkdir(parents=True, exist_ok=True)
    cmd = commands.run(s, input_path, out, len(uuids))
    try:
        job = context.jobs.start(cmd.title, cmd.script, display=cmd.display,
                                 env={"EU_AICDB_TOKEN": token, "PYTHONUNBUFFERED": "1"},
                                 lock_key=LOCK_KEY, meta={"step": SERVICE_ID, "run": run_id})
    except JobConflict as e:
        store.delete(run_id)
        raise HTTPException(409, str(e)) from e
    run = {"id": run_id, "created_at": time.time(), "uuids": uuids, "scopes": req.scopes, "aicdb_base_url": base,
           "concurrency": concurrency, "job_id": job.id, "results": {}, "finalized": False, "load_images": load_images}
    store.save(run)
    store.prune(_running)
    audit.record(SERVICE_ID, "run", target=f"run {run_id}", detail={"count": len(uuids), "scopes": req.scopes})
    return _public(run)


@router.get("/runs")
def list_runs():
    with store.lock:
        return [_public(_refresh(r), results=False) for r in store.all_runs()]


@router.get("/runs/{run_id}")
def get_run(run_id: str):
    with store.lock:
        return _public(_refresh(_run_or_404(run_id)))


@router.get("/runs/{run_id}/assessments/{uuid}")
def get_assessment(run_id: str, uuid: str):
    run = _run_or_404(run_id)
    uuid = uuid.lower()
    if uuid not in run["uuids"]:
        raise HTTPException(404, "that assessment is not in this run")
    data = store.detail(run_id, uuid)
    if data is None:
        with store.lock:
            res = _refresh(run).get("results", {}).get(uuid)
        if res is None:
            raise HTTPException(404, "no result yet for this assessment")
        return res
    return data


# ---- downloaded images ----------------------------------------------------------------------------------------
IMAGE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
IMAGE_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
IMAGE_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
                 "Content-Security-Policy": "default-src 'none'; sandbox"}
THUMB_PX = 360


def _image_dir(run_id: str, uuid: str) -> Path:
    """runs/<run>/out/images/<uuid>/ — validated ids; the folder must really be there (no symlink on the way)."""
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


def _inside(path: Path, folder: Path) -> bool:
    try:
        real = Path(os.path.realpath(path))
        return real.parent == Path(os.path.realpath(folder)) and real.is_file()
    except OSError:
        return False


def _regular(path: Path, folder: Path) -> bool:
    return path.is_file() and not path.is_symlink() and _inside(path, folder)


def _make_thumb(src: Path, dest: Path) -> bool:
    """Lazily, with Pillow from the APP env when importable; cached next to the image."""
    try:
        from PIL import Image
    except ImportError:
        return False
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.part")
    try:
        with Image.open(src) as im:
            if im.size[0] * im.size[1] > 120_000_000:   # decompression-bomb guard
                return False
            im.draft("RGB", (THUMB_PX, THUMB_PX))
            im.thumbnail((THUMB_PX, THUMB_PX))
            im.convert("RGB").save(tmp, "JPEG", quality=82)
        os.replace(tmp, dest)
        return True
    except Exception:  # noqa: BLE001 - a broken image simply has no thumbnail
        tmp.unlink(missing_ok=True)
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
        if thumb.is_symlink():
            raise HTTPException(404, "image not found")
        if not thumb.is_file() and full is not None:
            _make_thumb(full, thumb)
        if _regular(thumb, d):
            return FileResponse(thumb, media_type="image/jpeg", headers=dict(IMAGE_HEADERS))
    if full is None:
        raise HTTPException(404, "image not downloaded")
    return FileResponse(full, media_type=IMAGE_TYPES[full.suffix[1:]], headers=dict(IMAGE_HEADERS))


@router.delete("/runs/{run_id}")
def delete_run(run_id: str):
    run = _run_or_404(run_id)
    if _running(run):
        raise HTTPException(409, "this run is still running — cancel it first")
    store.delete(run_id)
    audit.record(SERVICE_ID, "delete", target=f"run {run_id}", detail={"count": len(run["uuids"])})
    return {"deleted": run_id}


# ---- export -------------------------------------------------------------------------------------------------
EXPORT_COLUMNS = ("uuid", "scope", "image_name", "prediction_id", "damage_type", "part", "area", "sub_area", "bbox",
                  "status", "removed_by", "rule_id", "rule", "detail", "note", "severity", "deduction",
                  "broken_fp_p", "score", "condition", "error", "angle_label", "angle_source", "image_file")


def export_rows(run: dict) -> list[list]:
    rows: list[list] = []
    for u in run["uuids"]:
        full = store.detail(run["id"], u)
        if not full or full.get("status") != "ok":
            err = (full or run.get("results", {}).get(u) or {}).get("error") or "no result"
            rows.append([u, "", "", "", "", "", "", "", "", "error", "", "", "", "", "", "", "", "", "", "", err,
                         "", "", ""])
            continue
        for scope, s in (full.get("scopes") or {}).items():
            images = {im.get("image_id"): im for im in s.get("images") or [] if isinstance(im, dict)}
            for d in s.get("damages") or []:
                im = images.get(d.get("image_id")) or {}
                rows.append([u, scope, d.get("image_name"), d.get("prediction_id"), d.get("damage_type"),
                             d.get("car_part") or d.get("part") or "", d.get("area"), d.get("sub_area"),
                             json.dumps(d.get("bbox")) if d.get("bbox") else "", d.get("status"),
                             d.get("step_label") or "", d.get("rule_id") or "", d.get("rule") or "",
                             d.get("detail") or "", d.get("note") or "", d.get("severity") or "",
                             "" if d.get("deduction") is None else d.get("deduction"),
                             "" if d.get("broken_fp_p") is None else d.get("broken_fp_p"),
                             s.get("score"), s.get("condition"), "", im.get("angle_label") or "",
                             im.get("angle_source") or "", im.get("file") or ""])
    return rows


def to_csv(run: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(EXPORT_COLUMNS)
    w.writerows([["" if v is None else v for v in r] for r in export_rows(run)])
    return buf.getvalue()


@router.get("/runs/{run_id}/export")
def export_run(run_id: str, format: str = "csv"):
    with store.lock:
        run = _refresh(_run_or_404(run_id))
    if format == "csv":
        body, media = to_csv(run), "text/csv"
    elif format == "json":
        body = json.dumps({"run": _public(run), "assessments": [store.detail(run_id, u) or run["results"].get(u)
                                                                for u in run["uuids"]]},
                          ensure_ascii=False, indent=1, default=str)
        media = "application/json"
    else:
        raise HTTPException(400, "format must be csv or json")
    return PlainTextResponse(body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="ai-score-{run_id}.{format}"'})


# ---- global search ------------------------------------------------------------------------------------------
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
            bits = [f"exterior {ext.get('score')}" if ext.get("score") is not None else "",
                    r.get("status") or "pending"]
            out.append({"title": u, "subtitle": f"AI score explain · {date} · " + " · ".join(b for b in bits if b),
                        "icon": "🧮", "ref": f"run:{run['id']}:{u}"})
            if len(out) >= limit:
                return out
    return out
