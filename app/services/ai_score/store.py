"""Score runs on disk: data/ai_score/runs/<id>/{run.json, out/<uuid>.json}. The last KEEP runs are kept.

run.json holds the uuids, options and the compact per-assessment results; out/<uuid>.json the full API answer.
Never the token."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid as _uuid
from pathlib import Path

from app.core import config

KEEP = 50
RUN_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
lock = threading.RLock()


def data_dir() -> Path:
    return config.DATA_DIR / "ai_score"


def runs_dir() -> Path:
    return data_dir() / "runs"


def run_dir(run_id: str) -> Path:
    if not RUN_ID_RE.match(run_id or ""):
        raise KeyError(run_id)
    return runs_dir() / run_id


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S-") + _uuid.uuid4().hex[:6]


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save(run: dict) -> None:
    with lock:
        _write_json(run_dir(run["id"]) / "run.json", run)


def out_dir(run_id: str) -> Path:
    return run_dir(run_id) / "out"


def explain_dir(run_id: str) -> Path:
    """The rule explainer's output: explain/<uuid>.json (written by runner.py)."""
    return run_dir(run_id) / "explain"


def write_input(run_id: str, data: dict) -> Path:
    p = run_dir(run_id) / "explain_input.json"
    _write_json(p, data)
    return p


def write_angles(run_id: str, uuid: str, data: dict) -> None:
    _write_json(run_dir(run_id) / "angles" / f"{uuid}.json", data)


def all_angles(run_id: str) -> dict:
    """{uuid: {rows, source}} saved by the score phase (car angles the score API used)."""
    out = {}
    d = run_dir(run_id) / "angles"
    for f in d.glob("*.json") if d.is_dir() else []:
        try:
            out[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return out


def explain_detail(run_id: str, uuid: str) -> dict | None:
    try:
        return json.loads((explain_dir(run_id) / f"{uuid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError):
        return None


def load(run_id: str) -> dict | None:
    try:
        p = run_dir(run_id) / "run.json"
    except KeyError:
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def all_runs() -> list[dict]:
    root = runs_dir()
    if not root.is_dir():
        return []
    runs = [r for d in root.iterdir() if d.is_dir() and RUN_ID_RE.match(d.name) for r in [load(d.name)] if r]
    return sorted(runs, key=lambda r: r.get("created_at", 0), reverse=True)


def write_detail(run_id: str, uuid: str, data: dict) -> None:
    _write_json(out_dir(run_id) / f"{uuid}.json", data)


def detail(run_id: str, uuid: str) -> dict | None:
    try:
        p = out_dir(run_id) / f"{uuid}.json"
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError):
        return None


def delete(run_id: str) -> None:
    with lock:
        shutil.rmtree(run_dir(run_id), ignore_errors=True)


def prune(is_running) -> None:
    """Keep the newest KEEP runs (a running one is never removed)."""
    with lock:
        for run in all_runs()[KEEP:]:
            if not is_running(run):
                delete(run["id"])
