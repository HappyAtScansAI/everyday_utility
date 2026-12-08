"""Calls the platform's AI damage score API for many assessments in parallel, in a background thread of this app.

For every uuid: POST <score_api_base_url>/api/ai_damage_score/<uuid>?breakdown=<bool>[&tag_value=…] with
"Authorization: Bearer <token>". That endpoint does everything itself (AICDB fetch, car angles, scoring, storing in
its MongoDB); this module only sends the requests and keeps the answers.

Each answer is written to runs/<id>/out/<uuid>.json as soon as it arrives (the page shows results live), and the
run's summary in run.json. With "Load images", the image viewer data is added per assessment (see images.py) and
the images are downloaded on a pool shared by the run. The token lives only in memory for the duration of the run.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from app.core import audit

from . import images as img
from . import store

SERVICE_ID = "ai-score"
SCOPES = ("exterior", "interior")


def score_url(base: str, uuid: str) -> str:
    return f"{base.rstrip('/')}/api/ai_damage_score/{uuid}"


def _mask(text: str, token: str) -> str:
    """Never let a token come back through an error message."""
    if token and len(token) >= 8:
        text = text.replace(token, "••••")
    return text


def _error_text(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return (r.text or r.reason_phrase or "")[:300]
    if isinstance(body, dict):
        msg = body.get("error") or body.get("detail") or body.get("message")
        if msg:
            return str(msg)[:300]
    return str(body)[:300]


# ---- shaping the answer ---------------------------------------------------------------------------------------
def _box(b):
    """[x1,y1,x2,y2] as floats when the API sent four numbers; anything else is kept as sent."""
    if isinstance(b, (list, tuple)) and len(b) == 4 and all(isinstance(v, (int, float)) for v in b):
        return [float(v) for v in b]
    return b


def _breakdown_rows(breakdown) -> list[dict]:
    if not isinstance(breakdown, dict):
        return []
    rows = []
    for im in breakdown.get("images") or []:
        for d in (im or {}).get("details") or []:
            rows.append({**d, "image_id": im.get("image_id"), "image_name": d.get("image_name") or im.get("image_name")})
    return rows


def _key(image_name, box) -> str:
    b = _box(box)
    return f"{image_name}|{[round(v) for v in b] if isinstance(b, list) and len(b) == 4 else b}"


def shape(body: dict) -> dict:
    """API answer -> per scope: score, condition, damages (one row per damage, breakdown matched in by image + box),
    images (name -> car angle + damage count), plus the breakdown rows as sent."""
    scopes = {}
    for s in SCOPES:
        images_map = body.get(f"{s}_images")
        if body.get(f"{s}_model_score") is None and not images_map:
            continue
        rows = _breakdown_rows(body.get(f"{s}_score_breakdown"))
        by_key = {}
        for r in rows:
            by_key.setdefault(_key(r.get("image_name"), r.get("bounding_box")), []).append(r)
        damages, images = [], []
        for name, dmg in (images_map or {}).items():
            real = [d for d in (dmg or []) if isinstance(d, dict) and d.get("damage_type") != "No Damage"]
            angle = next((d.get("car_angle") for d in real if d.get("car_angle")), None)
            images.append({"image_name": name, "car_angle": angle, "damages": len(real)})
            for d in real:
                match = (by_key.get(_key(name, d.get("bounding_box"))) or [None]).pop(0) if by_key else None
                damages.append({
                    "image_name": name, "damage_type": d.get("damage_type"), "severity": d.get("severity"),
                    "part_name": d.get("part_name"), "car_angle": d.get("car_angle"), "area": d.get("area"),
                    "sub_area": d.get("sub_area"), "bounding_box": _box(d.get("bounding_box")),
                    "deduction": (match or {}).get("deduction"), "priority": (match or {}).get("priority"),
                    "suppressed": (match or {}).get("suppressed"), "suppressed_by": (match or {}).get("suppressed_by"),
                })
        scopes[s] = {
            "score": body.get(f"{s}_model_score"), "condition": body.get(f"{s}_condition"),
            "total_deduction": (body.get(f"{s}_score_breakdown") or {}).get("total_deduction")
            if isinstance(body.get(f"{s}_score_breakdown"), dict) else None,
            "damages": damages, "images": images, "breakdown": rows or None,
            "missing_car_angle": sum(1 for d in damages if not d.get("car_angle")),
        }
    return scopes


def compact(detail: dict) -> dict:
    """The row of the summary table (run.json)."""
    body = detail.get("response") or {}
    out = {k: detail.get(k) for k in ("uuid", "status", "http_status", "error", "elapsed_s")}
    if detail.get("status") == "ok":
        out.update({k: body.get(k) for k in ("persisted", "removed", "exception_logged", "complete",
                                             "labeler_override_enabled", "additional_comments", "min_score")})
        for s in SCOPES:
            sc = (detail.get("scopes") or {}).get(s)
            out[s] = None if sc is None else {"score": sc["score"], "condition": sc["condition"],
                                              "damages": len(sc["damages"]), "images": len(sc["images"]),
                                              "missing_car_angle": sc["missing_car_angle"]}
    return out


IMAGE_FIELDS = ("download", "download_error", "file", "thumb", "file_width", "file_height", "width", "height")


# ---- running --------------------------------------------------------------------------------------------------
class Runs:
    """Background runs of this process (one at a time). A run survives page reloads; not a server restart."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active: dict[str, threading.Event] = {}
        self._fetchers: dict[str, dict] = {}   # run id -> {uuid: fetch(key)} while the run is live

    def fetch_now(self, run_id: str, uuid: str, key: str) -> dict | None:
        """Downloads one image of a live run right away (ahead of the queue), in the caller's thread. Returns the
        image entry's download fields, or None when the run is not live / that image is not known to it yet."""
        with self._lock:
            fetch = (self._fetchers.get(run_id) or {}).get(uuid)
        return fetch(key) if fetch else None

    def running(self, run_id: str | None = None) -> bool:
        with self._lock:
            return bool(self._active) if run_id is None else run_id in self._active

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            ev = self._active.get(run_id)
        if ev:
            ev.set()
        return ev is not None

    def start(self, run: dict, token: str, opts: dict, aicdb_token: str = "", after_scores=None) -> None:
        with self._lock:
            if self._active:
                raise RuntimeError("another run is still in progress — wait for it or cancel it")
            ev = self._active[run["id"]] = threading.Event()
        threading.Thread(target=self._run, args=(run, token, opts, ev, aicdb_token, after_scores), name=f"ai-score-{run['id']}",
                         daemon=True).start()

    def _run(self, run: dict, token: str, opts: dict, cancel: threading.Event, aicdb_token: str = "",
             after_scores=None) -> None:
        params = {"breakdown": "true" if opts["breakdown"] else "false"}
        if opts["tag_value"] != "both":
            params["tag_value"] = opts["tag_value"]
        headers = {"accept": "application/json", "Authorization": f"Bearer {token}"}
        aicdb_headers = {"accept": "application/json", "Authorization": f"Bearer {aicdb_token or token}"}

        def mask(text: str) -> str:
            return _mask(_mask(text, token), aicdb_token)
        t_run = time.monotonic()
        file_lock = threading.Lock()
        image_pool = ThreadPoolExecutor(max_workers=opts["image_workers"], thread_name_prefix="ai-score-img") \
            if opts["load_images"] else None
        img_client = httpx.Client(timeout=httpx.Timeout(60, connect=10),
                                  limits=httpx.Limits(max_connections=opts["image_workers"] + opts["concurrency"]),
                                  follow_redirects=True) if opts["load_images"] else None
        out_dir = store.out_dir(run["id"])
        key_locks: dict = {}                 # (uuid, file_key) -> Lock: one download per image, queued or clicked
        with self._lock:
            fetchers = self._fetchers[run["id"]] = {}

        def images_for(detail: dict) -> None:
            """tag-analysis -> viewer entries -> queue the downloads (each finished image rewrites the detail)."""
            uuid = detail["uuid"]
            try:
                ta = img.fetch_tag_analysis(img_client, opts["aicdb_base_url"], uuid, aicdb_headers)
            except (httpx.HTTPError, ValueError, RuntimeError) as e:
                ta = None
                detail.setdefault("notes", []).append(mask(f"images: AICDB tag-analysis failed — {e}"))
            img.build_images(detail, ta, set())
            with file_lock:
                store.write_detail(run["id"], uuid, detail)
            entries = [e for sc in detail["scopes"].values() for e in sc.get("images") or []
                       if e.get("download") == "pending"]
            by_key: dict = {}
            for e in entries:
                by_key.setdefault(e["file_key"], []).append(e)

            def fetch(key: str, clicked: bool = False) -> dict | None:
                group = by_key.get(key)
                if not group:
                    return None
                with file_lock:
                    lk = key_locks.setdefault((uuid, key), threading.Lock())
                with lk:                                  # a click and the queue never download the same image twice
                    if group[0].get("download") == "ok" or (group[0].get("download") == "failed" and not clicked):
                        return {k: group[0].get(k) for k in IMAGE_FIELDS}
                    if cancel.is_set() and not clicked:
                        res = {"download": "failed", "download_error": "cancelled"}
                    else:
                        res = img.download_one(img_client, opts["aicdb_base_url"], aicdb_headers, out_dir, uuid,
                                               group[0], opts["max_image_mb"] * 1048576)
                    if res.get("download_error"):
                        res["download_error"] = mask(res["download_error"])
                    with file_lock:
                        for e in group:
                            e.update(res)
                        store.write_detail(run["id"], uuid, detail)
                    return {k: group[0].get(k) for k in IMAGE_FIELDS}

            with self._lock:
                fetchers[uuid] = lambda key: fetch(key, clicked=True)
            for key in by_key:
                image_pool.submit(fetch, key)

        try:
            with httpx.Client(timeout=httpx.Timeout(opts["timeout_s"], connect=10),
                              limits=httpx.Limits(max_connections=opts["concurrency"]),
                              follow_redirects=False) as client:

                def fetch_angles(client, uuid: str) -> None:
                    """The car-angle rows the score API used (its own Mongo): GET <base>/api/car_angle/<uuid>, else
                    /api/car_angle_fetch/<uuid> (prod assessment_files). Saved for the rule explainer."""
                    for path, source in (("car_angle", "score API (its car-angle rows)"),
                                         ("car_angle_fetch", "score API (prod assessment_files)")):
                        try:
                            r = client.get(f"{opts['base_url']}/api/{path}/{uuid}", headers=headers)
                        except httpx.HTTPError:
                            continue
                        if r.status_code == 200:
                            try:
                                rows = [x for x in (r.json().get("rows") or []) if isinstance(x, dict)]
                            except ValueError:
                                rows = []
                            if rows:
                                store.write_angles(run["id"], uuid, {"rows": rows, "source": source})
                                return

                def one(uuid: str) -> None:
                    if cancel.is_set():
                        self._finish(run, {"uuid": uuid, "status": "cancelled", "error": "cancelled"})
                        return
                    t0 = time.monotonic()
                    detail = {"uuid": uuid, "url": score_url(opts["base_url"], uuid), "params": params}
                    try:
                        r = client.post(detail["url"], params=params, headers=headers)
                        detail["http_status"] = r.status_code
                        if r.status_code == 200:
                            body = r.json()
                            detail.update(status="ok", response=body, scopes=shape(body))
                        else:
                            hint = {401: " — the token was rejected (expired?)", 403: " — not allowed with this token",
                                    404: " — check the Score API base URL", 405: " — check the Score API base URL"
                                    }.get(r.status_code, "")
                            detail.update(status="error", error=f"HTTP {r.status_code}: {_error_text(r)}{hint}")
                            try:
                                detail["response"] = r.json()
                            except ValueError:
                                pass
                    except httpx.TimeoutException:
                        detail.update(status="error", error=f"timeout after {opts['timeout_s']} s")
                    except httpx.ConnectError:
                        detail.update(status="error", error=f"cannot connect to {opts['base_url']} — is the score API running?")
                    except (httpx.HTTPError, ValueError) as e:
                        detail.update(status="error", error=f"{type(e).__name__}: {e}")
                    detail["elapsed_s"] = round(time.monotonic() - t0, 2)
                    if detail.get("error"):
                        detail["error"] = mask(detail["error"])
                    self._finish(run, detail)
                    if opts.get("explain") and detail.get("status") == "ok" and not cancel.is_set():
                        fetch_angles(client, uuid)
                    if image_pool is not None and detail.get("status") == "ok" and not cancel.is_set():
                        images_for(detail)

                with ThreadPoolExecutor(max_workers=opts["concurrency"], thread_name_prefix="ai-score-call") as pool:
                    list(pool.map(one, run["uuids"]))
            # the rule explainer starts once every score answer (and its car angles) is in
            if after_scores is not None and not cancel.is_set():
                try:
                    after_scores()
                except Exception as e:  # noqa: BLE001 - never breaks the score run
                    with store.lock:
                        fresh = store.load(run["id"]) or run
                        fresh["explain_error"] = mask(f"could not start the rule explainer: {e}")
                        store.save(fresh)
            if image_pool is not None:
                image_pool.shutdown(wait=True, cancel_futures=False)   # queued downloads see `cancel` and skip
        finally:
            with self._lock:
                self._fetchers.pop(run["id"], None)    # clicks now take the stand-alone path (fresh client)
            if img_client is not None:
                img_client.close()
            with store.lock:
                fresh = store.load(run["id"]) or run
                fresh["finished_at"] = time.time()
                fresh["elapsed_s"] = round(time.monotonic() - t_run, 1)
                fresh["status"] = "cancelled" if cancel.is_set() else "done"
                store.save(fresh)
            counts = summary(fresh)
            audit.record(SERVICE_ID, "run-finished", target=f"run {run['id']}", status=fresh["status"],
                         detail=counts)
            with self._lock:
                self._active.pop(run["id"], None)
                self._fetchers.pop(run["id"], None)

    def _finish(self, run: dict, detail: dict) -> None:
        store.write_detail(run["id"], detail["uuid"], detail)

        with store.lock:
            fresh = store.load(run["id"]) or run
            fresh.setdefault("results", {})[detail["uuid"]] = compact(detail)
            store.save(fresh)


def summary(run: dict) -> dict:
    res = (run.get("results") or {}).values()
    return {"total": len(run.get("uuids", [])), "done": len(res),
            "ok": sum(1 for r in res if r.get("status") == "ok"),
            "error": sum(1 for r in res if r.get("status") == "error"),
            "persisted": sum(1 for r in res if r.get("persisted"))}


runs = Runs()
