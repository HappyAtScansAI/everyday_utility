"""Paths and the job command line. Every value is shlex-quoted; the token is never on the command line."""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import Path

from app.core import platform as plat
from app.core.platform import bash_path

RUNNER = Path(__file__).resolve().with_name("runner.py")


@dataclass
class Command:
    title: str
    script: str
    display: str


def platform_dir(s: dict) -> Path:
    return Path(str(s.get("platform_dir") or "")).expanduser()


def python_path(s: dict) -> Path:
    value = str(s.get("platform_python") or "").strip()
    if value:
        return Path(value).expanduser()
    venv = platform_dir(s) / "venv"
    return venv / "Scripts" / "python.exe" if plat.IS_WINDOWS else venv / "bin" / "python"


def python_info(s: dict) -> dict:
    p = python_path(s)
    ok = p.is_file() and (plat.IS_WINDOWS or os.access(p, os.X_OK))
    return {"path": str(p), "found": ok}


def clamp(value, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(int(value), hi))
    except (TypeError, ValueError):
        return default


def run(s: dict, input_path: Path, out_dir: Path, n: int) -> Command:
    line = (f"cd {shlex.quote(bash_path(platform_dir(s)))} && exec {shlex.quote(bash_path(python_path(s)))} -u "
            f"{shlex.quote(bash_path(RUNNER))} --input {shlex.quote(bash_path(input_path))} "
            f"--out {shlex.quote(bash_path(out_dir))}")
    return Command(f"AI damage score explain ({n} assessment{'s' if n != 1 else ''})", line, line)


PROBE = ("import sys, os; sys.path.insert(0, os.getcwd()); "
         "from services import pipeline, aicdb_source, broken_fp, ai_interior_model, ai_damage_export; "
         "need = ['resolve_ai_model_damages', 'filter_labeled_to_visible', 'compute_severities', 'drop_roof_broken', "
         "'score_labeled', '_visible_allowed', '_sheet_allows_damage', '_is_angle_governed_part', "
         "'_required_angles', 'drop_factory_wheel_caps', 'car_angle_labels']; "
         "missing = [n for n in need if not hasattr(pipeline, n)]; "
         "print('ok: platform modules import' + (' — missing helpers: ' + ', '.join(missing) if missing else ''))")
