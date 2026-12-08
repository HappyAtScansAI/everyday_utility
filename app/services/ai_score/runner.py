"""AI Damage Score Explainer — runner (executed with the PLATFORM's python, cwd = the platform server dir).

Standalone on purpose: it imports nothing from the Everyday Utility app (``app.*``), only the stdlib and the
platform's own modules. It runs the SAME internal scoring path as the platform's POST /api/ai_damage_score
(_run_ai_damage_score -> _score_exterior_scope / _score_interior_scope) but READ-ONLY and step by step, so every
detected damage can be explained: kept, removed (by which step and which rule) or kept-but-not-deducted.

Nothing is written anywhere except this run's own output folder (--out): no Mongo write, no file under the
platform's data dirs. The AICDB token arrives ONLY in the environment variable EU_AICDB_TOKEN; it is removed from
os.environ at once and masked ("••••") in everything this process prints or writes.

    <platform python> -u runner.py --input <run>/input.json --out <run>/out [--fixture-file f.json --no-dotenv]

Output (stdout, one line each):
    [k/N] <uuid8>… exterior: 31 detected → 12 kept, 19 removed (2 suppressed) · score 73.0 Fair
    AI_SCORE_RESULT {compact json}          one per assessment (full detail in <out>/<uuid>.json)
    [uuid8…] images 12/31                   image download progress (after the assessment's result line)
    AI_SCORE_IMAGES {uuid, total, ok, failed}  the assessment's images are done (detail JSON rewritten)
    AI_SCORE_DONE {counts}                  last line
    PLATFORM_IMPORT_ERROR <type>: <msg>     the platform modules could not be imported (wrong dir / venv)
    AI_SCORE_FATAL <msg>                    bad input / no token

Images (option load_images, default on): every image of the requested scopes is presigned with the platform's
downloader (GET <AICDB>/imagesdata/<image_id>/presign_url, the user's token) and streamed into
<out>/images/<uuid>/<image_id>.<jpg|png|webp> (+ <image_id>.thumb.jpg when Pillow imports) by one bounded pool per
run. Presigned URLs are credentials: they are masked like the token in everything printed or written.

Car angles (angle_labels_mode "platform" = Mongo, read-only): the app-Mongo cache rows (store.get_car_angle_rows),
else the prod rows (car_angle.fetch_rows) — never saved back (store.save_car_angle is never called).

--fixture-file (tests only, never a default): AICDB responses, car-angle rows, presign answers and image bytes come
from a JSON file instead of the network, and every socket connection is refused.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import traceback
from collections import Counter
from pathlib import Path

TOKEN_ENV = "EU_AICDB_TOKEN"
MASK = "••••"
MIN_TOKEN_LEN = 8  # shorter values are refused: masking them would garble ordinary output
SCOPES = ("exterior", "interior")

# ---------------------------------------------------------------------------------------------------------------
# secrets: the token is masked in every byte this process prints or writes
# ---------------------------------------------------------------------------------------------------------------
_SECRETS: list[str] = []


def _clean_token(value: str | None) -> str:
    t = (value or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    return t


_SECRETS_LOCK = threading.Lock()


def redact(text: str) -> str:
    for s in list(_SECRETS):
        if s and s in text:
            text = text.replace(s, MASK)
    return text


def add_secret_url(url: str) -> None:
    """A presigned URL is a credential: mask it (and its query string / path, which libraries print alone)."""
    url = str(url or "")
    if not url:
        return
    parts = {url}
    if "?" in url:
        q = url.split("?", 1)[1]
        if len(q) >= 8:
            parts.add(q)
        rest = url.split("://", 1)[-1]
        if "/" in rest:
            parts.add("/" + rest.split("/", 1)[1])   # path?query, as urllib3 prints it
    with _SECRETS_LOCK:
        _SECRETS[:] = sorted(set(_SECRETS) | {p for p in parts if len(p) >= 8}, key=len, reverse=True)


class _Redacting:
    """Wraps stdout / stderr: any occurrence of the token (or "Bearer <token>") becomes ••••."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, s):
        return self._stream.write(redact(s) if isinstance(s, str) else s)

    def flush(self):
        return self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _scrub_native_env(name: str) -> bool:
    """Overwrite the variable's value in the process's ORIGINAL environment block.

    os.environ.pop only unsets the C-level pointer: the bytes stay in the block the kernel exposes as
    /proc/<pid>/environ (readable by the same OS user, `ps e`). Zeroing them in place (Linux, glibc environ)
    removes the token from there too. Best effort: False when it could not be done (other OS / no libc)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes
        environ = ctypes.POINTER(ctypes.c_void_p).in_dll(ctypes.CDLL(None), "environ")
        prefix = (name + "=").encode()
        done = False
        i = 0
        while environ[i]:
            addr = environ[i]
            entry = ctypes.string_at(addr)
            if entry.startswith(prefix):
                ctypes.memset(addr + len(prefix), 0, len(entry) - len(prefix))
                done = True
            i += 1
        return done
    except Exception:  # noqa: BLE001 - never fatal; os.environ.pop below still runs
        return False


def _install_token() -> str:
    raw = os.environ.get(TOKEN_ENV, "")
    if raw:
        _scrub_native_env(TOKEN_ENV)                        # gone from /proc/<pid>/environ as well
    token = _clean_token(os.environ.pop(TOKEN_ENV, ""))   # gone from the environment before anything else runs
    token = token or _clean_token(raw)
    if token:
        _SECRETS[:] = sorted({f"Bearer {token}", f"bearer {token}", token}, key=len, reverse=True)
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
        setattr(sys, name, _Redacting(stream))
    return token


_OUT_LOCK = threading.Lock()


def emit(line: str) -> None:
    """One whole line, never interleaved with another thread's line."""
    with _OUT_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


# ---------------------------------------------------------------------------------------------------------------
# guards: read-only + (fixture mode) offline
# ---------------------------------------------------------------------------------------------------------------
class ReadOnlyViolation(RuntimeError):
    pass


def _blocked(name: str):
    def fn(*_a, **_k):
        raise ReadOnlyViolation(f"{name}() is blocked: the explainer is read-only")
    return fn


def _noop(*_a, **_k):
    return None


BLOCKED_WRITES: list[str] = []   # soft-blocked write attempts (each a function name) — reported in AI_SCORE_DONE


def _soft_blocked(name: str):
    """A best-effort cache write the platform code makes in passing: skipped (returns None), but counted."""
    def fn(*_a, **_k):
        BLOCKED_WRITES.append(name)
        return None
    fn.__eu_soft_blocked__ = name  # type: ignore[attr-defined]
    return fn


def _install_offline_guard() -> None:
    def refuse(*_a, **_k):
        raise OSError("network disabled (fixture mode)")
    socket.socket.connect = refuse          # type: ignore[assignment]
    socket.socket.connect_ex = refuse       # type: ignore[assignment]
    socket.create_connection = refuse       # type: ignore[assignment]


def _install_read_only_guards(m: dict) -> None:
    export, src = m["export"], m["aicdb_source"]
    for name in ("save_to_core", "delete_from_core", "log_exception", "clear_exception"):
        if hasattr(export, name):
            setattr(export, name, _blocked(f"ai_damage_export.{name}"))
    for name in ("write_assessment", "save_assessment"):
        if hasattr(src, name):
            setattr(src, name, _blocked(f"aicdb_source.{name}"))
    try:  # car-angle caching writes (app Mongo / CSV): skipped, reads stay as they are
        from services import store  # type: ignore
        for name in ("save_car_angle", "backfill_car_angle_from_csv", "write_car_angle_csv", "delete_car_angle"):
            if hasattr(store, name):
                setattr(store, name, _soft_blocked(f"store.{name}"))
    except Exception:  # noqa: BLE001 - optional module
        pass
    pl = m.get("pl")
    if pl is not None and hasattr(pl, "ensure_car_angle"):     # writes car_angle.csv under the platform data dir
        pl.ensure_car_angle = _soft_blocked("pipeline.ensure_car_angle")
    angle = getattr(pl, "_angle", None) if pl is not None else None
    if angle is not None and hasattr(angle, "fetch_for_assessment"):   # writes a CSV
        angle.fetch_for_assessment = _soft_blocked("car_angle.fetch_for_assessment")
    dl = m.get("downloader")
    for name in ("download_images_presign", "_download_image"):   # write under the platform data dirs
        if dl is not None and hasattr(dl, name):
            setattr(dl, name, _blocked(f"downloader.{name}"))
    try:  # belt and braces: no Mongo write can leave this process
        from pymongo.collection import Collection  # type: ignore
        for name in ("insert_one", "insert_many", "update_one", "update_many", "replace_one", "delete_one",
                     "delete_many", "bulk_write", "find_one_and_update", "find_one_and_replace",
                     "find_one_and_delete", "drop"):
            if hasattr(Collection, name):
                setattr(Collection, name, _blocked(f"pymongo Collection.{name}"))
    except Exception:  # noqa: BLE001 - pymongo not installed
        pass


# ---------------------------------------------------------------------------------------------------------------
# platform loading
# ---------------------------------------------------------------------------------------------------------------
def load_platform(platform_dir: Path, base_url: str, *, dotenv: bool) -> dict:
    sys.path.insert(0, str(platform_dir))
    if dotenv:  # exactly like main.py: load_dotenv(APP_DIR / ".env"); values are never printed
        try:
            from dotenv import load_dotenv  # type: ignore
            load_dotenv(platform_dir / ".env")
        except ImportError:
            pass
    os.environ["AICDB_BASE_URL"] = base_url            # the configured URL wins over .env
    os.environ["AU_AI_MODEL_IN_MEMORY"] = "true"       # in-memory path: nothing under the platform data dirs
    try:
        from services import pipeline as pl  # type: ignore
        from services import aicdb_source, broken_fp  # type: ignore
        from services import ai_interior_model as interior  # type: ignore
        from services import ai_damage_export as export  # type: ignore
    except Exception as e:  # noqa: BLE001
        emit(f"PLATFORM_IMPORT_ERROR {type(e).__name__}: {e}")
        sys.stdout.flush()
        os._exit(3)
    m = {"pl": pl, "aicdb_source": aicdb_source, "broken_fp": broken_fp, "interior": interior, "export": export}
    for key, mod in (("downloader", "downloader"), ("store", "store"), ("car_angle", "car_angle")):
        try:   # optional: images / car angles degrade (per-image error / note), never the scoring
            m[key] = __import__(f"services.{mod}", fromlist=[mod])
        except Exception:  # noqa: BLE001
            m[key] = None
    _install_read_only_guards(m)
    return m


def _main_py_functions(platform_dir: Path) -> dict:
    """FunctionDef nodes + source of main.py (parsed, never imported: importing it starts the whole API)."""
    path = platform_dir / "main.py"
    try:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return {}
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _get_condition_from(fns: dict):
    node = fns.get("get_condition")
    if node is not None:
        try:
            ns: dict = {}
            exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py:get_condition", "exec"), ns)  # noqa: S102
            return ns["get_condition"], None
        except Exception as e:  # noqa: BLE001
            note = f"get_condition from main.py unusable ({type(e).__name__}); built-in copy used"
    else:
        note = "get_condition not found in main.py; built-in copy used"

    def get_condition(score: float) -> str:
        if score >= 90:
            return "Excellent"
        if score >= 80:
            return "Good"
        if score > 69:
            return "Fair"
        if score > 49:
            return "Poor"
        return "Unacceptable"
    return get_condition, note


def _called_names(node) -> set[str]:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


_SUSPECT = re.compile(r"filter|drop|select|remove|apply|dedup|prune|exclude", re.I)


def drift_check(m: dict, fns: dict) -> list[str]:
    """Warnings when the platform's scoring path calls something this explainer does not mirror."""
    warnings: list[str] = []

    def check(where: str, names: set[str] | None, expected: list[str], known: set[str]) -> None:
        if names is None:
            warnings.append(f"{where}: source not readable — attribution not verified against it")
            return
        for e in expected:
            if e not in names:
                warnings.append(f"{where} no longer calls {e}()")
        for n in sorted(names - set(expected) - known):
            if _SUSPECT.search(n):
                warnings.append(f"{where} now also calls {n}() — not mirrored by the explainer")

    try:
        names = _called_names(ast.parse(inspect.getsource(m["pl"].resolve_ai_model_damages).strip()))
    except (OSError, TypeError, SyntaxError):
        names = None
    check("pipeline.resolve_ai_model_damages", names,
          ["enrich_assessment", "compute_severities", "filter_labeled_to_visible", "apply", "drop_roof_broken"],
          {"compute_visible_parts", "load_or_compute", "_angle_labels_for"})
    ext = fns.get("_score_exterior_scope")
    check("main._score_exterior_scope", _called_names(ext) if ext else None,
          ["resolve_ai_model_damages", "score_labeled"], {"assessment_for"})
    intr = fns.get("_score_interior_scope")
    check("main._score_interior_scope", _called_names(intr) if intr else None,
          ["resolve_interior_damages", "best_interior_views", "filter_interior_visible", "select_interior_damages",
           "score_interior"], {"assessment_for"})
    return warnings


# ---------------------------------------------------------------------------------------------------------------
# damage identity + tracking
# ---------------------------------------------------------------------------------------------------------------
RULES = {  # rule_id -> short label (aggregations); each damage also carries a specific `rule` text + `detail`
    "aicdb_rejected": "Rejected upstream (AICDB false-positive list)",
    "aicdb_excluded": "Excluded upstream (AICDB excluded predictions)",
    "enrich_dedup": "Overlapping duplicate — the more severe damage kept",
    "rust": "Rust is never scored",
    "enrich_unclassified": "Dropped at enrich (unclassified)",
    "factory_caps": "Factory wheel caps (all four missing)",
    "sheet": "Scoring sheet has no rule for this damage type on the part",
    "no_area": "No area / sub_area resolved",
    "angle": "Angle-governed part seen from the wrong car angle",
    "not_best_view": "Not the most-visible view of the part",
    "visibility_unclassified": "Visibility filter (unclassified)",
    "broken_fp": "Broken false-positive model",
    "roof_broken": "Broken on the roof is never scored",
    "interior_not_best_view": "Not on the part's best interior view",
    "interior_nested": "Nested inside a larger identical damage",
    "step_unclassified": "Removed by a step (unclassified)",
    "suppressed": "Kept but not deducted (one deduction per part)",
}


def _num(v, nd=1):
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return None


def _bbox(b):
    if isinstance(b, (list, tuple)) and len(b) >= 4:
        return [_num(x) for x in b[:4]]
    return None


# ---- coordinates: the AICDB payload is in image pixels — bounding_box [x1, y1, x2, y2] (enrich / compute_severities
# use b[2] - b[0] as the width) and polygon as one flat ring [[x0, y0, x1, y1, ...]], several rings, [[x, y], ...] or a
# bare flat list (enrich._rings / visible_parts._rings). Also accepted, for robustness: dict boxes, an xywh list (a
# "box" whose x2 < x1 or y2 < y1 cannot be xyxy) and normalized 0..1 values (scaled by the image's width / height).
def _floats(seq) -> list | None:
    try:
        return [float(v) for v in seq]
    except (TypeError, ValueError):
        return None


def norm_bbox(b, width=None, height=None) -> tuple[list | None, str | None]:
    """-> ([x1, y1, x2, y2] in pixels, encoding) — encoding one of xyxy, xywh, normalized_xyxy, normalized_xywh,
    dict_xyxy, dict_xywh; (None, None) when unusable."""
    enc = None
    if isinstance(b, dict):
        g = {str(k).lower(): v for k, v in b.items()}
        if all(k in g for k in ("x1", "y1", "x2", "y2")):
            a, enc = _floats([g["x1"], g["y1"], g["x2"], g["y2"]]), "dict_xyxy"
        elif all(k in g for k in ("xmin", "ymin", "xmax", "ymax")):
            a, enc = _floats([g["xmin"], g["ymin"], g["xmax"], g["ymax"]]), "dict_xyxy"
        else:
            x, y = g.get("x", g.get("left")), g.get("y", g.get("top"))
            w, h = g.get("w", g.get("width")), g.get("h", g.get("height"))
            v = _floats([x, y, w, h])
            if v is None:
                return None, None
            a, enc = [v[0], v[1], v[0] + v[2], v[1] + v[3]], "dict_xywh"
    elif isinstance(b, (list, tuple)) and len(b) >= 4:
        a = _floats(b[:4])
        if a is not None:
            if a[2] < a[0] or a[3] < a[1]:      # cannot be x2 / y2: an xywh box
                a, enc = [a[0], a[1], a[0] + a[2], a[1] + a[3]], "xywh"
            else:
                enc = "xyxy"
    else:
        return None, None
    if a is None:
        return None, None
    w, h = _num(width, 3) or 0, _num(height, 3) or 0
    if w > 1 and h > 1 and all(0.0 <= v <= 1.0 for v in a) and any(v > 0 for v in a):
        a = [a[0] * w, a[1] * h, a[2] * w, a[3] * h]
        enc = "normalized_" + enc.replace("dict_", "")
    x1, x2 = sorted((a[0], a[2]))
    y1, y2 = sorted((a[1], a[3]))
    return [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)], enc


def norm_polygon(poly, width=None, height=None) -> list:
    """-> rings, each a list of [x, y] pixel points (rings with < 3 points dropped), like the platform's _rings."""
    if not poly or not isinstance(poly, (list, tuple)):
        return []
    first = poly[0]
    if isinstance(first, (int, float, dict)):                      # bare flat list / [{x, y}, ...]
        raw = [poly]
    elif isinstance(first, (list, tuple)) and first and isinstance(first[0], (int, float)):
        if len(poly) >= 3 and all(isinstance(q, (list, tuple)) and len(q) == 2 for q in poly):
            raw = [poly]                                           # [[x, y], ...]: one ring of pairs
        else:
            raw = poly                                             # [[x0, y0, x1, y1, ...], ...] flat rings
    else:
        raw = poly                                                 # rings of pairs / of {x, y}
    rings = []
    for ring in raw:
        if not ring or not isinstance(ring, (list, tuple)):
            continue
        if isinstance(ring[0], dict):
            pts = [_floats([q.get("x"), q.get("y")]) for q in ring if isinstance(q, dict)]
        elif isinstance(ring[0], (int, float)):
            pts = [_floats(ring[i:i + 2]) for i in range(0, len(ring) - 1, 2)]
        else:
            pts = [_floats(q[:2]) for q in ring if isinstance(q, (list, tuple)) and len(q) >= 2]
        pts = [q for q in pts if q is not None]
        if len(pts) >= 3:
            rings.append(pts)
    w, h = _num(width, 3) or 0, _num(height, 3) or 0
    flat = [v for r in rings for q in r for v in q]
    if flat and w > 1 and h > 1 and all(0.0 <= v <= 1.0 for v in flat) and any(v > 0 for v in flat):
        rings = [[[x * w, y * h] for x, y in r] for r in rings]
    return [[[round(x, 1), round(y, 1)] for x, y in r] for r in rings]


def _ring_area(r: list) -> float:
    return abs(sum(r[i][0] * r[(i + 1) % len(r)][1] - r[(i + 1) % len(r)][0] * r[i][1] for i in range(len(r)))) / 2


def geometry(pred: dict, width, height) -> dict:
    """Pixel-space geometry of one prediction + the original encoding (kept as it came)."""
    box, enc = norm_bbox(pred.get("bounding_box"), width, height)
    rings = norm_polygon(pred.get("polygon"), width, height)
    if box is None and rings:
        xs = [q[0] for r in rings for q in r]
        ys = [q[1] for r in rings for q in r]
        box, enc = [min(xs), min(ys), max(xs), max(ys)], "from_polygon"
    return {"bounding_box": box, "polygon": max(rings, key=_ring_area) if rings else None,
            "polygon_rings": rings or None, "coords": enc,
            "bounding_box_raw": pred.get("bounding_box"), "polygon_raw": pred.get("polygon")}


TAG = "_eu_key"  # private identity tag injected into each raw prediction; the platform steps copy it along


def keyed(data: dict) -> list[tuple[str, dict, dict]]:
    """[(key, image, pred)] — the injected identity tag when present (so a damage keeps its key through every step
    even when two look identical); otherwise image + prediction id, else image + damage type + rounded bbox
    (#n on a clash, in input order)."""
    out = []
    for im in (data or {}).get("images", []) or []:
        iid = im.get("image_id", im.get("image_name"))
        seen: dict[str, int] = {}
        for p in im.get("damage_predictions", []) or []:
            if p.get(TAG) is not None:
                out.append((p[TAG], im, p))
                continue
            pid = p.get("prediction_id")
            if pid is not None:
                base = f"{iid}|{pid}"
            else:
                dtype = p.get("damage_type_raw", p.get("damage_type"))
                base = f"{iid}|{dtype}|{json.dumps(_bbox(p.get('bounding_box')))}"
            n = seen.get(base, 0) + 1
            seen[base] = n
            out.append((base if n == 1 else f"{base}#{n}", im, p))
    return out


def tag_damages(raw: dict) -> dict:
    """Copy of `raw` whose predictions carry their key in TAG (the input dicts are not modified)."""
    images = []
    for im in raw.get("images", []) or []:
        preds = [{**p, TAG: k} for k, _i, p in keyed({"images": [im]})]
        images.append({**im, "damage_predictions": preds} if "damage_predictions" in im else im)
    return {**raw, "images": images}


def retag_positional(src: dict, dst: dict) -> None:
    """A step that rebuilds every prediction (interior part placement) drops TAG: copy it back by position,
    only where image + prediction order provably match."""
    for a, b in zip(src.get("images", []) or [], dst.get("images", []) or []):
        if a.get("image_id") != b.get("image_id"):
            continue
        pa, pb = a.get("damage_predictions") or [], b.get("damage_predictions") or []
        if len(pa) != len(pb) or any(x.get("prediction_id") != y.get("prediction_id") for x, y in zip(pa, pb)):
            continue
        for x, y in zip(pa, pb):
            if x.get(TAG) is not None and isinstance(y, dict):
                y[TAG] = x[TAG]


def signatures(data: dict) -> Counter:
    """Multiset of what a kept damage IS (no tag): compares the explainer's result with the platform's."""
    c: Counter = Counter()
    for im in (data or {}).get("images", []) or []:
        for p in im.get("damage_predictions", []) or []:
            c[json.dumps([im.get("image_id", im.get("image_name")), p.get("prediction_id"), p.get("damage_type"),
                          _bbox(p.get("bounding_box")), _num(p.get("score"), 4), p.get("area"), p.get("sub_area")],
                         default=str)] += 1
    return c


_FIELDS = ("part", "car_part", "sub_part", "area", "sub_area", "severity", "severity_pct", "severity_method",
           "car_part_source", "damage_type_sheet")


class Tracker:
    def __init__(self, scope: str):
        self.scope = scope
        self.records: dict[str, dict] = {}
        self.raw_preds: dict[str, dict] = {}   # key -> the raw prediction (geometry for the image viewer)
        self.funnel: list[dict] = []

    def start(self, raw: dict) -> None:
        for key, im, p in keyed(raw):
            self.records[key] = self._record(key, im, p, "kept")
            self.raw_preds[key] = p
        self.funnel.append({"step": "detected", "label": "Detected", "count": len(self.records)})
        for im in raw.get("images", []) or []:  # AICDB-side lists: never reach the scoring path
            for kind, lst, rule_id, text in (
                    ("fp", im.get("rejected_false_positives"), "aicdb_rejected",
                     "rejected upstream (AICDB false-positive list)"),
                    ("ex", im.get("excluded_damage_predictions"), "aicdb_excluded",
                     "excluded upstream (AICDB excluded predictions — never scored; Broken-FP model input only)")):
                for i, item in enumerate(lst or []):
                    if not isinstance(item, dict):
                        continue
                    p = item.get("original") if isinstance(item.get("original"), dict) else item
                    key = f"{kind}:{im.get('image_id', im.get('image_name'))}|{p.get('prediction_id', i)}"
                    rec = self._record(key, im, p, "upstream")
                    self.raw_preds[key] = p
                    rec.update(step="aicdb", step_label="AICDB (upstream)", rule_id=rule_id, rule=text, detail="")
                    self.records[key] = rec

    def _record(self, key: str, im: dict, p: dict, status: str) -> dict:
        return {
            "key": key, "scope": self.scope, "image_id": im.get("image_id"), "image_name": im.get("image_name"),
            "prediction_id": p.get("prediction_id"), "damage_type": p.get("damage_type"),
            "damage_subtype": p.get("damage_subtype"), "score": _num(p.get("score"), 3),
            "bbox": _bbox(p.get("bounding_box")), "nested_subpart": p.get("nested_subpart"),
            "part": None, "car_part": None, "sub_part": None, "area": None, "sub_area": None, "severity": None,
            "status": status, "step": None, "step_label": None, "rule_id": None, "rule": None, "detail": None,
            "deduction": None, "priority": None, "broken_fp_p": None, "note": None,
        }

    def fields(self, data: dict) -> None:
        for key, _im, p in keyed(data):
            rec = self.records.get(key)
            if rec is not None:
                for f in _FIELDS:
                    if f in p:
                        rec[f] = p.get(f) if f != "severity_pct" else _num(p.get(f))

    def step(self, name: str, label: str, before: dict, after: dict, explain) -> None:
        after_keys = {k for k, _im, _p in keyed(after)}
        for key, im, p in keyed(before):
            rec = self.records.get(key)
            if key in after_keys or rec is None or rec["status"] != "kept":
                continue
            rec.update(status="removed", step=name, step_label=label)
            try:
                rule_id, rule, detail = explain(key, im, p)
            except Exception as e:  # noqa: BLE001 - an explanation must never break the run
                rule_id, rule, detail = "step_unclassified", f"{label} (unclassified)", f"{type(e).__name__}: {e}"
            rec.update(rule_id=rule_id, rule=rule, detail=detail)
        self.funnel.append({"step": name, "label": f"after {label}", "count": len(after_keys)})

    def kept_keys(self) -> set[str]:
        return {k for k, r in self.records.items() if r["status"] in ("kept", "suppressed")}

    def apply_scores(self, final: dict, details: list[dict], reason_no_rule) -> None:
        by_image: dict = {}
        for d in details:
            by_image.setdefault(d.get("image_id"), []).append(d)
        for im in final.get("images", []) or []:
            rows = list(by_image.get(im.get("image_id"), []))
            preds = [(k, p) for k, i2, p in keyed({"images": [im]})]
            for (key, p), d in zip(preds, rows):
                rec = self.records.get(key)
                if rec is None:
                    continue
                rec["deduction"] = _num(d.get("deduction"), 2)
                rec["priority"] = d.get("priority")
                rec["damage_type_sheet"] = d.get("damage_type_sheet")
                where = f"{d.get('area')}|{d.get('sub_area')}"
                rec["scorer_suppressed"] = bool(d.get("suppressed"))
                if d.get("suppressed") and d.get("area") and d.get("sub_area"):
                    rec.update(status="suppressed", step="scorer", step_label="scorer", rule_id="suppressed",
                               rule=f"kept but not deducted: {where} already deducts via prediction "
                                    f"{d.get('suppressed_by')} (one deduction per part — highest priority wins)",
                               detail=f"this damage: priority {d.get('priority')}, deduction {d.get('deduction')}")
                elif (d.get("priority") is not None and d.get("priority") < 0) or not d.get("deduction"):
                    rec["note"] = "kept, no deduction: " + reason_no_rule(p, d)

    def summary(self) -> dict:
        recs = list(self.records.values())
        detected = sum(1 for r in recs if r["status"] != "upstream")
        return {
            "detected": detected,
            "kept": sum(1 for r in recs if r["status"] == "kept"),
            "removed": sum(1 for r in recs if r["status"] == "removed"),
            "suppressed": sum(1 for r in recs if r["status"] == "suppressed"),
            "upstream": sum(1 for r in recs if r["status"] == "upstream"),
            "deducting": sum(1 for r in recs if r["status"] == "kept" and (r["deduction"] or 0) > 0),
        }

    def rule_counts(self) -> dict:
        """Rules of the scoring code: removals + kept-but-not-deducted (never the AICDB-side lists)."""
        out: dict = {}
        for r in self.records.values():
            if r["status"] in ("removed", "suppressed") and r["rule_id"]:
                out[r["rule_id"]] = out.get(r["rule_id"], 0) + 1
        return out

    def upstream_counts(self) -> dict:
        """AICDB-side lists: these predictions never entered the scoring code."""
        out: dict = {}
        for r in self.records.values():
            if r["status"] == "upstream" and r["rule_id"]:
                out[r["rule_id"]] = out.get(r["rule_id"], 0) + 1
        return out


# ---------------------------------------------------------------------------------------------------------------
# the explainer
# ---------------------------------------------------------------------------------------------------------------
def _iou(a, b) -> float:
    if not a or not b or len(a) < 4 or len(b) < 4:
        return 0.0
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    ua = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1]) + max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def _who(q: dict) -> str:
    pid = q.get("prediction_id")
    return f"prediction {pid}" if pid is not None else f"{q.get('damage_type')} at {_bbox(q.get('bounding_box'))}"


def dedup_clusters(preds: list, iou_fn, thr: float) -> dict:
    """The platform's enrich dedup grouping, re-run: union-find over boxed damages with IoU >= thr (transitive).
    {id(pred) -> {"members": [preds], "links": {id(pred) -> [(other, iou)]}}} for every pred in a group of 2+."""
    n = len(preds)
    boxes = [(d.get("bounding_box") if (d.get("bounding_box") and len(d.get("bounding_box")) >= 4) else None)
             for d in preds]
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    links: dict = {i: [] for i in range(n)}
    for i in range(n):
        if boxes[i] is None:
            continue
        for j in range(i + 1, n):
            if boxes[j] is None:
                continue
            v = iou_fn(boxes[i], boxes[j])
            if v >= thr:
                links[i].append((j, v))
                links[j].append((i, v))
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups: dict = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out: dict = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        info = {"members": [preds[i] for i in members],
                "links": {id(preds[i]): [(preds[j], v) for j, v in links[i]] for i in members}}
        for i in members:
            out[id(preds[i])] = info
    return out


def explain_dedup(p: dict, surv: set, cluster: dict | None, thr) -> tuple[str, str, str]:
    detail = (f"Within one image, damages whose boxes overlap by IoU ≥ {thr} form one cluster — transitively "
              "(A overlaps B and B overlaps C ⇒ A, B, C are one cluster, even when A and C barely overlap). Only one "
              "damage per cluster survives: the most severe damage type, then the higher detection score, then the "
              "first seen.")
    if not cluster:
        return "enrich_dedup", "overlapping duplicate (dedup cluster)", detail
    winners = [q for q in cluster["members"] if id(q) in surv]
    if not winners:
        return "enrich_dedup", f"overlapping duplicate (dedup cluster of {len(cluster['members'])})", detail
    w = winners[0]
    direct = dict((id(q), v) for q, v in cluster["links"].get(id(p), []))
    size = len(cluster["members"])
    if id(w) in direct:
        return ("enrich_dedup",
                f"overlapping duplicate of {w.get('damage_type')} ({_who(w)}) — IoU {direct[id(w)]:.2f} ≥ {thr}; "
                f"the cluster of {size} keeps {_who(w)}", detail)
    via, via_iou = max(cluster["links"].get(id(p), []), key=lambda qv: qv[1], default=(None, 0.0))
    own = _iou(_bbox(p.get("bounding_box")), _bbox(w.get("bounding_box")))
    chain = f"chain via {_who(via)}, IoU {via_iou:.2f} ≥ {thr}" if via is not None else "transitive overlap"
    return ("enrich_dedup",
            f"in an overlap cluster of {size} kept as {w.get('damage_type')} ({_who(w)}) — {chain}; "
            f"its own IoU with the kept damage is only {own:.2f}", detail)


def _ingest_angle_row_fallback(row: dict, ranks: dict, labels: dict, default_aid: str = "") -> None:
    """pl._ingest_angle_row, for a platform that renamed it (labels only; no rank table)."""
    label = str(row.get("label") or "").strip()
    aid = str(row.get("assessment_id") or default_aid or "").strip()
    fn = str(row.get("file_name") or "").strip()
    if aid and fn and label:
        labels.setdefault(aid, {})[fn] = label


_ANGLE_SAFE_FIELDS = ("label", "rank", "confidence", "score", "probability", "angle")


def _safe_angle_row(row: dict, rank) -> dict:
    """Only short, display-safe fields of a car-angle row (never URLs: they may carry credentials)."""
    out = {}
    for k in _ANGLE_SAFE_FIELDS:
        v = row.get(k)
        if v is None or isinstance(v, (dict, list)):
            continue
        if isinstance(v, str) and ("://" in v or len(v) > 120):
            continue
        out[k] = v
    if rank is not None and "rank" not in out:
        out["rank"] = rank
    return out


class Explainer:
    def __init__(self, m: dict, opts: dict, token: str, get_condition, drift: list[str]):
        self.m = m
        self.pl = m["pl"]
        self.opts = opts
        self.token = token
        self.get_condition = get_condition
        self.drift = drift
        self.base_url = opts["aicdb_base_url"]
        # on_fetched(uuid, by_tag) -> {str(image_id): file key}: called right after the tag-analysis fetch so the
        # image downloads start in parallel with the scoring (set by main when images are loaded)
        self.on_fetched = None

    # ---- errors ------------------------------------------------------------------------------------------------
    def classify(self, exc: Exception, uuid: str) -> str:
        src = self.m["aicdb_source"]
        msg = redact(str(exc)).replace(uuid, "<uuid>")
        low = msg.lower()
        if isinstance(exc, getattr(src, "AICDBNoImagesError", ())):
            return msg.replace("<uuid>", uuid)
        if re.search(r"\b40[13]\b", msg) or "unauthorized" in low or "forbidden" in low:
            return "token rejected by AICDB (expired?)"
        if any(s in low for s in ("connection refused", "connectionerror", "max retries", "failed to establish",
                                  "name or service not known", "nodename nor servname", "network disabled",
                                  "timed out", "newconnectionerror", "getaddrinfo")):
            return f"AICDB not reachable at {self.base_url}"
        return f"{type(exc).__name__}: {msg.replace('<uuid>', uuid)}"[:600]

    # ---- angle labels (shared by both scopes, like main._ai_angle_labels) --------------------------------------
    def angle_labels(self, uuid: str) -> tuple[dict, str | None]:
        info = self.angle_info(uuid)
        return info["labels"], info["note"]

    def angle_info(self, uuid: str) -> dict:
        """The in-memory path of pl.car_angle_labels, READ-ONLY: the app-Mongo cache rows (store.get_car_angle_rows),
        else the prod core.assessment_files rows (car_angle.fetch_rows) — and NOT store.save_car_angle afterwards.
        Rows -> {file_name -> label} with the platform's own pl._ingest_angle_row. These exact labels feed the
        scoring run, so the explanation and the image viewer agree. Any failure -> {} + a note (as the platform)."""
        out = {"labels": {}, "ranks": {}, "rows": {}, "source": None, "note": None}
        if self.opts.get("angle_labels_mode") == "skip":
            out["note"] = "car-angle labels skipped (setting) — polygon-visibility fallback"
            return out
        pl, store = self.pl, self.m.get("store")
        try:
            rows, source = [], None
            # rows the score API itself used (GET <score api>/api/car_angle/<uuid>, fetched by the app before this
            # run started): the explainer then scores with exactly the API's angles
            given = (self.opts.get("angle_rows") or {}).get(uuid)
            if given:
                rows, source = list(given), (self.opts.get("angle_rows_source") or {}).get(uuid) or "score API"
            get_rows = getattr(store, "get_car_angle_rows", None)
            if not rows and get_rows is not None:
                rows = list(get_rows(uuid) or [])
                source = "app mongo cache" if rows else None
            if not rows:
                angle = getattr(pl, "_angle", None) or self.m.get("car_angle")
                fetch = getattr(angle, "fetch_rows", None)
                if fetch is not None:
                    rows = list(fetch(uuid) or [])          # no save_car_angle: the explainer never writes
                    source = "prod core.assessment_files" if rows else None
            ranks: dict = {}
            labels: dict = {}
            ingest = getattr(pl, "_ingest_angle_row", None) or _ingest_angle_row_fallback
            for row in rows:
                if isinstance(row, dict):
                    ingest(row, ranks, labels, default_aid=uuid)
            out["labels"] = dict(labels.get(uuid, {}))
            out["ranks"] = dict(ranks.get(uuid, {}))
            for row in rows:
                if not isinstance(row, dict):
                    continue
                fn = str(row.get("file_name") or "").strip()
                aid = str(row.get("assessment_id") or uuid).strip()
                if fn and aid == uuid and fn in out["labels"]:
                    out["rows"][fn] = _safe_angle_row(row, out["ranks"].get(fn))
            out["source"] = source if out["labels"] else None
            if not out["labels"]:
                out["note"] = "no car-angle labels for this assessment — polygon-visibility fallback"
        except Exception as e:  # noqa: BLE001 - optional, exactly like _ai_angle_labels
            out.update(labels={}, ranks={}, rows={}, source=None,
                       note=f"car-angle labels unavailable ({type(e).__name__}) — polygon-visibility fallback")
        return out

    # ---- exterior ----------------------------------------------------------------------------------------------
    def exterior(self, uuid: str, by_tag: dict, labels: dict, required: bool) -> dict | None:
        pl, src, bfp, export = self.pl, self.m["aicdb_source"], self.m["broken_fp"], self.m["export"]
        raw0 = src.assessment_for(by_tag, ["exterior"])
        if not raw0.get("images"):
            if required:
                raise src.AICDBNoImagesError(f"No exterior images returned from the AICDB tag-analysis API for {uuid}.")
            return None
        raw = tag_damages(raw0)
        t = Tracker("exterior")
        t.start(raw)
        enrich = pl._enrich
        notes: list[str] = []

        # 1) enrich (IoU dedup, rust, area / sub_area)
        dedup = getattr(enrich, "_dedup_overlapping_damages", None)
        thr = getattr(enrich, "DEDUP_IOU_THRESHOLD", None)
        iou_fn = getattr(enrich, "_bbox_iou", None) or _iou
        dd: dict = {}   # id(image) -> (survivor ids | None, clusters)
        for im in raw.get("images", []) or []:
            preds = im.get("damage_predictions", []) or []
            try:
                surv = {id(s) for s in dedup(preds)} if dedup else None
            except Exception:  # noqa: BLE001
                surv = None
            try:
                clusters = dedup_clusters(preds, iou_fn, thr if thr is not None else 0.6)
            except Exception:  # noqa: BLE001
                clusters = {}
            dd[id(im)] = (surv, clusters)

        def explain_enrich(_key, im, p):
            surv, clusters = dd.get(id(im), (None, {}))
            if surv is not None and id(p) not in surv:
                return explain_dedup(p, surv, clusters.get(id(p)), thr)
            if (p.get("damage_type") or "").strip().lower() == "rust":
                return "rust", "rust is never scored", "Rust detections are dropped during enrichment."
            return "enrich_unclassified", "dropped at enrich (unclassified)", ""

        enriched = enrich.enrich_assessment(raw)
        t.step("enrich", "enrich", raw, enriched, explain_enrich)
        t.fields(enriched)
        for key, _im, p in keyed(enriched):
            if not p.get("part") and not p.get("sub_part"):
                rec = t.records.get(key)
                if rec:
                    rec["note"] = "enrich could not place it: no car-part polygon under the damage"

        # 2) severities (in memory)
        before = {"images": [{**im, "damage_predictions": list(im.get("damage_predictions") or [])}
                             for im in enriched.get("images", [])]}
        sev = pl.compute_severities(enriched, uuid, use_disk=False)
        t.step("severity", "severities", before, sev, lambda *_: ("step_unclassified", "severities (unclassified)", ""))
        t.fields(sev)

        # 3) visible parts + 4) filter_labeled_to_visible (factory caps, rust, sheet, area, angle, best view)
        vis = pl._visible.compute_visible_parts(sev)
        explain_vis = self._visibility_explainer(sev, vis, labels)
        filtered = pl.filter_labeled_to_visible(sev, vis, labels)
        t.step("visibility", "visibility filter", sev, filtered, explain_vis)

        # 5) Broken false-positive model
        fp = bfp.apply(uuid, filtered, raw, labels)
        report = fp.get(getattr(bfp, "REPORT_KEY", "broken_fp")) or {}
        marks = {(m_.get("image_name"), str(m_.get("prediction_id"))): m_ for m_ in report.get("marks") or []}

        def explain_fp(_key, im, p):
            mk = marks.get((im.get("image_name"), str(p.get("prediction_id"))))
            if mk:
                return ("broken_fp",
                        f"Broken false-positive model: p={_fmt(mk.get('p'), 3)} < cut {_fmt(report.get('cut'), 3)} "
                        f"({report.get('keep')})",
                        f"Model v1.4 probability that this Broken mark is real; marks below the cut are removed "
                        f"(part {mk.get('part_name')}).")
            return "broken_fp", "Broken false-positive model (mark not in its report)", f"status {report.get('status')}"
        t.step("broken_fp", "Broken-FP model", filtered, fp, explain_fp)
        for key, im, p in keyed(fp):
            mk = marks.get((im.get("image_name"), str(p.get("prediction_id"))))
            if mk and key in t.records:
                t.records[key]["broken_fp_p"] = _num(mk.get("p"), 4)
        for key, rec in t.records.items():
            if rec["step"] == "broken_fp":
                mk = marks.get((rec["image_name"], str(rec["prediction_id"])))
                if mk:
                    rec["broken_fp_p"] = _num(mk.get("p"), 4)

        # 6) Broken on the roof
        final = pl.drop_roof_broken(fp)
        t.step("roof", "roof rule", fp, final,
               lambda *_: ("roof_broken", "Broken on the roof is never scored",
                           "Every Broken damage whose final part is the roof (TOP|ROOF) is discarded."))

        # guard: the instrumented steps must give exactly what the platform function gives
        # (on the UNTAGGED raw: the platform sees exactly what the endpoint would see)
        ref = pl.resolve_ai_model_damages(uuid, raw0, angle_labels=labels, in_memory=True)
        mine, theirs = signatures(final), signatures(ref)
        mismatch = mine != theirs
        mismatch_detail = None
        if mismatch:
            mismatch_detail = {"only_explainer": sorted((mine - theirs).elements())[:50],
                               "only_platform": sorted((theirs - mine).elements())[:50]}
            notes.append("attribution_mismatch: the step-by-step run and pipeline.resolve_ai_model_damages disagree "
                         "on the kept damages — the platform code changed; the explanation may be stale")

        # score (as _score_exterior_scope) + breakdown (as _scope_breakdown)
        scored = pl.score_labeled(final)
        score = round(float(scored.get("final_score", 100.0)), 1)
        details = [{"image_id": im.get("image_id"), **d}
                   for im in scored.get("images", []) or [] for d in im.get("details", []) or []]
        breakdown = export.build_breakdown(final, score, round(float(scored.get("total_deduction", 0.0)), 1), details)
        breakdown["broken_fp"] = final.get("broken_fp")

        def no_rule(_p, d):
            return (f"no scoring-sheet row for {d.get('damage_type_sheet') or d.get('damage_type')}"
                    f"/{d.get('severity') or '-'} on {d.get('area')}|{d.get('sub_area')}")
        t.apply_scores(final, details, no_rule)
        self._in_document(t, final, labels, None)
        t.funnel.append({"step": "scored", "label": "deducting", "count": t.summary()["deducting"]})
        return {"scope_result": {"filtered": final, "score": score, "condition": self.get_condition(score),
                                 "breakdown": breakdown, "broken_fp": final.get("broken_fp")},
                "tracker": t, "mismatch": mismatch, "mismatch_detail": mismatch_detail, "notes": notes,
                "broken_fp": {k: report.get(k) for k in ("status", "keep", "cut", "removed", "checked", "error")
                              if k in report},
                "breakdown": breakdown, "total_deduction": _num(scored.get("total_deduction"), 2), "raw": raw0}

    def _visibility_explainer(self, sev: dict, vis: dict, labels: dict):
        pl = self.pl
        g = lambda name: getattr(pl, name, None)  # noqa: E731 - a renamed helper degrades, never crashes
        caps = g("drop_factory_wheel_caps")
        try:
            cap_keys = {k for k, _i, _p in keyed(caps(sev))} if caps else None
        except Exception:  # noqa: BLE001
            cap_keys = None
        try:
            allowed, tracked = g("_visible_allowed")(vis)
        except Exception:  # noqa: BLE001
            allowed, tracked = None, None
        try:
            sheet_types = g("_sheet_damage_types")()
        except Exception:  # noqa: BLE001
            sheet_types = None
        sheet_ok, area_of = g("_sheet_allows_damage"), g("_damage_area_subarea")
        governed, required = g("_is_angle_governed_part"), g("_required_angles")
        names = {im.get("image_id"): im.get("image_name") for im in sev.get("images", []) or []}
        resolve = getattr(getattr(pl, "scoring", None), "resolve_area_subarea", None)
        unc = ("visibility_unclassified", "visibility filter (unclassified)", "")

        def explain(key, im, p):
            dtype = (p.get("damage_type") or "").strip().lower()
            if cap_keys is not None and key not in cap_keys:
                return ("factory_caps", "factory wheel caps: all four wheel caps reported missing",
                        "A car with no wheel cap on any corner ships without caps — not damage, so all four go.")
            if dtype == "rust":
                return "rust", "rust is never scored", ""
            if sheet_ok and sheet_types is not None and not sheet_ok(p, sheet_types):
                cands = []
                if resolve:
                    ra, rsa = resolve(p.get("car_part"), p.get("sub_part"))
                    if ra and rsa:
                        cands.append((ra, rsa))
                if p.get("area") and p.get("sub_area"):
                    cands.append((str(p["area"]), str(p["sub_area"])))
                known = [c for c in dict.fromkeys(cands) if c in sheet_types]
                where = " / ".join(f"{a}|{s}" for a, s in known) or "this part"
                allowed_types = sorted({t for c in known for t in sheet_types[c]})
                return ("sheet", f"scoring sheet does not allow {p.get('damage_type')} on {where}",
                        f"The sheet only scores {', '.join(allowed_types) or 'nothing'} there.")
            if area_of is None:
                return unc
            a, sa = area_of(p)
            if not a or not sa:
                return ("no_area", "no area / sub_area resolved",
                        "The damage could not be mapped to a scoring-sheet part (no car part under it, or an "
                        "unknown part name).")
            label = (labels.get(im.get("image_name")) or "").strip()
            is_gov = bool(governed and governed(p))
            if is_gov and label and required:
                req = required(p)
                if label.lower() not in req:
                    return ("angle", f"angle-governed part: image angle label '{label}' not in required "
                                     f"{sorted(req)}",
                            f"{a}|{sa} is only judged from a straight-on view (car-angle label is the source of truth).")
            if allowed is not None:
                k = (a, sa)
                if k in tracked and k not in allowed.get(im.get("image_id"), set()):
                    views = [names.get(i, i) for i, ks in allowed.items() if k in ks]
                    extra = (" This part is angle-governed, but the image has no car-angle label, so the polygon "
                             "rule applied." if is_gov and not label else "")
                    return ("not_best_view",
                            f"not the most-visible view of {a}|{sa} (kept on image {', '.join(map(str, views))})",
                            "Each part is scored only on its designated view — the image where that part's polygon "
                            "is largest (visible-parts list)." + extra)
            return unc
        return explain

    def _in_document(self, t: Tracker, final: dict, labels: dict, resolver) -> None:
        sheet_damage = getattr(self.m["export"], "sheet_damage", None)
        if not sheet_damage:
            return
        for key, im, p in keyed(final):
            rec = t.records.get(key)
            if rec is None:
                continue
            try:
                car_angle = (labels.get(im.get("image_name")) or "").strip() or None
                rec["in_document"] = bool(sheet_damage(p, car_angle, resolver) if resolver else sheet_damage(p, car_angle))
            except Exception:  # noqa: BLE001
                rec["in_document"] = None

    # ---- interior ----------------------------------------------------------------------------------------------
    def interior(self, uuid: str, by_tag: dict, labels: dict, required: bool) -> dict | None:
        src, it, export = self.m["aicdb_source"], self.m["interior"], self.m["export"]
        raw0 = src.assessment_for(by_tag, ["interior"])
        if not raw0.get("images"):
            if required:
                raise src.AICDBNoImagesError(f"No interior images returned from the AICDB tag-analysis API for {uuid}.")
            return None
        raw = tag_damages(raw0)
        t = Tracker("interior")
        t.start(raw)
        resolved = it.resolve_interior_damages(raw)
        retag_positional(raw, resolved)
        t.step("resolve", "part placement", raw, resolved,
               lambda *_: ("step_unclassified", "part placement (unclassified)", ""))
        t.fields(resolved)
        for key, _im, p in keyed(resolved):
            rec = t.records.get(key)
            if rec is None:
                continue
            src_ = p.get("car_part_source")
            if src_ is None:
                rec["note"] = "no interior part under the damage (unassigned) — listed, never deducted"
            elif src_ == "exterior_part":
                rec["note"] = f"lies on an exterior part ({p.get('car_part')}) — not an interior damage, never deducted"

        views = it.best_interior_views(raw, labels)
        names = {im.get("image_id"): im.get("image_name") for im in raw.get("images", []) or []}
        part_from = getattr(it, "part_from_car_angle", None)
        res_int = getattr(it, "resolve_area_subarea", None)

        def explain_view(_key, im, p):
            k = (p.get("area"), p.get("sub_area"))
            best = views.get(k)
            if best is None:
                return "step_unclassified", "best-view filter (unclassified)", ""
            label = (labels.get(names.get(best)) or "").strip()
            how = "largest part polygon"
            if label and part_from and res_int and res_int(part_from(label)) == k:
                how = f"car-angle label '{label}'"
            return ("interior_not_best_view",
                    f"not on the part's best interior view of {k[0]}|{k[1]} (kept on image {names.get(best, best)})",
                    f"The part's view was chosen by {how}; its damages are scored only there.")
        fv = it.filter_interior_visible(resolved, views)
        t.step("best_view", "best-view filter", resolved, fv, explain_view)

        def explain_nested(_key, im, p):
            k = (p.get("area"), p.get("sub_area"), (p.get("damage_type") or "").strip().lower())
            ratio = getattr(it, "NESTED_CONTAINMENT", 0.9)
            contained = getattr(it, "_contained_ratio", None)
            for q in im.get("damage_predictions", []) or []:
                if q is p:
                    continue
                kq = (q.get("area"), q.get("sub_area"), (q.get("damage_type") or "").strip().lower())
                if kq == k and contained and contained(p.get("bounding_box"), q.get("bounding_box")) >= ratio:
                    return ("interior_nested",
                            f"nested inside a larger {p.get('damage_type')} on {k[0]}|{k[1]} "
                            f"(prediction {q.get('prediction_id')}) — only the outer one is scored",
                            f"≥ {ratio:.0%} of its box lies inside the larger damage of the same type and part.")
            return "interior_nested", "nested inside a larger identical damage", ""
        sel = it.select_interior_damages(fv) if hasattr(it, "select_interior_damages") else fv
        t.step("nested", "nested-damage rule", fv, sel, explain_nested)

        scored = it.score_interior(sel)
        score = round(float(scored["final_score"]), 1)
        breakdown = export.build_breakdown(sel, score, round(float(scored.get("total_deduction", 0.0)), 1),
                                           scored["details"])

        def no_rule(p, d):
            if p.get("car_part_source") is None:
                return "no interior part under the damage (unassigned)"
            if p.get("car_part_source") == "exterior_part":
                return f"lies on an exterior part ({p.get('car_part')})"
            if not p.get("damage_type_sheet"):
                return f"no interior sheet type for '{p.get('damage_type')}'"
            return (f"no scoring-sheet row for {p.get('damage_type_sheet')}/{d.get('severity') or '-'} on "
                    f"{d.get('area')}|{d.get('sub_area')}")
        t.apply_scores(sel, scored["details"], no_rule)
        self._in_document(t, sel, labels, lambda pred: (pred.get("area"), pred.get("sub_area")))
        t.funnel.append({"step": "scored", "label": "deducting", "count": t.summary()["deducting"]})
        return {"scope_result": {"filtered": sel, "score": score, "condition": self.get_condition(score),
                                 "breakdown": breakdown},
                "tracker": t, "mismatch": False, "mismatch_detail": None, "notes": [], "broken_fp": None,
                "breakdown": breakdown, "total_deduction": _num(scored.get("total_deduction"), 2), "raw": raw0}

    # ---- what the endpoint would answer (nothing persisted) ----------------------------------------------------
    def endpoint_answer(self, uuid: str, scopes: tuple, ext: dict | None, intr: dict | None, labels: dict) -> dict:
        export = self.m["export"]
        explicit = len(scopes) == 1
        doc = export.build_document(uuid, exterior=ext["scope_result"] if ext else None,
                                    interior=intr["scope_result"] if intr else None,
                                    angle_labels=labels, requested=scopes if not explicit else ())
        outcomes = export.scope_outcomes(doc)
        stored = export.stored_document(doc, outcomes)
        summary = export.outcome_summary(outcomes)
        reason_map = getattr(export, "_OUTCOME_REASON", {})
        codes = list(dict.fromkeys(reason_map.get(o["outcome"], o["outcome"])
                                   for o in outcomes.values() if o["outcome"] != "eligible"))
        eligible = [s for s, o in outcomes.items() if o["outcome"] == "eligible"]
        all_ok = bool(outcomes) and all(o["outcome"] == "eligible" for o in outcomes.values())
        would: list[str] = []
        if len(scopes) != len(SCOPES):
            action, reason = "skipped", "single_scope_run"
            would.append("single-scope run: the endpoint would only preview — nothing stored")
        elif summary.get("above_threshold") == "none":
            action, reason = "skipped", "below_min_score"
            would += ["would NOT store to ai_model_scores (no scope at / above min_score)",
                      "would remove an earlier stored document, if any",
                      f"would log to ai_model_score_exceptions (reason codes: {', '.join(codes) or '-'})"]
        else:
            would.append("would store to ai_model_scores — images of: "
                          + (", ".join(eligible) if eligible else "none (images = null)"))
            if all_ok:
                action, reason = "scored", "persisted"
                would.append("would clear any ai_model_score_exceptions entry")
            else:
                action, reason = "scored", "partially_eligible" if eligible else "incomplete_damages"
                would.append(f"would log to ai_model_score_exceptions (reason codes: {', '.join(codes)})")
        return {
            "exterior_model_score": doc.get("exterior_model_score"),
            "interior_model_score": doc.get("interior_model_score"),
            "exterior_condition": doc.get("exterior_condition"),
            "interior_condition": doc.get("interior_condition"),
            "complete": export.is_complete(doc),
            "labeler_override_enabled": stored.get("labeler_override_enabled"),
            "additional_comments": stored.get("additional_comments"),
            "min_score": export.min_score(),
            "outcomes": {s: o["outcome"] for s, o in outcomes.items()},
            "summary": summary,
            "action": action, "reason": reason, "would": would,
            "exterior_images": doc.get("exterior_images"), "interior_images": doc.get("interior_images"),
        }

    # ---- one assessment ----------------------------------------------------------------------------------------
    def run_one(self, uuid: str) -> dict:
        scopes = tuple(self.opts["scopes"])
        explicit = len(scopes) == 1
        base = {"uuid": uuid, "status": "ok", "error": None, "attribution_mismatch": False,
                "drift": self.drift, "notes": []}
        src = self.m["aicdb_source"]
        try:
            by_tag = src.fetch_images_by_tag(uuid, self.token, tags=list(scopes))
        except Exception as e:  # noqa: BLE001
            return {**base, "status": "error", "error": self.classify(e, uuid), "stage": "fetch"}
        keymap: dict = {}
        if self.on_fetched is not None:
            try:
                keymap = dict(self.on_fetched(uuid, by_tag) or {})
            except Exception:  # noqa: BLE001 - images never break the scoring (they are queued again at attach)
                keymap = {}
        stage = "angle"
        try:
            angle = self.angle_info(uuid)
            labels = angle["labels"]
            if angle["note"]:
                base["notes"].append(angle["note"])
            stage = "exterior"
            ext = self.exterior(uuid, by_tag, labels, explicit) if "exterior" in scopes else None
            stage = "interior"
            intr = self.interior(uuid, by_tag, labels, explicit) if "interior" in scopes else None
            if ext is None and intr is None:
                raise src.AICDBNoImagesError(
                    f"No exterior or interior images returned from the AICDB tag-analysis API for {uuid}.")
            stage = "endpoint"
            answer = self.endpoint_answer(uuid, scopes, ext, intr, labels)
        except Exception as e:  # noqa: BLE001
            tb = redact(traceback.format_exc(limit=6))
            return {**base, "status": "error", "error": self.classify(e, uuid), "stage": stage, "traceback": tb}

        out = {**base, "angle_labels": {"mode": self.opts.get("angle_labels_mode"), "count": len(labels),
                                        "source": angle["source"]},
               "endpoint": answer, "scopes": {}}
        for scope, res in (("exterior", ext), ("interior", intr)):
            if scope not in scopes:
                continue
            if res is None:
                out["scopes"][scope] = {"scope": scope, "missing_images": True, "score": None, "condition": None}
                out["notes"].append(f"{scope}: no images" + (" → scored -1 / NA (missing_images)"
                                                              if not explicit else ""))
                continue
            t: Tracker = res["tracker"]
            out["attribution_mismatch"] = out["attribution_mismatch"] or res["mismatch"]
            out["notes"] += res["notes"]
            out["scopes"][scope] = {
                "scope": scope, "missing_images": False,
                "score": res["scope_result"]["score"], "condition": res["scope_result"]["condition"],
                "total_deduction": res["total_deduction"], "counts": t.summary(), "funnel": t.funnel,
                "rules": t.rule_counts(), "upstream_rules": t.upstream_counts(), "attribution_mismatch": res["mismatch"],
                "mismatch_detail": res["mismatch_detail"], "broken_fp": res["broken_fp"],
                "damages": list(t.records.values()), "breakdown": res["breakdown"],
                "images": build_images(res["raw"], t, angle, load=bool(self.opts.get("load_images", True)),
                                       scope=scope, keymap=keymap),
            }
        return out


_UNRESOLVED = "not resolved (removed before severity)"


def build_images(raw: dict, t: Tracker, angle: dict, *, load: bool, scope: str,
                 keymap: dict | None = None) -> list[dict]:
    """The scope's images for the viewer: angle, car parts and EVERY detection on the image (kept, removed at any
    step, suppressed, upstream-rejected) with its explanation + pixel geometry. Files are filled in later."""
    by_image: dict = {}
    for key, rec in t.records.items():
        by_image.setdefault(rec.get("image_id"), []).append((key, rec))
    labels, rows = angle.get("labels") or {}, angle.get("rows") or {}
    out = []
    keymap = {} if keymap is None else keymap     # str(image_id) -> file key, shared by the assessment's scopes
    used = set(keymap.values())
    for im in raw.get("images", []) or []:
        iid, name = im.get("image_id"), im.get("image_name")
        w, h = im.get("width"), im.get("height")
        label = (labels.get(name) or "").strip() or None
        parts = []
        for cp in (im.get("car_parts_predictions") or []) + (im.get("interior_parts_predictions") or []):
            if not isinstance(cp, dict):
                continue
            parts.append({"prediction_id": cp.get("prediction_id"),
                          "car_part": cp.get("car_part") or cp.get("interior_part"), "sub_part": cp.get("sub_part"),
                          "score": _num(cp.get("score"), 3), **geometry(cp, w, h)})
        damages = []
        for key, rec in by_image.get(iid, []):
            p = t.raw_preds.get(key) or {}
            sev_resolved = rec.get("severity") is not None or rec.get("area") is not None
            damages.append({
                "key": key, "prediction_id": rec.get("prediction_id"), "damage_type": rec.get("damage_type"),
                "damage_subtype": rec.get("damage_subtype"), "score": rec.get("score"),
                "nested_subpart": rec.get("nested_subpart"), **geometry(p, w, h),
                "part": rec.get("part"), "car_part": rec.get("car_part"), "sub_part": rec.get("sub_part"),
                "area": rec.get("area"), "sub_area": rec.get("sub_area"), "severity": rec.get("severity"),
                "severity_note": None if rec.get("severity") is not None else
                (_UNRESOLVED if rec["status"] in ("removed", "upstream") and not sev_resolved else "no severity"),
                "status": rec["status"], "removed_by": rec.get("step_label"), "step": rec.get("step"),
                "rule_id": rec.get("rule_id"), "rule": rec.get("rule"), "detail": rec.get("detail"),
                "note": rec.get("note"), "deduction": rec.get("deduction"), "broken_fp_p": rec.get("broken_fp_p"),
            })
        ident = str(iid if iid is not None else name)
        fkey = keymap.get(ident) or safe_image_key(ident, used)
        keymap[ident] = fkey
        out.append({
            "image_id": iid, "image_name": name, "width": w, "height": h, "scope": scope, "file_key": fkey,
            "file": None, "thumb": None, "download": "pending" if load else "disabled",
            "download_error": None if load else "image download disabled",
            "angle_label": label,
            "angle_source": angle.get("source") if label else "none — polygon visibility fallback",
            "angle_row": rows.get(name) if label else None,
            "car_parts": parts, "damages": damages,
            "counts": {s: sum(1 for d in damages if d["status"] == s)
                       for s in ("kept", "removed", "suppressed", "upstream")},
        })
    return out


_KEY_BAD = re.compile(r"[^A-Za-z0-9_-]")


def safe_image_key(image_id, used: set | None = None) -> str:
    """image_id -> a file-name-safe key: [A-Za-z0-9_-] only, at most 80 chars, unique within `used`."""
    k = _KEY_BAD.sub("_", str(image_id if image_id is not None else ""))[:80].strip("_") or "image"
    if used is not None:
        base, n = k, 1
        while k in used:
            n += 1
            k = f"{base[:74]}_{n}"
        used.add(k)
    return k


def _fmt(v, nd):
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


# ---------------------------------------------------------------------------------------------------------------
# images: presign (platform downloader, user token) -> bounded stream download -> <out>/images/<uuid>/<key>.<ext>
# ---------------------------------------------------------------------------------------------------------------
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
THUMB_PX = 360
IMAGE_EXTS = ("jpg", "png", "webp")
_OK_CTYPES = ("application/octet-stream", "binary/octet-stream", "png", "jpg", "jpeg", "webp", "")


def sniff_image(head: bytes) -> str | None:
    """jpg / png / webp from the magic bytes (never from a name or a header), else None."""
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def _header(resp, name: str) -> str:
    hdrs = getattr(resp, "headers", None) or {}
    try:
        v = hdrs.get(name)
        if v is None:
            v = hdrs.get(name.lower())
    except Exception:  # noqa: BLE001
        v = None
    return str(v or "")


class _StatusRecorder:
    """Wraps the requests session handed to downloader._presign_url: remembers the last HTTP status (a presign
    404 is then reported as such) — the URL and the answer body are never kept."""

    def __init__(self, session):
        self._s = session
        self.last_status = None
        self.last_error = None

    def get(self, *a, **k):
        try:
            r = self._s.get(*a, **k)
        except Exception as e:  # noqa: BLE001
            self.last_error = type(e).__name__
            raise
        self.last_status = getattr(r, "status_code", None)
        return r

    def __getattr__(self, name):
        return getattr(self._s, name)


_PIL = None


def _pil():
    """Pillow from the PLATFORM venv, or False (no thumbnails; the app server makes them lazily)."""
    global _PIL
    if _PIL is None:
        try:
            from PIL import Image  # type: ignore
            _PIL = Image
        except Exception:  # noqa: BLE001
            _PIL = False
    return _PIL


def make_thumb(src: Path, dest: Path, px: int = THUMB_PX) -> tuple[bool, tuple | None]:
    """-> (thumb written, (width, height) of the source) — never raises."""
    Image = _pil()
    if not Image:
        return False, None
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        with Image.open(src) as im:
            size = im.size
            if size[0] * size[1] > 120_000_000:       # decompression-bomb guard
                return False, size
            im.draft("RGB", (px, px))
            im.thumbnail((px, px))
            im.convert("RGB").save(tmp, "JPEG", quality=82)
        os.replace(tmp, dest)
        return True, size
    except Exception:  # noqa: BLE001
        try:
            tmp.unlink()
        except OSError:
            pass
        return False, None


def _norm_image_base(url: str | None) -> str:
    base = str(url or "").strip().rstrip("/")
    if base.endswith("/imagesdata"):
        base = base[:-len("/imagesdata")].rstrip("/")
    return base


def _clamp(v, lo: int, hi: int, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(n, hi))


_CONTENT_RANGE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+)\s*$", re.I)


def _content_range(value: str) -> tuple[int, int, int] | None:
    """'bytes 0-524287/1384502' -> (0, 524287, 1384502); None when absent / unknown total ('*')."""
    mt = _CONTENT_RANGE.match(value or "")
    return (int(mt.group(1)), int(mt.group(2)), int(mt.group(3))) if mt else None


def _bare_requests_stream(dl) -> bool:
    """True when the platform's open_image_stream is a plain requests.get (no session, no Range): the runner then
    uses its own equivalent with a pooled per-thread session + ranged parts. A replaced / test opener is kept."""
    fn = getattr(dl, "open_image_stream", None)
    if fn is None:
        return True
    if getattr(fn, "__module__", None) != getattr(dl, "__name__", object()):
        return False
    try:
        return "requests.get(" in inspect.getsource(fn)
    except (OSError, TypeError):
        return False


class _TooLarge(Exception):
    pass


class _Deadline(Exception):
    """The per-image time cap (image_timeout_s) passed while data was still moving: not retried."""


class _Cancelled(Exception):
    pass


class _Incomplete(Exception):
    """The server closed a body before the requested bytes arrived: retried (resumed where it stopped)."""


class _BadRange(Exception):
    """The server answered a Range request with something else than the requested bytes: not retried."""


class _HTTPStatus(Exception):
    def __init__(self, code: int):
        super().__init__(f"HTTP {code}")
        self.code = code


def _classify(e: BaseException) -> tuple[str, bool]:
    """-> (short per-image reason, worth retrying). Messages of library exceptions carry the URL: never used."""
    if isinstance(e, _Deadline):
        return "download timeout", False
    if isinstance(e, _Cancelled):
        return "cancelled", False
    if isinstance(e, _BadRange):
        return "download failed (bad range answer)", False
    if isinstance(e, _Incomplete):
        return "download failed (incomplete)", True
    name = type(e).__name__
    code = e.code if isinstance(e, _HTTPStatus) else getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(e, TimeoutError) or "timeout" in name.lower():
        return "download timeout", True                       # read stall (30 s without a byte) / connect timeout
    if code:
        return f"download HTTP {code}", int(code) >= 500 or int(code) in (408, 429)
    low = name.lower()
    if isinstance(e, (ConnectionError, OSError)) or any(w in low for w in ("connection", "chunked", "protocol",
                                                                           "incompleteread", "reset")):
        return f"download failed ({name})", True
    return f"download failed ({name})", False


class _FairPool:
    """A bounded thread pool fed round-robin by group (one group = one assessment): every assessment gets its first
    images early and a big one cannot starve the others. FIFO inside a group. Threads start on demand."""

    def __init__(self, workers: int, prefix: str):
        self.max = max(1, workers)
        self.prefix = prefix
        self._cv = threading.Condition()
        self._queues: dict[str, list] = {}
        self._order: list[str] = []        # groups with queued work, in turn order
        self._threads: list[threading.Thread] = []
        self._idle = 0
        self._stop = False

    def submit(self, group: str, fn):
        from concurrent.futures import Future
        f: Future = Future()
        with self._cv:
            if self._stop:
                f.cancel()
                return f
            q = self._queues.get(group)
            if q is None:
                q = self._queues[group] = []
                self._order.append(group)
            q.append((f, fn))
            if self._idle == 0 and len(self._threads) < self.max:
                th = threading.Thread(target=self._worker, name=f"{self.prefix}-{len(self._threads)}", daemon=True)
                self._threads.append(th)
                th.start()
            self._cv.notify()
        return f

    def _take(self):
        while not self._stop:
            if self._order:
                g = self._order.pop(0)
                q = self._queues.get(g)
                if not q:
                    self._queues.pop(g, None)
                    continue
                item = q.pop(0)
                if q:
                    self._order.append(g)
                else:
                    del self._queues[g]
                return item
            self._idle += 1
            self._cv.wait()
            self._idle -= 1
        return None

    def _worker(self) -> None:
        while True:
            with self._cv:
                item = self._take()
            if item is None:
                return
            f, fn = item
            if not f.set_running_or_notify_cancel():
                continue
            try:
                f.set_result(fn())
            except BaseException as e:  # noqa: BLE001 - delivered to the future
                f.set_exception(e)

    def cancel_group(self, group: str) -> int:
        with self._cv:
            q = self._queues.pop(group, None) or []
            if group in self._order:
                self._order.remove(group)
        for f, _fn in q:
            f.cancel()
        return len(q)

    def shutdown(self) -> None:
        with self._cv:
            self._stop = True
            items = [it for q in self._queues.values() for it in q]
            self._queues.clear()
            self._order.clear()
            self._cv.notify_all()
        for f, _fn in items:
            f.cancel()


class _PartWriter:
    """Writes byte ranges into their offsets of one preallocated temp file from several threads. Writes and close
    share one lock: a straggling part can never write into a closed (possibly reused) descriptor."""

    def __init__(self, fd: int):
        self.fd = fd
        self.total = 0
        self.closed = False
        self._lock = threading.Lock()

    def write(self, offset: int, data: bytes) -> None:
        view = memoryview(data)
        with self._lock:
            if self.closed:
                raise _Cancelled()
            if hasattr(os, "pwrite"):                      # POSIX
                pos = offset
                while view:
                    n = os.pwrite(self.fd, view, pos)
                    view, pos = view[n:], pos + n
            else:                                          # Windows: seek + write under the lock
                os.lseek(self.fd, offset, os.SEEK_SET)
                while view:
                    view = view[os.write(self.fd, view):]
            self.total += len(data)

    def head(self, n: int = 16) -> bytes:
        with self._lock:
            if hasattr(os, "pread"):
                return os.pread(self.fd, n, 0)
            os.lseek(self.fd, 0, os.SEEK_SET)
            return os.read(self.fd, n)

    def close(self) -> None:
        with self._lock:
            if not self.closed:
                self.closed = True
                try:
                    os.close(self.fd)
                except OSError:
                    pass


class _UrlRef:
    """The presigned URL of one image, shared by its parts. A 403 (the URL expired) re-presigns ONCE per image; the
    other parts that saw the old URL just pick up the new one."""

    def __init__(self, loader: "ImageLoader", image_id):
        self.loader, self.image_id = loader, image_id
        self.url: str | None = None
        self.gen = 0
        self.presign_s = 0.0
        self.represigned = False
        self._lock = threading.Lock()

    def presign(self) -> str | None:
        t = time.monotonic()
        url, err = self.loader.presign(self.image_id)
        with self._lock:
            self.presign_s += time.monotonic() - t
            if url:
                self.url, self.gen = url, self.gen + 1
        return err

    def refresh(self, seen_gen: int) -> str | None:
        with self._lock:
            if self.gen != seen_gen:
                return self.url                   # another part already re-presigned
            if self.represigned:
                return None
            self.represigned = True
            t = time.monotonic()
            url, _err = self.loader.presign(self.image_id)
            self.presign_s += time.monotonic() - t
            if not url:
                return None
            self.url, self.gen = url, self.gen + 1
            return url


class _Batch:
    """One assessment's downloads: started as soon as its image list is known (before the scoring), merged into the
    detail JSON's image entries once they exist (attach) and on every later completion."""

    def __init__(self, uuid: str):
        self.uuid = uuid
        self.jobs: dict[str, object] = {}        # file key -> image id (or name), in submission order
        self.futures: dict[str, object] = {}
        self.results: dict[str, dict] = {}
        self.entries: list | None = None
        self.on_image = None
        self.on_final = None
        self.merge_lock = threading.Lock()
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.finalized = False
        self.t0 = time.monotonic()
        self.t_end: float | None = None
        self.keymap: dict[str, str] = {}
        self.used: set[str] = set()

    def summary(self) -> dict:
        ok = sum(1 for r in self.results.values() if r.get("file"))
        return {"uuid": self.uuid, "total": len(self.results), "ok": ok, "failed": len(self.results) - ok}


def _mb(n) -> str:
    return f"{(n or 0) / 1048576:.1f} MB"


def _rate(nbytes, secs) -> str:
    return f"{(nbytes or 0) / 1024 / max(secs, 1e-3):.0f} KB/s"


class ImageLoader:
    """One bounded pool per run (image_workers threads, fed round-robin per assessment) + one pool for the ranged
    parts of the images (workers x chunks, at most 128). Every thread has its own pooled requests.Session (TLS
    connections reused for presign and download). Failures are per image (short reason); presigned URLs are
    masked like the token."""

    def __init__(self, m: dict, token: str, out_dir: Path, opts: dict, *, session_factory=None):
        from concurrent.futures import ThreadPoolExecutor
        self.dl = m.get("downloader")
        self.token = token
        self.out_dir = out_dir
        self.presign_base_url = _norm_image_base(opts.get("image_aicdb_base_url") or opts.get("aicdb_base_url"))
        if self.dl is not None and hasattr(self.dl, "_presign_base") and self.presign_base_url:
            # Keep AICDB_BASE_URL in os.environ for aicdb_source (tag-analysis), while directing presign_url
            # to the configured image presign AICDB base URL (e.g. https://aicdb.example.com/aicdb).
            self.dl._presign_base = lambda base=self.presign_base_url: f"{base}/imagesdata"
        self.workers = _clamp(opts.get("image_workers") or 16, 1, 64, 16)
        self.parts = _clamp(opts.get("image_chunks") or 4, 1, 16, 4)
        self.first_chunk = _clamp(opts.get("image_first_chunk_kb") or 512, 1, 65536, 512) * 1024
        self.min_part = _clamp(opts.get("image_min_part_kb") or 256, 1, 65536, 256) * 1024
        self.retries = _clamp(opts.get("image_retries", 2), 0, 5, 2)
        self.backoff_s = max(0.0, float(opts.get("image_backoff_s", 0.5) or 0))
        self.max_bytes = max(1, min(int(opts.get("max_image_mb") or 25), 200)) * 1024 * 1024
        # absolute cap per image; a STALLED download is already cut by the read timeout (30 s without a byte), so
        # this only bounds a transfer that keeps trickling
        self.deadline_s = max(30, min(int(opts.get("image_timeout_s") or 900), 7200))
        self.timeout = (10, 30)                 # connect, read (stall)
        self.session_factory = session_factory
        self.native = self.dl is not None and _bare_requests_stream(self.dl)
        self.pool = _FairPool(self.workers, "eu-img")
        self.chunk_pool = ThreadPoolExecutor(max_workers=min(128, self.workers * self.parts),
                                             thread_name_prefix="eu-img-part")
        self.auth_failed = threading.Event()
        self._tls = threading.local()
        self.totals = {"ok": 0, "failed": 0}
        self.stats = {"bytes": 0, "files": 0, "presign_s": 0.0, "presigns": 0, "jobs": 0, "done": 0,
                      "t_first": None, "t_last": None}
        self._lock = threading.Lock()
        self._last_progress = 0.0
        self.batches: dict[str, _Batch] = {}
        self._cancelled: set[str] = set()
        self._closed = False

    # ---- sessions ----------------------------------------------------------------------------------------------
    def _session(self):
        s = getattr(self._tls, "session", None)
        if s is None:
            if self.session_factory is not None:
                s = self.session_factory()
            else:
                import requests  # type: ignore  # the platform venv has it (the downloader uses it)
                from requests.adapters import HTTPAdapter  # type: ignore
                s = requests.Session()
                s.headers.update({"User-Agent": "AssessmentUtility/1.0"})
                adapter = HTTPAdapter(pool_connections=4, pool_maxsize=self.workers, max_retries=0)
                s.mount("https://", adapter)
                s.mount("http://", adapter)
            self._tls.session = s
        return s

    # ---- presign -----------------------------------------------------------------------------------------------
    def presign(self, image_id) -> tuple[str | None, str | None]:
        dl = self.dl
        if dl is None:
            return None, "platform downloader not importable"
        if self.auth_failed.is_set():
            return None, "presign 401 (token rejected)"
        err_cls = getattr(dl, "DownloadError", ())
        fn, auth_fn = getattr(dl, "_presign_url", None), getattr(dl, "_auth_header", None)
        rec = None
        try:
            if fn is not None and auth_fn is not None:
                rec = _StatusRecorder(self._session())
                url = fn(rec, image_id, auth_fn(self.token), token_source=self.token)
            else:
                url = dl.presign_for(image_id, self.token)
        except Exception as e:  # noqa: BLE001
            if err_cls and isinstance(e, err_cls) and "401" in str(e):
                self.auth_failed.set()
                return None, "presign 401 (token rejected)"
            return None, f"presign failed ({type(e).__name__})"
        if not url:
            if rec is not None and rec.last_status not in (None, 200):
                return None, f"presign {rec.last_status}"
            if rec is not None and rec.last_error:
                return None, f"presign failed ({rec.last_error})"
            return None, "presign: no url"
        add_secret_url(str(url))
        return str(url), None

    # ---- HTTP --------------------------------------------------------------------------------------------------
    def _request(self, url: str, headers: dict | None):
        """GET as a stream. Native: the per-thread session (Range allowed). Otherwise the downloader's own
        open_image_stream (no Range: the answer is a whole 200 body)."""
        if self.native:
            r = self._session().get(url, headers=headers or {}, stream=True, timeout=self.timeout)
            code = int(getattr(r, "status_code", 200) or 200)
            if code >= 400:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass
                raise _HTTPStatus(code)
            return r
        return self.dl.open_image_stream(url)

    def _open(self, ref: _UrlRef, headers: dict | None):
        """A request whose 403 (presigned URL expired) re-presigns once and retries."""
        while True:
            gen, url = ref.gen, ref.url
            try:
                return self._request(url, headers)
            except Exception as e:  # noqa: BLE001
                code = e.code if isinstance(e, _HTTPStatus) else \
                    getattr(getattr(e, "response", None), "status_code", None)
                if code == 403 and ref.refresh(gen):
                    continue
                raise

    def _drain(self, r, writer, cur: list, end: int | None, t0: float, stop) -> None:
        """Body -> writer at cur[0] (advanced as bytes land, so a retry resumes there). end: last byte allowed."""
        for chunk in r.iter_content(chunk_size=65536):
            if not chunk:
                continue
            if stop():
                raise _Cancelled()
            if time.monotonic() - t0 > self.deadline_s:
                raise _Deadline()
            if end is not None and cur[0] + len(chunk) > end + 1:
                raise _BadRange()
            if cur[0] + len(chunk) > self.max_bytes:
                raise _TooLarge()
            writer.write(cur[0], chunk)
            cur[0] += len(chunk)

    def _fetch_range(self, ref: _UrlRef, writer: _PartWriter, start: int, end: int, t0: float, stop) -> int:
        """One part (bytes start..end) with its own retries: timeout / 5xx / connection reset -> resume after a short
        backoff; 403 -> one re-presign per image (shared with the other parts)."""
        cur = [start]
        attempt = 0
        while True:
            r = None
            try:
                r = self._open(ref, {"Range": f"bytes={cur[0]}-{end}"})
                if int(getattr(r, "status_code", 200) or 200) != 206:
                    raise _BadRange()
                cr = _content_range(_header(r, "Content-Range"))
                if cr is not None and cr[0] != cur[0]:
                    raise _BadRange()
                self._drain(r, writer, cur, end, t0, stop)
                if cur[0] != end + 1:
                    raise _Incomplete()
                return end + 1 - start
            except Exception as e:  # noqa: BLE001
                _msg, retry = _classify(e)
                if not retry or attempt >= self.retries or stop():
                    raise
                attempt += 1
                time.sleep(self.backoff_s * (2 ** (attempt - 1)))
            finally:
                if r is not None:
                    try:
                        r.close()
                    except Exception:  # noqa: BLE001
                        pass

    # ---- download ----------------------------------------------------------------------------------------------
    def download(self, url, dest_dir: Path, key: str, cancel: threading.Event | None = None
                 ) -> tuple[Path | None, str | None, dict]:
        """url: a presigned URL or a _UrlRef. Native + chunks > 1: first request Range 0..first_chunk-1; a 206 with a
        total size -> the rest in parallel ranged parts written at their offsets; a 200 -> streamed as is."""
        if isinstance(url, _UrlRef):
            ref = url
        else:
            ref = _UrlRef(self, None)
            ref.url, ref.represigned = url, True           # no image id: a 403 cannot re-presign
        info: dict = {"parts": 1}
        t0 = time.monotonic()
        abort = threading.Event()

        def stop() -> bool:
            return abort.is_set() or (cancel is not None and cancel.is_set()) or self._closed

        ranged = self.native and self.parts > 1
        try:
            r = self._open(ref, {"Range": f"bytes=0-{self.first_chunk - 1}"} if ranged else None)
        except Exception as e:  # noqa: BLE001 - only the class / status is reported: messages carry the URL
            info["error"], info["retry"] = _classify(e)
            return None, info["error"], info
        tmp = dest_dir / f".{key}.{os.getpid()}.{threading.get_ident()}.part"
        writer: _PartWriter | None = None
        futs: list = []
        try:
            ctype = _header(r, "Content-Type").split(";")[0].strip().lower()
            info["content_type"] = ctype or None
            if not (ctype.startswith("image/") or ctype in _OK_CTYPES):
                return None, f"not an image (content-type {ctype[:40]})", info
            status = int(getattr(r, "status_code", 200) or 200)
            cr = _content_range(_header(r, "Content-Range")) if status == 206 else None
            if status == 206 and (cr is None or cr[0] != 0):   # partial answer without a usable total: plain GET
                r.close()
                r = self._open(ref, None)
                status, cr = int(getattr(r, "status_code", 200) or 200), None
            total = cr[2] if cr else None
            if total is not None and total > self.max_bytes:
                return None, f"too large ({total / 1048576:.1f} MB > {self.max_bytes // 1048576} MB)", info
            if total is None:
                try:
                    clen = int(_header(r, "Content-Length") or -1)
                except ValueError:
                    clen = -1
                if clen > self.max_bytes:
                    return None, f"too large ({clen / 1048576:.1f} MB > {self.max_bytes // 1048576} MB)", info
            dest_dir.mkdir(parents=True, exist_ok=True)
            writer = _PartWriter(os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                                         0o600))
            if total is not None:
                os.ftruncate(writer.fd, total)
                first_end = min(cr[1], total - 1)
                part = max(self.min_part, -(-total // self.parts))
                ranges = [(s, min(s + part, total) - 1) for s in range(first_end + 1, total, part)]
                futs = [self.chunk_pool.submit(self._fetch_range, ref, writer, s, e, t0, stop) for s, e in ranges]
                cur = [0]
                self._drain(r, writer, cur, first_end, t0, stop)
                if cur[0] != first_end + 1:                # the first part came short: fetch its rest as a part
                    self._fetch_range(ref, writer, cur[0], first_end, t0, stop)
                for f in futs:
                    f.result()
                if writer.total != total:
                    raise _Incomplete()
                info["parts"] = 1 + len(ranges)
                size = total
            else:
                cur = [0]
                self._drain(r, writer, cur, None, t0, stop)
                size = cur[0]
            ext = sniff_image(writer.head(16))
            writer.close()
            if ext is None:
                return None, "not an image (unknown format)", info
            dest = dest_dir / f"{key}.{ext}"
            for other in IMAGE_EXTS:            # a re-run with another format must not leave two files
                if other != ext:
                    (dest_dir / f"{key}.{other}").unlink(missing_ok=True)
            os.replace(tmp, dest)
            info["bytes"] = size
            return dest, None, info
        except _TooLarge:
            return None, f"too large (> {self.max_bytes // 1048576} MB)", info
        except BaseException as e:  # noqa: BLE001
            info["error"], info["retry"] = _classify(e)
            return None, info["error"], info
        finally:
            abort.set()                              # the other parts of this image stop at their next chunk
            for f in futs:
                f.cancel()
            if futs:
                from concurrent.futures import wait
                wait(futs, timeout=2)                # a part stuck in a read gives up on its own (stall timeout)
            if writer is not None:
                writer.close()
            try:
                tmp.unlink()
            except OSError:
                pass
            try:
                r.close()
            except Exception:  # noqa: BLE001
                pass

    def one(self, uuid: str, key: str, image_id, cancel: threading.Event | None = None) -> dict:
        """Presign + download (whole-image retries on stall timeout / connection error / 5xx) + thumbnail."""
        dest_dir = self.out_dir / "images" / uuid
        res: dict = {"file": None, "thumb": None, "download_error": None}
        t0 = time.monotonic()
        with self._lock:
            if self.stats["t_first"] is None:
                self.stats["t_first"] = t0
        ref = _UrlRef(self, image_id)
        info: dict = {}
        attempts = 0
        err = None
        while True:
            if cancel is not None and cancel.is_set():
                err = "cancelled"
                break
            if ref.url is None:
                err = ref.presign()
                if err:
                    break
            attempts += 1
            path, err, info = self.download(ref, dest_dir, key, cancel=cancel)
            if not err or not info.get("retry") or attempts > self.retries:
                break
            time.sleep(self.backoff_s * (2 ** (attempts - 1)))
        elapsed = time.monotonic() - t0
        res.update(content_type=info.get("content_type"), bytes=info.get("bytes"), parts=info.get("parts"),
                   presign_ms=round(ref.presign_s * 1000), download_ms=round(max(0.0, elapsed - ref.presign_s) * 1000),
                   attempts=attempts)
        with self._lock:
            self.stats["presign_s"] += ref.presign_s
            self.stats["presigns"] += 1
        if err:
            res["download_error"] = err
            return res
        res["file"] = f"images/{uuid}/{path.name}"
        ok, size = make_thumb(path, dest_dir / f"{key}.thumb.jpg")
        if ok:
            res["thumb"] = f"images/{uuid}/{key}.thumb.jpg"
        if size:
            res["file_width"], res["file_height"] = size
        return res

    # ---- per-assessment registry -------------------------------------------------------------------------------
    def _batch(self, uuid: str) -> _Batch:
        with self._lock:
            b = self.batches.get(uuid)
            if b is None:
                b = self.batches[uuid] = _Batch(uuid)
            return b

    def _submit(self, b: _Batch, key: str, ident) -> None:
        with b.lock:
            if key in b.jobs:
                return
            b.jobs[key] = ident
        with self._lock:
            self.stats["jobs"] += 1
        b.futures[key] = self.pool.submit(b.uuid, lambda: self._job(b, key, ident))

    def _job(self, b: _Batch, key: str, ident) -> None:
        try:
            r = self.one(b.uuid, key, ident, cancel=b.cancel)
        except Exception as e:  # noqa: BLE001 - one image never breaks the others
            r = {"file": None, "thumb": None, "download_error": f"download failed ({type(e).__name__})"}
        self._complete(b, key, r)

    def start(self, uuid: str, by_tag: dict, scopes=SCOPES) -> dict:
        """Called as soon as the tag-analysis payload is fetched: every image of the requested scopes is queued
        right away (in parallel with the scoring). -> keymap {str(image_id or name): file key} for build_images."""
        uuid = str(uuid or "")
        if not UUID_RE.match(uuid) or self._closed:
            return {}
        b = self._batch(uuid)
        if uuid in self._cancelled:
            b.cancel.set()
            return {}
        for scope in scopes:
            for im in (by_tag or {}).get(scope) or []:
                if not isinstance(im, dict):
                    continue
                iid, name = im.get("image_id"), im.get("image_name")
                ident = str(iid if iid is not None else name)
                with b.lock:
                    if ident in b.keymap:
                        continue
                    b.keymap[ident] = safe_image_key(ident, b.used)
                    fkey = b.keymap[ident]
                self._submit(b, fkey, iid if iid is not None else name)
        return dict(b.keymap)

    def cancel(self, uuid: str) -> None:
        """The assessment failed / timed out: its images are not needed for any viewer — drop the queued ones,
        the running ones stop at their next chunk (their temp files are removed)."""
        self._cancelled.add(uuid)
        b = self.batches.get(uuid)
        if b is None:
            return
        b.cancel.set()
        n = self.pool.cancel_group(uuid)
        if n:
            emit(f"[{uuid[:8]}…] images: {n} queued download(s) cancelled (assessment not scored)")
        b.done.set()

    def _merge(self, b: _Batch, keys) -> bool:
        merged = False
        with b.merge_lock:
            for im in b.entries or []:
                k = im.get("file_key")
                if k in keys and k in b.results:
                    r = b.results[k]
                    im.update({kk: v for kk, v in r.items()})
                    im["download"] = "ok" if r.get("file") else "failed"
                    merged = True
        return merged

    def attach(self, full: dict, *, on_image=None, on_final=None, lock=None) -> _Batch:
        """The detail JSON exists now: merge what already arrived into its image entries, queue any entry no job
        covers yet, and from now on merge every completion (under `lock`) + call on_image() after each."""
        uuid = str(full.get("uuid") or "")
        entries = [im for s in (full.get("scopes") or {}).values() for im in (s.get("images") or [])]
        b = self._batch(uuid)
        for im in entries:
            ident = im.get("image_id") if im.get("image_id") is not None else im.get("image_name")
            self._submit(b, im["file_key"], ident)
        with b.lock:
            if lock is not None:
                b.merge_lock = lock
            b.on_image, b.on_final = on_image, on_final
            b.entries = entries
            keys = set(b.results)
        if self._merge(b, keys) and on_image is not None and (on_final is None or not self._all_done(b)):
            on_image()
        self._maybe_final(b)
        return b

    @staticmethod
    def _all_done(b: _Batch) -> bool:
        with b.lock:
            return len(b.results) >= len(b.jobs)

    def _complete(self, b: _Batch, key: str, r: dict) -> None:
        now = time.monotonic()
        with b.lock:
            b.results[key] = r
            done, n = len(b.results), len(b.jobs)
            attached = b.entries is not None
        with self._lock:
            self.totals["ok" if r.get("file") else "failed"] += 1
            self.stats["done"] += 1
            self.stats["t_last"] = now
            if r.get("file"):
                self.stats["bytes"] += int(r.get("bytes") or 0)
                self.stats["files"] += 1
        if b.cancel.is_set() and not attached:
            return
        if r.get("file"):
            secs = (r.get("download_ms") or 0) / 1000
            tail = (f" · img {key} {_mb(r.get('bytes'))} in {secs:.1f} s ({_rate(r.get('bytes'), secs)}) · presign "
                    f"{(r.get('presign_ms') or 0) / 1000:.1f} s · {r.get('parts') or 1} part"
                    + ("s" if (r.get("parts") or 1) > 1 else "")
                    + (f" · {r['attempts']} attempts" if (r.get("attempts") or 1) > 1 else ""))
        else:
            tail = f" ({r.get('download_error')}) · img {key}"
        emit(f"[{b.uuid[:8]}…] images {done}/{n}{tail}")
        self.progress()
        if attached:
            self._merge(b, {key})
            # the last image is persisted by on_final when there is one (one write, then the file is closed)
            if b.on_image is not None and (b.on_final is None or not self._all_done(b)):
                b.on_image()
            self._maybe_final(b)

    def _maybe_final(self, b: _Batch) -> bool:
        with b.lock:
            if b.finalized or b.entries is None or len(b.results) < len(b.jobs):
                return False
            b.finalized = True
            b.t_end = time.monotonic()
        rs = [r for r in b.results.values() if r.get("file")]
        nbytes = sum(int(r.get("bytes") or 0) for r in rs)
        secs = b.t_end - b.t0
        pres = [r.get("presign_ms") or 0 for r in b.results.values()]
        emit(f"[{b.uuid[:8]}…] images done: {len(rs)}/{len(b.results)} ok, {_mb(nbytes)} in {secs:.1f} s "
             f"({_rate(nbytes, secs)}), avg presign {(sum(pres) / max(1, len(pres))) / 1000:.2f} s")
        if b.on_final is not None:
            b.on_final(b.summary())
        b.done.set()
        self.progress(force=True)
        return True

    def progress(self, force: bool = False) -> None:
        """Machine line for the run header: images k/N · aggregate KB/s (at most twice a second)."""
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_progress < 0.5:
                return
            self._last_progress = now
            st = self.stats
            secs = (now - st["t_first"]) if st["t_first"] else 0.0
            line = {"done": st["done"], "total": st["jobs"], "ok": self.totals["ok"], "failed": self.totals["failed"],
                    "bytes": st["bytes"], "kbps": round(st["bytes"] / 1024 / secs, 1) if secs > 0 else 0.0}
        emit("AI_SCORE_IMG_PROGRESS " + json.dumps(line))

    def summary_line(self) -> str:
        st = self.stats
        secs = ((st["t_last"] or 0) - (st["t_first"] or 0)) if st["t_first"] else 0.0
        return (f"images: {st['files']} files, {_mb(st['bytes'])} in {secs:.1f} s, aggregate "
                f"{_rate(st['bytes'], secs)}, avg presign {st['presign_s'] / max(1, st['presigns']):.2f} s "
                f"({self.workers} parallel, {self.parts} part(s) per image)")

    # ---- one assessment, synchronously (tests / simple callers) ------------------------------------------------
    def load(self, full: dict, on_image=None) -> dict:
        """Downloads the assessment's images (both scopes, each image once) and fills their entries in `full`.
        on_image(): called after EACH image (its entries already updated) so the caller can persist progress."""
        uuid = str(full.get("uuid") or "")
        entries = [im for s in (full.get("scopes") or {}).values() for im in (s.get("images") or [])]
        if not UUID_RE.match(uuid):
            for im in entries:
                im.update(download="failed", download_error="not a canonical assessment uuid")
            return {"uuid": uuid, "total": len(entries), "ok": 0, "failed": len(entries)}
        b = self.attach(full, on_image=on_image)
        # no overall timeout: every image is bounded by its own read timeout + deadline_s
        b.done.wait()
        return b.summary()

    def close(self) -> None:
        self._closed = True
        self.pool.shutdown()
        self.chunk_pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------------------------------------------
# compact line + files
# ---------------------------------------------------------------------------------------------------------------
def compact(full: dict) -> dict:
    out = {k: full.get(k) for k in ("uuid", "status", "error", "stage", "attribution_mismatch")}
    out["drift"] = bool(full.get("drift"))
    rules: dict = {}
    upstream: dict = {}
    for scope in SCOPES:
        s = (full.get("scopes") or {}).get(scope)
        if not s:
            out[scope] = None
            continue
        ep = full.get("endpoint") or {}
        out[scope] = {"score": s.get("score"), "condition": s.get("condition"),
                      "missing_images": s.get("missing_images"),
                      "outcome": (ep.get("outcomes") or {}).get(scope),
                      "comment": (ep.get("additional_comments") or {}).get(scope),
                      **(s.get("counts") or {})}
        for rid, n in (s.get("rules") or {}).items():
            rules[rid] = rules.get(rid, 0) + n
        for rid, n in (s.get("upstream_rules") or {}).items():
            upstream[rid] = upstream.get(rid, 0) + n
    out["rules"] = {rid: {"label": RULES.get(rid, rid), "n": n} for rid, n in rules.items()}
    out["upstream"] = {rid: {"label": RULES.get(rid, rid), "n": n} for rid, n in upstream.items()}
    # the code rule that removed most detected damages (AICDB-side lists never entered the scoring code)
    removal = {rid: v for rid, v in out["rules"].items() if rid != "suppressed"}
    out["top_rule"] = max(removal.items(), key=lambda kv: kv[1]["n"])[1]["label"] if removal else None
    ep = full.get("endpoint") or {}
    for k in ("complete", "labeler_override_enabled", "additional_comments", "min_score", "action", "reason"):
        out[k] = ep.get(k)
    return out


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(redact(json.dumps(data, ensure_ascii=False, default=str)), encoding="utf-8")
    os.replace(tmp, path)


def _progress_lines(k: int, n: int, full: dict) -> list[str]:
    head = f"[{k}/{n}] {full['uuid'][:8]}…"
    if full.get("status") != "ok":
        return [f"{head} ✗ {full.get('error')}"]
    lines = []
    for scope, s in (full.get("scopes") or {}).items():
        if s.get("missing_images"):
            lines.append(f"{head} {scope}: no images")
            continue
        c = s["counts"]
        lines.append(f"{head} {scope}: {c['detected']} detected → {c['kept']} kept, {c['removed']} removed"
                     + (f" ({c['suppressed']} suppressed)" if c["suppressed"] else "")
                     + f" · score {s['score']} {s['condition']}")
    if full.get("attribution_mismatch"):
        lines.append(f"{head} ⚠ attribution_mismatch — see the details")
    return lines


# ---------------------------------------------------------------------------------------------------------------
# fixture mode (tests): AICDB + car angles from a file, no network
# ---------------------------------------------------------------------------------------------------------------
def _install_fixture(m: dict, path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    src, pl = m["aicdb_source"], m["pl"]

    def fetch_images_by_tag(uuid, token, *, tags=None):
        entry = data.get(uuid)
        if entry is None:
            return {"assessment_uuid": uuid, **{t: [] for t in (tags or SCOPES)}}
        err = entry.get("error")
        if err == "401":
            raise src.AICDBSourceError("401 Unauthorized — the AICDB login token is invalid or expired.")
        if err == "refused":
            raise src.AICDBSourceError(f"Failed to fetch tag-analysis (all tags) for {uuid}: ConnectionError: "
                                       "Connection refused")
        if err == "echo_token":  # a platform error that (wrongly) carries the token must still be masked
            raise src.AICDBSourceError(f"boom with Bearer {token}")
        if err == "sleep":  # a stuck assessment (timeout handling)
            time.sleep(float(entry.get("seconds", 60)))
        by_tag = entry.get("by_tag") or {}
        return {"assessment_uuid": uuid, **{t: by_tag.get(t) or [] for t in (tags or SCOPES)}}

    def car_angle_labels(uuid):
        entry = data.get(uuid) or {}
        if entry.get("angle_error"):
            raise RuntimeError("angle source down")
        return dict(entry.get("angle_labels") or {})

    # car angles: "angle_rows_cache" = the app-Mongo cache rows (store.get_car_angle_rows); "angle_rows_prod" (or the
    # older "angle_labels" {file_name: label}) = the prod rows (car_angle.fetch_rows); "angle_error" = the source fails
    def get_car_angle_rows(uuid):
        entry = data.get(uuid) or {}
        if entry.get("angle_error"):
            raise RuntimeError("angle source down")
        return [dict(r) for r in entry.get("angle_rows_cache") or []]

    def fetch_rows(uuid):
        entry = data.get(uuid) or {}
        rows = entry.get("angle_rows_prod")
        if rows is None:
            rows = [{"assessment_id": uuid, "file_name": k, "label": v}
                    for k, v in (entry.get("angle_labels") or {}).items()]
        return [dict(r) for r in rows]

    src.fetch_images_by_tag = fetch_images_by_tag
    pl.car_angle_labels = car_angle_labels
    store = m.get("store")
    if store is None:
        import types
        store = m["store"] = types.SimpleNamespace()
    store.get_car_angle_rows = get_car_angle_rows
    angle = getattr(pl, "_angle", None) or m.get("car_angle")
    if angle is None:
        import types
        angle = m["car_angle"] = types.SimpleNamespace()
    angle.fetch_rows = fetch_rows

    # images: "images" {image_id: {presign: 200|404|401|..., file | b64, content_type, content_length, http_status,
    # timeout, echo_url}} — a fake presigned URL (with a fake signature) per image, the bytes from the file
    dl = m.get("downloader")
    if dl is None:
        return
    specs = {str(k): v for entry in data.values() if isinstance(entry, dict)
             for k, v in (entry.get("images") or {}).items()}
    by_url: dict = {}
    import base64
    import uuid as _uuid

    def _presign_url(session, image_id, auth, *, token_source=""):
        spec = specs.get(str(image_id))
        status = 404 if spec is None else int(spec.get("presign", 200))
        if status == 401:
            raise dl.DownloadError("401 Unauthorized — the AICDB login token is invalid or expired.")
        if hasattr(session, "last_status"):
            session.last_status = status
        if status != 200 or not auth.endswith(token_source or "\0"):
            return None
        url = (f"https://bucket.s3.invalid/assessments/{image_id}.bin?X-Amz-Credential=FIXTURECRED"
               f"&X-Amz-Signature=PRESIGNED-{_uuid.uuid4().hex}")
        by_url[url] = spec
        return url

    class _HTTPError(Exception):
        def __init__(self, code, url):
            super().__init__(f"{code} Client Error for url: {url}")
            self.response = types_ns(status_code=code)

    class ReadTimeout(Exception):
        pass

    class _Resp:
        def __init__(self, body: bytes, headers: dict):
            self._body, self.headers, self.status_code = body, headers, 200

        def iter_content(self, chunk_size=8192):
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i:i + chunk_size]

        def close(self):
            pass

    def open_image_stream(url):
        spec = by_url[url]
        if spec.get("echo_url"):          # a noisy library printing the URL: must come out masked
            print(f"GET {url}", flush=True)
        if spec.get("timeout"):
            raise ReadTimeout(f"read timed out ({url})")
        code = int(spec.get("http_status", 200))
        if code != 200:
            raise _HTTPError(code, url)
        body = Path(spec["file"]).read_bytes() if spec.get("file") else base64.b64decode(spec.get("b64") or "")
        headers = {"Content-Type": spec.get("content_type", "image/jpeg")}
        if spec.get("content_length") is not None:
            headers["Content-Length"] = str(spec["content_length"])
        return _Resp(body, headers)

    dl._presign_url = _presign_url
    dl.open_image_stream = open_image_stream


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


# ---------------------------------------------------------------------------------------------------------------
def main(argv=None) -> int:
    token = _install_token()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--fixture-file", default=None, help="tests only: AICDB + angles from this JSON, no network")
    ap.add_argument("--no-dotenv", action="store_true", help="do not load the platform .env (tests)")
    args = ap.parse_args(argv)

    try:
        opts = json.loads(Path(args.input).read_text(encoding="utf-8"))
        uuids = list(dict.fromkeys(str(u) for u in opts["uuids"]))
        scope_opt = opts.get("scopes") or "both"
        opts["scopes"] = list(SCOPES) if scope_opt == "both" else [scope_opt]
        if any(s not in SCOPES for s in opts["scopes"]):
            raise ValueError(f"bad scopes {scope_opt!r}")
        concurrency = max(1, min(int(opts.get("concurrency") or 6), 32))
        timeout = max(5, int(opts.get("timeout_s") or 180))
        platform_dir = Path(opts.get("platform_dir") or os.getcwd()).expanduser().resolve()
        opts["aicdb_base_url"] = (opts.get("aicdb_base_url") or "").strip().rstrip("/")
        opts["image_aicdb_base_url"] = _norm_image_base(opts.get("image_aicdb_base_url") or opts["aicdb_base_url"])
        opts["load_images"] = bool(opts.get("load_images", True))
        opts["image_workers"] = max(1, min(int(opts.get("image_workers") or 16), 64))
        opts["image_chunks"] = max(1, min(int(opts.get("image_chunks") or 4), 16))
        opts["max_image_mb"] = max(1, min(int(opts.get("max_image_mb") or 25), 200))
    except (OSError, ValueError, KeyError, TypeError) as e:
        emit(f"AI_SCORE_FATAL bad input: {type(e).__name__}: {e}")
        return 2
    if not args.fixture_file and not token:
        emit(f"AI_SCORE_FATAL no AICDB token ({TOKEN_ENV} is empty)")
        return 2
    if token and len(token) < MIN_TOKEN_LEN:
        emit(f"AI_SCORE_FATAL the AICDB token is too short to be real (< {MIN_TOKEN_LEN} characters)")
        return 2
    if not opts["aicdb_base_url"]:
        emit("AI_SCORE_FATAL no AICDB base URL")
        return 2
    if args.fixture_file:
        _install_offline_guard()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    m = load_platform(platform_dir, opts["aicdb_base_url"], dotenv=not args.no_dotenv)
    if args.fixture_file:
        _install_fixture(m, Path(args.fixture_file))
    fns = _main_py_functions(platform_dir)
    get_condition, cond_note = _get_condition_from(fns)
    drift = drift_check(m, fns) + ([cond_note] if cond_note else [])
    for w in drift:
        emit(f"⚠ platform drift: {w}")
    ex = Explainer(m, opts, token, get_condition, drift)

    n = len(uuids)
    emit(f"Explaining {n} assessment(s) · scopes {'+'.join(opts['scopes'])} · {min(concurrency, n) or 1} in parallel · "
         f"AICDB {opts['aicdb_base_url']} · read-only"
         + (f" · images: {opts['image_workers']} download(s) at a time × {opts['image_chunks']} part(s) each, "
            f"started as soon as an assessment's image list is fetched ({opts['image_aicdb_base_url']})"
            if opts["load_images"] else " · images off"))
    counts = {"total": n, "ok": 0, "error": 0, "timeout": 0, "mismatch": 0}
    done_n = 0
    loader = ImageLoader(m, token, out_dir, opts) if opts["load_images"] else None
    if loader is not None:
        ex.on_fetched = lambda u, by_tag: loader.start(u, by_tag, opts["scopes"])
    attached: dict[str, tuple] = {}   # uuid -> (the loader's batch, the detail dict) — details that need images
    file_lock = threading.Lock()      # guards the detail dicts (image entries merged by download threads) + files
    closed: set[str] = set()          # uuids whose detail file is final (the image phase may no longer write)

    def save_progress(full: dict) -> None:
        with file_lock:
            if full["uuid"] in closed:
                return
            try:
                write_json(out_dir / f"{full['uuid']}.json", full)
            except OSError:
                pass

    def images_final(full: dict, r: dict) -> None:
        with file_lock:
            if full["uuid"] in closed:
                return
            closed.add(full["uuid"])
            try:
                write_json(out_dir / f"{full['uuid']}.json", full)
            except OSError as e:
                emit(f"could not write the detail file for {full['uuid']}: {type(e).__name__}")
        emit("AI_SCORE_IMAGES " + json.dumps(r))

    def work(u: str) -> dict:
        try:
            return ex.run_one(u)
        except Exception as e:  # noqa: BLE001 - run_one already catches; last line of defence
            return {"uuid": u, "status": "error", "error": f"{type(e).__name__}: {redact(str(e))}"}

    def finish(full: dict) -> None:
        nonlocal done_n
        done_n += 1
        status = full.get("status")
        counts["ok" if status == "ok" else "timeout" if status == "timeout" else "error"] += 1
        counts["mismatch"] += bool(full.get("attribution_mismatch"))
        try:
            write_json(out_dir / f"{full['uuid']}.json", full)
        except OSError as e:
            emit(f"could not write the detail file for {full['uuid']}: {e}")
        for line in _progress_lines(done_n, n, full):
            emit(line)
        emit("AI_SCORE_RESULT " + redact(json.dumps(compact(full), ensure_ascii=False, separators=(",", ":"),
                                                     default=str)))
        if loader is None:
            return
        if status == "ok" and any(s.get("images") for s in (full.get("scopes") or {}).values()):
            # the downloads started at fetch time: merge what already arrived, then every later image
            try:
                b = loader.attach(full, on_image=lambda: save_progress(full),
                                  on_final=lambda r: images_final(full, r), lock=file_lock)
                attached[full["uuid"]] = (b, full)
            except Exception as e:  # noqa: BLE001 - never breaks the run; the images stay "pending" -> marked below
                emit(f"[{full['uuid'][:8]}…] images failed: {type(e).__name__}")
        else:
            loader.cancel(full["uuid"])  # failed / timed out: no viewer needs its images

    # Own dispatcher instead of a fixed thread pool: a timed-out assessment gives its slot back at once (its
    # thread is abandoned — daemon, never joined), so a stuck one can never block the uuids still queued.
    results: queue.Queue = queue.Queue()
    todo = list(uuids)
    active: dict[str, float] = {}      # uuid -> start (monotonic), at most `concurrency` entries
    abandoned = 0

    def worker(u: str) -> None:
        results.put((u, work(u)))

    while todo or active:
        while todo and len(active) < concurrency:
            u = todo.pop(0)
            active[u] = time.monotonic()
            threading.Thread(target=worker, args=(u,), name=f"explain-{u[:8]}", daemon=True).start()
        try:
            u, full = results.get(timeout=0.25)
        except queue.Empty:
            pass
        else:
            if u in active:            # else: a late answer of an assessment already reported as timed out
                active.pop(u)
                finish(full)
        now = time.monotonic()
        for u, t0 in list(active.items()):
            if now - t0 > timeout:
                active.pop(u)
                abandoned += 1
                finish({"uuid": u, "status": "timeout", "error": f"timeout after {timeout}s", "stage": "running"})
    if abandoned:
        emit(f"{abandoned} timed-out worker(s) abandoned (still running in the background until this process exits)")
    if loader is not None:
        end = time.monotonic() + max(120, int(opts.get("images_wait_s") or 3600))
        for u, (b, _full) in attached.items():
            b.done.wait(max(0.0, end - time.monotonic()))
        for u, (b, full) in attached.items():   # still downloading: the detail file says so, then the process exits
            with file_lock:
                if u in closed:
                    continue
                closed.add(u)
                b.cancel.set()
                for im in b.entries or []:
                    if im.get("download") == "pending":
                        im.update(download="failed", download_error="download timeout (run time limit)")
                try:
                    write_json(out_dir / f"{u}.json", full)
                except OSError:
                    pass
            emit(f"[{u[:8]}…] images: stopped (run time limit) — the remaining images are reported as timeouts")
        loader.close()
        if loader.stats["jobs"]:
            emit(loader.summary_line())
        counts["images"] = {**loader.totals, "bytes": loader.stats["bytes"]}
    counts["blocked_writes"] = len(BLOCKED_WRITES)
    emit("AI_SCORE_DONE " + json.dumps(counts))
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)  # never wait for a stuck (timed-out) worker thread


if __name__ == "__main__":
    sys.exit(main())
