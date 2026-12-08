"""Image viewer data for the AI damage score tab.

After the score API answered for an assessment:
  1. GET <aicdb>/visionplatform/assessments/<uuid>/tag-analysis (token) -> image ids, sizes, car parts and every
     raw detection per image;
  2. per image, the damages: the score API's kept damages (status "kept", or "suppressed" when its breakdown says
     so), matched to their raw detection by bounding box (for polygon / confidence), plus every raw detection the
     API did not keep (status "removed": dropped by the score API's filters);
  3. GET <aicdb>/imagesdata/<image_id>/presign_url -> download into runs/<id>/out/images/<uuid>/<key>.<ext>
     (+ thumbnail), on a pool shared by the whole run; the detail file is rewritten after every image.
The token and the presigned URLs are never written anywhere.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

import httpx

SCOPES = ("exterior", "interior")
THUMB_PX = 360
IMAGE_EXTS = ("jpg", "png", "webp")
_OK_CTYPES = ("application/octet-stream", "binary/octet-stream", "png", "jpg", "jpeg", "webp", "")
REMOVED_RULE = "Not in the score API answer — dropped by the platform's filters"


# ---- geometry: the AICDB payload is in image pixels, bbox [x1, y1, x2, y2], polygons as flat rings / pairs ------
def _num(v, nd=1):
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return None


def _floats(seq) -> list | None:
    try:
        return [float(v) for v in seq]
    except (TypeError, ValueError):
        return None


def norm_bbox(b, width=None, height=None) -> tuple[list | None, str | None]:
    """-> ([x1, y1, x2, y2] in pixels, encoding) or (None, None)."""
    enc = None
    if isinstance(b, dict):
        g = {str(k).lower(): v for k, v in b.items()}
        if all(k in g for k in ("x1", "y1", "x2", "y2")):
            a, enc = _floats([g["x1"], g["y1"], g["x2"], g["y2"]]), "dict_xyxy"
        elif all(k in g for k in ("xmin", "ymin", "xmax", "ymax")):
            a, enc = _floats([g["xmin"], g["ymin"], g["xmax"], g["ymax"]]), "dict_xyxy"
        else:
            v = _floats([g.get("x", g.get("left")), g.get("y", g.get("top")),
                         g.get("w", g.get("width")), g.get("h", g.get("height"))])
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
    """-> rings, each a list of [x, y] pixel points (rings with < 3 points dropped)."""
    if not poly or not isinstance(poly, (list, tuple)):
        return []
    first = poly[0]
    if isinstance(first, (int, float, dict)):
        raw = [poly]
    elif isinstance(first, (list, tuple)) and first and isinstance(first[0], (int, float)):
        raw = [poly] if len(poly) >= 3 and all(isinstance(q, (list, tuple)) and len(q) == 2 for q in poly) else poly
    else:
        raw = poly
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


def _largest_ring(rings: list) -> list:
    def area(r):
        return abs(sum(r[i][0] * r[(i + 1) % len(r)][1] - r[(i + 1) % len(r)][0] * r[i][1] for i in range(len(r)))) / 2
    return max(rings, key=area) if rings else []


def _same_box(a, b, tol: float = 2.0) -> bool:
    return bool(a and b) and all(abs(x - y) <= tol for x, y in zip(a, b))


# ---- files -------------------------------------------------------------------------------------------------------
_KEY_BAD = re.compile(r"[^A-Za-z0-9_-]")


def safe_image_key(image_id, used: set) -> str:
    """image_id -> a file-name-safe key: [A-Za-z0-9_-] only, at most 80 chars, unique within `used`."""
    k = _KEY_BAD.sub("_", str(image_id if image_id is not None else ""))[:80].strip("_") or "image"
    base, n = k, 1
    while k in used:
        n += 1
        k = f"{base[:74]}_{n}"
    used.add(k)
    return k


def sniff_image(head: bytes) -> str | None:
    """jpg / png / webp from the magic bytes (never from a name or a header)."""
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def make_thumb(src: Path, dest: Path) -> tuple[bool, tuple | None]:
    try:
        from PIL import Image
    except ImportError:
        return False, None
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        with Image.open(src) as im:
            size = im.size
            if size[0] * size[1] > 120_000_000:       # decompression-bomb guard
                return False, size
            im.draft("RGB", (THUMB_PX, THUMB_PX))
            im.thumbnail((THUMB_PX, THUMB_PX))
            im.convert("RGB").save(tmp, "JPEG", quality=82)
        os.replace(tmp, dest)
        return True, size
    except Exception:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        return False, None


# ---- AICDB ---------------------------------------------------------------------------------------------------------
def fetch_tag_analysis(client: httpx.Client, base: str, uuid: str, auth: dict) -> dict:
    """{"exterior": [image, ...], "interior": [...]} — one call; legacy single-tag APIs get one call per tag."""
    url = f"{base}/visionplatform/assessments/{uuid}/tag-analysis"
    r = client.get(url, headers=auth)
    if r.status_code in (400, 422):
        out = {}
        for tag in SCOPES:
            rt = client.get(url, params={"tag_value": tag}, headers=auth)
            if rt.status_code == 200:
                body = rt.json()
                out[tag] = body.get(tag) or body.get("images") or []
        return out
    if r.status_code != 200:
        raise RuntimeError(f"tag-analysis HTTP {r.status_code}"
                           + (" — token rejected" if r.status_code in (401, 403) else ""))
    body = r.json()
    if "images" in body and not any(t in body for t in SCOPES):
        return {"exterior": body.get("images") or []}
    return {t: body.get(t) or [] for t in SCOPES}


def _presign(client: httpx.Client, base: str, image_id, auth: dict) -> tuple[str | None, str | None]:
    try:
        r = client.get(f"{base}/imagesdata/{image_id}/presign_url", headers=auth)
    except httpx.TimeoutException:
        return None, "presign timeout"
    except httpx.HTTPError as e:
        return None, f"presign failed ({type(e).__name__})"
    if r.status_code != 200:
        return None, f"presign {r.status_code}" + (" (token rejected)" if r.status_code in (401, 403) else "")
    try:
        data = r.json()
    except ValueError:
        return None, "presign: not JSON"
    url = data.get("url") if data.get("success", True) else None
    return (url, None) if url else (None, "presign: no url")


def _download(client: httpx.Client, url: str, dest_dir: Path, key: str, max_bytes: int) -> tuple[Path | None, str | None]:
    tmp = dest_dir / f".{key}.{os.getpid()}.{threading.get_ident()}.part"
    try:
        with client.stream("GET", url) as r:
            if r.status_code != 200:
                return None, f"download HTTP {r.status_code}"
            ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            if not (ctype.startswith("image/") or ctype in _OK_CTYPES):
                return None, f"not an image ({ctype[:40]})"
            if int(r.headers.get("content-length") or 0) > max_bytes:
                return None, f"too large (> {max_bytes // 1048576} MB)"
            dest_dir.mkdir(parents=True, exist_ok=True)
            size, head = 0, b""
            with open(tmp, "wb") as fh:
                for chunk in r.iter_bytes(65536):
                    size += len(chunk)
                    if size > max_bytes:
                        return None, f"too large (> {max_bytes // 1048576} MB)"
                    if len(head) < 16:
                        head += chunk[:16]
                    fh.write(chunk)
        ext = sniff_image(head)
        if ext is None:
            return None, "not an image (unknown format)"
        dest = dest_dir / f"{key}.{ext}"
        os.replace(tmp, dest)
        return dest, None
    except httpx.TimeoutException:
        return None, "download timeout"
    except httpx.HTTPError as e:
        return None, f"download failed ({type(e).__name__})"
    finally:
        tmp.unlink(missing_ok=True)


# ---- building the viewer entries -----------------------------------------------------------------------------------
def _raw_damage(p: dict, w, h, idx: int) -> dict:
    box, enc = norm_bbox(p.get("bounding_box"), w, h)
    rings = norm_polygon(p.get("polygon"), w, h)
    return {"key": f"raw:{p.get('prediction_id', idx)}", "prediction_id": p.get("prediction_id"),
            "damage_type": p.get("damage_type"), "damage_subtype": p.get("damage_subtype"),
            "score": _num(p.get("score"), 3), "nested_subpart": p.get("nested_subpart"),
            "bounding_box": box, "coords": enc, "polygon": _largest_ring(rings),
            "bounding_box_raw": p.get("bounding_box")}


def build_images(detail: dict, tag_analysis: dict | None, used: set) -> None:
    """Adds scopes[s]["images"] (viewer entries) to `detail` from the score API damages + the raw AICDB data."""
    for s, sc in (detail.get("scopes") or {}).items():
        raw_by_name = {im.get("image_name"): im for im in (tag_analysis or {}).get(s) or [] if isinstance(im, dict)}
        api_by_name: dict = {}
        for d in sc.get("damages") or []:
            api_by_name.setdefault(d.get("image_name"), []).append(d)
        angles = {x.get("image_name"): x.get("car_angle") for x in sc.get("api_images") or sc.get("images") or []}
        names = list(dict.fromkeys([*raw_by_name, *angles, *api_by_name]))
        entries = []
        for name in names:
            raw = raw_by_name.get(name) or {}
            w, h = raw.get("width"), raw.get("height")
            raws = [_raw_damage(p, w, h, i) for i, p in enumerate(raw.get("damage_predictions") or [])
                    if isinstance(p, dict)]
            damages = []
            for i, d in enumerate(api_by_name.get(name) or []):
                box, enc = norm_bbox(d.get("bounding_box"), w, h)
                match = next((r for r in raws if not r.get("_used") and _same_box(r["bounding_box"], box)), None)
                if match:
                    match["_used"] = True
                status = "suppressed" if d.get("suppressed") else "kept"
                damages.append({
                    **({k: v for k, v in match.items() if k != "_used"} if match else {"key": f"api:{name}:{i}"}),
                    "damage_type": d.get("damage_type") or (match or {}).get("damage_type"),
                    "severity": d.get("severity"), "area": d.get("area"), "sub_area": d.get("sub_area"),
                    "part": d.get("part_name"), "car_part": d.get("part_name"), "car_angle": d.get("car_angle"),
                    "bounding_box": box or (match or {}).get("bounding_box"), "coords": enc or (match or {}).get("coords"),
                    "deduction": d.get("deduction"), "status": status,
                    "rule": ("Kept but not deducted" + (f" (suppressed by {d.get('suppressed_by')})" if d.get("suppressed_by") else ""))
                    if status == "suppressed" else None,
                })
            for r in raws:
                if r.pop("_used", False):
                    continue
                damages.append({**r, "status": "removed", "removed_by": "score API", "rule": REMOVED_RULE,
                                "severity_note": "not in the score API answer"})
            parts = []
            for p in raw.get("car_parts_predictions") or []:
                if isinstance(p, dict):
                    box, _ = norm_bbox(p.get("bounding_box"), w, h)
                    parts.append({"prediction_id": p.get("prediction_id"), "car_part": p.get("car_part"),
                                  "sub_part": p.get("sub_part"), "score": _num(p.get("score"), 3),
                                  "bounding_box": box, "polygon": _largest_ring(norm_polygon(p.get("polygon"), w, h))})
            counts = {st: sum(1 for d in damages if d["status"] == st) for st in ("kept", "suppressed", "removed", "upstream")}
            image_id = raw.get("image_id")
            entries.append({
                "image_id": image_id, "image_name": name, "width": w, "height": h,
                "file_key": safe_image_key(image_id if image_id is not None else name, used),
                "file": None, "thumb": None,
                "download": "pending" if image_id is not None else "failed",
                "download_error": None if image_id is not None else "not in the AICDB tag-analysis answer",
                "angle_label": angles.get(name), "angle_source": "score API" if angles.get(name) else None,
                "car_parts": parts, "damages": damages, "counts": counts,
            })
        sc["api_images"] = sc.get("api_images") or sc.get("images")
        sc["images"] = entries


def download_one(client: httpx.Client, base: str, auth: dict, out_dir: Path, uuid: str, entry: dict,
                 max_bytes: int) -> dict:
    url, err = _presign(client, base, entry["image_id"], auth)
    if err:
        return {"download": "failed", "download_error": err}
    dest_dir = out_dir / "images" / uuid
    path, err = _download(client, url, dest_dir, entry["file_key"], max_bytes)
    if err:
        return {"download": "failed", "download_error": err}
    res = {"download": "ok", "download_error": None, "file": f"images/{uuid}/{path.name}"}
    ok, size = make_thumb(path, dest_dir / f"{entry['file_key']}.thumb.jpg")
    if ok:
        res["thumb"] = f"images/{uuid}/{entry['file_key']}.thumb.jpg"
    if size:
        res["file_width"], res["file_height"] = size
        if not entry.get("width"):
            res["width"], res["height"] = size
    return res
