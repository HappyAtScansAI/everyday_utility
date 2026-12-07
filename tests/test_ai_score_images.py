"""AI Damage Score Explainer — images, car angles and the image endpoint.

* Offline tests: the runner's coordinate normalization, file-name sanitising, URL masking and the ImageLoader
  (size cap, content-type / magic-byte checks, file placement) against an in-process fake downloader; the app's
  image endpoint (path traversal, symlinks, bad ids, lazy thumbnails, 404) and the CSV export columns.
* Runner tests: the REAL runner.py with the REAL platform code in fixture mode (--fixture-file only): car-angle rows,
  presign answers and image bytes (generated here with Pillow) come from the fixture file, every socket connection is
  refused. Skipped when the platform venv is not on this machine.
"""

import io
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_ai_score import (PLATFORM_DIR, PLATFORM_PY, RUNNER, TOKEN, U1, _runner_module, _dmg, _part, _rect,
                           synthetic_fixture)

H = {"x-everyday-utility": "1"}
API = "/api/ai-score"
UA = "a1000000-0000-4000-8000-000000000001"   # app-Mongo cache rows + every kind of image outcome
UB = "b2000000-0000-4000-8000-000000000002"   # prod rows (cache empty)
UC = "c3000000-0000-4000-8000-000000000003"   # angle source fails
UD = "d4000000-0000-4000-8000-000000000004"   # other coordinate encodings
PRESIGN_MARK = "X-Amz-Signature"

Image = pytest.importorskip("PIL.Image")


def _img_bytes(fmt: str, size=(640, 480), color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


# ---- offline: coordinates ------------------------------------------------------------------------------------
def test_bbox_encodings():
    rn = _runner_module()
    assert rn.norm_bbox([10, 20, 110, 220], 1000, 800) == ([10.0, 20.0, 110.0, 220.0], "xyxy")
    # x2 < x1: cannot be xyxy -> xywh
    assert rn.norm_bbox([300, 200, 50, 40], 1000, 800) == ([300.0, 200.0, 350.0, 240.0], "xywh")
    assert rn.norm_bbox([0.1, 0.25, 0.2, 0.5], 1000, 800) == ([100.0, 200.0, 200.0, 400.0], "normalized_xyxy")
    assert rn.norm_bbox({"x": 5, "y": 6, "width": 10, "height": 20}, 100, 100) == ([5.0, 6.0, 15.0, 26.0], "dict_xywh")
    assert rn.norm_bbox({"x1": 1, "y1": 2, "x2": 3, "y2": 4}) == ([1.0, 2.0, 3.0, 4.0], "dict_xyxy")
    assert rn.norm_bbox(None) == (None, None) and rn.norm_bbox([1, 2]) == (None, None)
    assert rn.norm_bbox(["a", 1, 2, 3]) == (None, None)


def test_polygon_encodings():
    rn = _runner_module()
    flat_ring = [[0, 0, 10, 0, 10, 10, 0, 10]]                    # the AICDB shape
    pairs = [[0, 0], [10, 0], [10, 10], [0, 10]]
    bare = [0, 0, 10, 0, 10, 10, 0, 10]
    want = [[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]]
    assert rn.norm_polygon(flat_ring) == want
    assert rn.norm_polygon(pairs) == want
    assert rn.norm_polygon(bare) == want
    assert rn.norm_polygon([pairs, [[50, 50], [60, 50], [60, 60]]]) == want + [[[50.0, 50.0], [60.0, 50.0], [60.0, 60.0]]]
    assert rn.norm_polygon([{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 10, "y": 10}]) == [[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0]]]
    assert rn.norm_polygon([[0.0, 0.0, 0.5, 0.0, 0.5, 0.5]], 200, 100) == [[[0.0, 0.0], [100.0, 0.0], [100.0, 50.0]]]
    assert rn.norm_polygon([[1, 2, 3, 4]]) == []                  # < 3 points dropped
    g = rn.geometry({"bounding_box": None, "polygon": [[[5, 5, 20, 5, 20, 30]]][0]}, 100, 100)
    assert g["bounding_box"] == [5.0, 5.0, 20.0, 30.0] and g["coords"] == "from_polygon"
    g = rn.geometry({"bounding_box": [1, 1, 9, 9], "polygon": [[0, 0, 9, 0, 9, 9, 0, 9], [0, 0, 1, 0, 1, 1]]}, 10, 10)
    assert g["polygon"] == [[0.0, 0.0], [9.0, 0.0], [9.0, 9.0], [0.0, 9.0]]   # the largest ring
    assert g["bounding_box_raw"] == [1, 1, 9, 9] and len(g["polygon_rings"]) == 2


def test_safe_keys_sniffing_and_url_masking():
    rn = _runner_module()
    used = set()
    assert rn.safe_image_key("../../etc/passwd", used) == "etc_passwd"
    assert rn.safe_image_key("../../etc/passwd", used) == "etc_passwd_2"
    assert rn.safe_image_key(12345) == "12345" and rn.safe_image_key("") == "image"
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,80}", rn.safe_image_key("x" * 500 + "/\\ :*?"))
    assert rn.sniff_image(_img_bytes("JPEG")[:16]) == "jpg"
    assert rn.sniff_image(_img_bytes("PNG")[:16]) == "png"
    assert rn.sniff_image(_img_bytes("WEBP")[:16]) == "webp"
    assert rn.sniff_image(b"<html><body>") is None
    url = "https://b.s3.invalid/k/1.jpg?X-Amz-Credential=CRED&X-Amz-Signature=SIGSECRET123"
    rn.add_secret_url(url)
    out = rn.redact(f"GET {url} / host=b url=/k/1.jpg?X-Amz-Credential=CRED&X-Amz-Signature=SIGSECRET123")
    assert "SIGSECRET123" not in out and "CRED" not in out


class _FakeResp:
    def __init__(self, body, headers):
        self.body, self.headers = body, headers

    def iter_content(self, chunk_size=8192):
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i:i + chunk_size]

    def close(self):
        pass


def _fake_dl(answers: dict):
    """A downloader module stand-in: answers[image_id] = (presign status, body, headers)."""
    import types

    class DownloadError(Exception):
        pass

    urls = {}

    def _presign_url(session, image_id, auth, *, token_source=""):
        status, body, headers = answers[image_id]
        session.last_status = status
        if status == 401:
            raise DownloadError("401 Unauthorized")
        if status != 200:
            return None
        url = f"https://bucket.s3.invalid/{image_id}?{PRESIGN_MARK}=SECRET{image_id}"
        urls[url] = (body, headers)
        return url

    def open_image_stream(url):
        print(f"noisy library: GET {url}")
        return _FakeResp(*urls[url])

    return types.SimpleNamespace(DownloadError=DownloadError, _presign_url=_presign_url,
                                 _auth_header=lambda t: f"Bearer {t}", open_image_stream=open_image_stream)


def test_image_loader_offline(tmp_path):
    rn = _runner_module()
    jpg, png = _img_bytes("JPEG", (800, 600)), _img_bytes("PNG", (120, 90))
    big = b"\xff\xd8\xff" + os.urandom(1024 * 1024 + 10)
    answers = {
        "1": (200, jpg, {"Content-Type": "image/jpeg"}),
        "2": (200, png, {"Content-Type": "application/octet-stream"}),         # type from the magic bytes
        "2b": (200, png, {"Content-Type": "png"}),                             # bare Content-Type from S3 object metadata
        "3": (404, b"", {}),
        "4": (200, b"<html>login</html>", {"Content-Type": "text/html"}),
        "5": (200, b"GIF89a....", {"Content-Type": "image/gif"}),               # image/* header, not jpg/png/webp
        "6": (200, big, {"Content-Type": "image/jpeg"}),                        # streamed past the cap
        "7": (200, jpg, {"Content-Type": "image/jpeg", "Content-Length": str(50 * 1024 * 1024)}),
        "../x": (200, png, {"Content-Type": "image/png"}),
    }
    m = {"downloader": _fake_dl(answers)}
    loader = rn.ImageLoader(m, TOKEN, tmp_path / "out", {"image_workers": 2, "max_image_mb": 1})
    loader._tls.session = object()
    used = set()
    ims = [{"image_id": k, "image_name": f"{k}.jpg", "file_key": rn.safe_image_key(k, used)} for k in answers]
    full = {"uuid": UA, "status": "ok", "scopes": {"exterior": {"images": ims}}}
    r = loader.load(full)
    loader.close()
    by = {im["image_id"]: im for im in ims}
    assert r == {"uuid": UA, "total": 9, "ok": 4, "failed": 5}
    assert by["1"]["file"] == f"images/{UA}/1.jpg" and by["1"]["thumb"] == f"images/{UA}/1.thumb.jpg"
    assert (by["1"]["file_width"], by["1"]["file_height"]) == (800, 600)
    assert by["2"]["file"] == f"images/{UA}/2.png"
    assert by["2b"]["file"] == f"images/{UA}/2b.png"
    assert by["3"]["download_error"] == "presign 404" and by["3"]["file"] is None
    assert by["4"]["download_error"].startswith("not an image (content-type text/html")
    assert by["5"]["download_error"] == "not an image (unknown format)"
    assert by["6"]["download_error"].startswith("too large")
    assert by["7"]["download_error"].startswith("too large (50.0 MB")
    assert by["../x"]["file"] == f"images/{UA}/x.png"            # sanitized
    files = sorted(p.relative_to(tmp_path / "out").as_posix() for p in (tmp_path / "out").rglob("*") if p.is_file())
    assert files == sorted([f"images/{UA}/1.jpg", f"images/{UA}/1.thumb.jpg", f"images/{UA}/2.png",
                            f"images/{UA}/2.thumb.jpg", f"images/{UA}/2b.png", f"images/{UA}/2b.thumb.jpg",
                            f"images/{UA}/x.png", f"images/{UA}/x.thumb.jpg"])
    # presigned URLs are credentials: registered for masking, never in the result
    assert "SECRET" not in json.dumps(full)
    assert rn.redact(f"x https://bucket.s3.invalid/1?{PRESIGN_MARK}=SECRET1") == "x ••••"

    # a token rejected at presign: every image after it is skipped without asking again
    m = {"downloader": _fake_dl({"a": (401, b"", {}), "b": (200, jpg, {"Content-Type": "image/jpeg"})})}
    loader = rn.ImageLoader(m, TOKEN, tmp_path / "out2", {"image_workers": 1})
    loader._tls.session = object()
    ims = [{"image_id": "a", "file_key": "a"}, {"image_id": "b", "file_key": "b"}]
    loader.load({"uuid": UA, "scopes": {"exterior": {"images": ims}}})
    loader.close()
    assert [im["download_error"] for im in ims] == ["presign 401 (token rejected)"] * 2
    # not a canonical uuid -> nothing is fetched or written
    bad = [{"image_id": "1", "file_key": "1"}]
    rn.ImageLoader(m, TOKEN, tmp_path / "out3", {}).load({"uuid": "../../x", "scopes": {"e": {"images": bad}}})
    assert bad[0]["download_error"] == "not a canonical assessment uuid" and not (tmp_path / "out3").exists()


# ---- the app: image endpoint + export --------------------------------------------------------------------------
@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    from app.core import config, context
    from app.core.jobs import JobManager
    from app.core.settings_store import SettingsStore
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(context, "jobs", JobManager(tmp_path / "data" / "jobs"))
    monkeypatch.setattr(context, "settings", SettingsStore(tmp_path / "data" / "settings"))
    from app.main import app
    with TestClient(app) as c:
        yield c


RUN_ID = "20260101-120000-abcdef"


def _seed_run(tmp_path, *, with_images=True):
    from app.services.ai_score import store
    run = {"id": RUN_ID, "created_at": time.time(), "uuids": [UA, UB], "scopes": "exterior",
           "aicdb_base_url": "http://aicdb.test/aicdb", "concurrency": 1, "job_id": "job-x", "finalized": True,
           "job_status": "succeeded", "results": {UA: {"uuid": UA, "status": "ok"}, UB: {"uuid": UB, "status": "ok"}}}
    store.save(run)
    out = store.out_dir(RUN_ID)
    d = out / "images" / UA
    d.mkdir(parents=True)
    if with_images:
        (d / "101.jpg").write_bytes(_img_bytes("JPEG", (1200, 900)))
        (d / "102.png").write_bytes(_img_bytes("PNG", (50, 40)))
        (d / "102.thumb.jpg").write_bytes(_img_bytes("JPEG", (40, 32)))
    detail = {"uuid": UA, "status": "ok", "scopes": {"exterior": {
        "score": 90.0, "condition": "Excellent",
        "damages": [{"image_id": 101, "image_name": "a.jpg", "prediction_id": 1, "damage_type": "dent",
                     "status": "kept", "bbox": [1, 2, 3, 4]},
                    {"image_id": 103, "image_name": "c.jpg", "prediction_id": 2, "damage_type": "scratch",
                     "status": "removed"}],
        "images": [{"image_id": 101, "image_name": "a.jpg", "angle_label": "Front side",
                    "angle_source": "app mongo cache", "file": f"images/{UA}/101.jpg"},
                   {"image_id": 103, "image_name": "c.jpg", "angle_label": None,
                    "angle_source": "none — polygon visibility fallback", "file": None}]}}}
    (out / f"{UA}.json").write_text(json.dumps(detail))
    return out


def test_image_endpoint_serves_and_refuses(app_client, tmp_path):
    out = _seed_run(tmp_path)
    base = f"{API}/runs/{RUN_ID}/assessments/{UA}/images"
    r = app_client.get(f"{base}/101")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["x-content-type-options"] == "nosniff" and "private" in r.headers["cache-control"]
    assert r.content[:3] == b"\xff\xd8\xff"
    assert app_client.get(f"{base}/102").headers["content-type"] == "image/png"
    # thumb: an existing one is served; a missing one is made lazily (Pillow in the app env) and cached
    assert Image.open(io.BytesIO(app_client.get(f"{base}/102", params={"size": "thumb"}).content)).size == (40, 32)
    t = app_client.get(f"{base}/101", params={"size": "thumb"})
    assert t.status_code == 200 and t.headers["content-type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(t.content)).size) == 360
    assert (out / "images" / UA / "101.thumb.jpg").is_file()
    # not downloaded / bad size
    assert app_client.get(f"{base}/103").status_code == 404
    assert app_client.get(f"{base}/103", params={"size": "thumb"}).status_code == 404
    assert app_client.get(f"{base}/101", params={"size": "huge"}).status_code == 400
    # bad ids / traversal
    for path in (f"{API}/runs/{RUN_ID}/assessments/{UA}/images/..%2F..%2Frun",
                 f"{API}/runs/{RUN_ID}/assessments/{UA}/images/101.jpg",
                 f"{API}/runs/{RUN_ID}/assessments/{UA}/images/a%00b",
                 f"{API}/runs/{RUN_ID}/assessments/{UA.upper()}/images/101",
                 f"{API}/runs/{RUN_ID}/assessments/not-a-uuid/images/101",
                 f"{API}/runs/{RUN_ID}/assessments/{UB}/images/101",                    # in the run, no images
                 f"{API}/runs/{RUN_ID}/assessments/{UD}/images/101",                    # not in the run
                 f"{API}/runs/..%2F..%2Fetc/assessments/{UA}/images/101",
                 f"{API}/runs/20990101-000000-ffffff/assessments/{UA}/images/101"):
        assert app_client.get(path).status_code in (404, 422), path
    # a symlink to a file outside the folder is refused (also as a thumb)
    secret = tmp_path / "outside.jpg"
    secret.write_bytes(_img_bytes("JPEG"))
    d = out / "images" / UA
    (d / "evil.jpg").symlink_to(secret)
    (d / "evil2.jpg").symlink_to(secret)
    (d / "evil2.thumb.jpg").symlink_to(secret)
    assert app_client.get(f"{base}/evil").status_code == 404
    assert app_client.get(f"{base}/evil2", params={"size": "thumb"}).status_code == 404
    # a symlinked uuid folder is refused too
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "101.jpg").write_bytes(_img_bytes("JPEG"))
    (out / "images" / UB).symlink_to(other, target_is_directory=True)
    assert app_client.get(f"{API}/runs/{RUN_ID}/assessments/{UB}/images/101").status_code == 404


def test_export_has_angle_and_image_columns(app_client, tmp_path):
    import csv
    from app.services.ai_score.router import EXPORT_COLUMNS
    _seed_run(tmp_path)
    assert EXPORT_COLUMNS[-3:] == ("angle_label", "angle_source", "image_file")
    text = app_client.get(f"{API}/runs/{RUN_ID}/export", params={"format": "csv"}).text
    rows = [dict(zip(EXPORT_COLUMNS, r)) for r in list(csv.reader(io.StringIO(text)))[1:]]
    a = next(r for r in rows if r["uuid"] == UA and r["image_name"] == "a.jpg")
    c = next(r for r in rows if r["uuid"] == UA and r["image_name"] == "c.jpg")
    assert (a["angle_label"], a["angle_source"], a["image_file"]) == ("Front side", "app mongo cache", f"images/{UA}/101.jpg")
    assert c["angle_source"] == "none — polygon visibility fallback" and c["image_file"] == ""
    b = next(r for r in rows if r["uuid"] == UB)
    assert b["status"] == "error" and len(b) == len(EXPORT_COLUMNS)


def test_settings_and_run_input_carry_image_options(app_client, tmp_path):
    from app.services.ai_score.settings import DEFAULT_AICDB_BASE_URL, DEFAULT_IMAGE_AICDB_BASE_URL, SETTINGS
    keys = {f.key: f for f in SETTINGS}
    assert keys["load_images"].default is True and keys["load_images"].type == "bool"
    assert keys["image_aicdb_base_url"].default == DEFAULT_IMAGE_AICDB_BASE_URL   # empty = the AICDB base URL
    assert keys["image_workers"].default == 16 and keys["image_chunks"].default == 4
    assert keys["max_image_mb"].default == 25
    assert "Mongo (read-only)" in keys["angle_labels_mode"].label and keys["angle_labels_mode"].default == "platform"
    st = app_client.get(f"{API}/status").json()
    assert st["load_images"] is True and st["image_workers"] == 16 and st["image_chunks"] == 4
    assert st["max_image_mb"] == 25
    assert st["image_aicdb_base_url"] == DEFAULT_AICDB_BASE_URL


# ---- the REAL runner (platform code, fixture mode) -------------------------------------------------------------
needs_platform = pytest.mark.skipif(not PLATFORM_PY.is_file() or not (PLATFORM_DIR / "services" / "pipeline.py").is_file(),
                                    reason=f"platform venv not found at {PLATFORM_PY} (set EU_TEST_PLATFORM_DIR)")


def _image_fixture(tmp_path) -> dict:
    base = synthetic_fixture()
    files = tmp_path / "imgsrc"
    files.mkdir()
    (files / "101.jpg").write_bytes(_img_bytes("JPEG", (1000, 1000)))
    (files / "102.png").write_bytes(_img_bytes("PNG", (1000, 1000), (20, 90, 200)))
    (files / "103.webp").write_bytes(_img_bytes("WEBP", (1000, 1000)))
    (files / "big.jpg").write_bytes(b"\xff\xd8\xff" + os.urandom(1024 * 1024 + 100))
    (files / "page.html").write_bytes(b"<html>sign in</html>")
    ext = base[U1]["by_tag"]["exterior"]
    interior = base[U1]["by_tag"]["interior"]
    # UD: other encodings for the viewer — car part polygon as [[x, y], ...] pairs, a bare flat damage polygon
    ud_image = {"image_id": 601, "image_name": "pairs.jpg", "width": 1000, "height": 1000,
                "car_parts_predictions": [{**_part(6001, "door", "left_front_door", (0, 0, 400, 300)),
                                           "polygon": [[0, 0], [400, 0], [400, 300], [0, 300]]}],
                "damage_predictions": [{**_dmg(1, "dent", (50, 50, 150, 150)),
                                        "polygon": [50, 50, 150, 50, 150, 150, 50, 150]}]}
    return {
        UA: {"by_tag": {"exterior": ext, "interior": interior},
             "angle_rows_cache": [
                 {"assessment_id": UA, "file_name": "ext_rear_angle.jpg", "label": "Rear Passenger side",
                  "confidence": 0.93, "url": "https://user:pw@host.invalid/x"},
                 {"assessment_id": UA, "file_name": "int_front_seat.jpg", "label": "Front Seat (Passenger side)"},
                 {"assessment_id": UA, "file_name": "ext_front_left.jpg", "label": "Front Driver side"},
                 {"assessment_id": "someone-else", "file_name": "ext_left_side.jpg", "label": "Rear side"}],
             "angle_rows_prod": [{"assessment_id": UA, "file_name": "ext_left_side.jpg", "label": "SHOULD NOT BE USED"}],
             "images": {"101": {"file": str(files / "101.jpg"), "content_type": "image/jpeg", "echo_url": True},
                        "102": {"file": str(files / "102.png"), "content_type": "application/octet-stream"},
                        "103": {"file": str(files / "103.webp"), "content_type": "image/webp"},
                        "201": {"file": str(files / "big.jpg"), "content_type": "image/jpeg"},
                        "202": {"file": str(files / "page.html"), "content_type": "text/html"}}},
        UB: {"by_tag": {"exterior": ext},
             "angle_labels": {"ext_rear_angle.jpg": "Rear Passenger side"}},   # prod rows (the cache is empty)
        UC: {"by_tag": {"exterior": ext}, "angle_error": True},
        UD: {"by_tag": {"exterior": [ud_image, {**ud_image, "image_id": 602, "image_name": "unknown.jpg"}]},
             "images": {"601": {"file": str(files / "101.jpg"), "content_type": "image/jpeg", "timeout": True}}},
    }


SPY_WRAPPER = """import json, sys
sys.path.insert(0, {runner_dir!r})
import runner
_orig = runner.load_platform
def load_platform(*a, **k):
    m = _orig(*a, **k)
    from services import store
    def spy(*a, **k):
        with open({spy!r}, "a") as f:
            f.write("save_car_angle\\n")
    store.save_car_angle = spy            # the guard's soft-block replaced by a spy: it must never be called
    probe = {{}}
    try:
        from pymongo.collection import Collection
        for name in ("insert_one", "insert_many", "update_one", "update_many", "replace_one", "delete_one",
                     "delete_many", "bulk_write", "find_one_and_update", "find_one_and_replace", "drop"):
            try:
                getattr(Collection, name)(None, {{}})
                probe[name] = "reachable"
            except runner.ReadOnlyViolation:
                probe[name] = "blocked"
            except Exception as e:
                probe[name] = type(e).__name__
    except ImportError:
        probe["pymongo"] = "missing"
    with open({probe!r}, "w") as f:
        json.dump(probe, f)
    return m
runner.load_platform = load_platform
sys.exit(runner.main())
"""


def _run_images(tmp_path, uuids, *, load_images=True, max_image_mb=1, scopes="both"):
    fx = _image_fixture(tmp_path)
    (tmp_path / "fixture.json").write_text(json.dumps(fx))
    inp = tmp_path / "input.json"
    inp.write_text(json.dumps({"uuids": uuids, "scopes": scopes, "aicdb_base_url": "http://aicdb.invalid/aicdb",
                               "concurrency": 3, "timeout_s": 60, "angle_labels_mode": "platform",
                               "platform_dir": str(PLATFORM_DIR), "load_images": load_images, "image_workers": 2,
                               "max_image_mb": max_image_mb}))
    wrapper = tmp_path / "wrap.py"
    wrapper.write_text(SPY_WRAPPER.format(runner_dir=str(RUNNER.parent), spy=str(tmp_path / "spy.txt"),
                                          probe=str(tmp_path / "probe.json")))
    out = tmp_path / "run" / "out"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AU_", "AICDB", "MONGO"))}
    env.update(EU_AICDB_TOKEN=f"Bearer {TOKEN}", PYTHONIOENCODING="utf-8")
    p = subprocess.run([str(PLATFORM_PY), "-u", str(wrapper), "--input", str(inp), "--out", str(out),
                        "--fixture-file", str(tmp_path / "fixture.json"), "--no-dotenv"],
                       cwd=PLATFORM_DIR, env=env, capture_output=True, text=True, timeout=240)
    return p, out


@needs_platform
def test_real_runner_images_angles_and_overlays(tmp_path):
    p, out = _run_images(tmp_path, [UA, UB, UC, UD])
    assert p.returncode == 0, p.stdout + p.stderr
    done = json.loads(next(line for line in p.stdout.splitlines() if line.startswith("AI_SCORE_DONE "))[14:])
    assert done["blocked_writes"] == 0 and done["ok"] == 4

    # read-only: save_car_angle never called, every Mongo write method blocked
    assert not (tmp_path / "spy.txt").exists()
    probe = json.loads((tmp_path / "probe.json").read_text())
    assert probe and all(v in ("blocked", "missing") for v in probe.values()), probe

    # secrets: token + presigned URLs never printed or written (a noisy library printing the URL is masked)
    texts = [p.stdout, p.stderr] + [f.read_text() for f in out.glob("*.json")]
    for t in texts:
        assert TOKEN not in t and PRESIGN_MARK not in t and "PRESIGNED-" not in t and "FIXTURECRED" not in t
        assert "user:pw@" not in t
    assert "GET ••••" in p.stdout
    assert re.search(rf"\[{UA[:8]}…\] images \d+/5", p.stdout) and f'"uuid": "{UA}"' in p.stdout

    full = json.loads((out / f"{UA}.json").read_text())
    ext, intr = full["scopes"]["exterior"], full["scopes"]["interior"]
    assert full["angle_labels"]["source"] == "app mongo cache"
    ims = {im["image_name"]: im for im in ext["images"] + intr["images"]}
    assert set(ims) == {"ext_front_left.jpg", "ext_left_side.jpg", "ext_rear_angle.jpg", "int_front_seat.jpg",
                        "int_rear_view.jpg"}

    # car angle per image = the cache rows (prod rows NOT consulted; other assessments' rows ignored)
    rear = ims["ext_rear_angle.jpg"]
    assert (rear["angle_label"], rear["angle_source"]) == ("Rear Passenger side", "app mongo cache")
    assert rear["angle_row"] == {"label": "Rear Passenger side", "confidence": 0.93, "rank": 5}
    assert ims["ext_front_left.jpg"]["angle_label"] == "Front Driver side"
    assert ims["int_front_seat.jpg"]["angle_label"] == "Front Seat (Passenger side)"
    left = ims["ext_left_side.jpg"]
    assert left["angle_label"] is None and left["angle_source"] == "none — polygon visibility fallback"
    # ... and the scoring used exactly these labels (the angle rule cites the cache label)
    d7 = next(d for d in rear["damages"] if d["prediction_id"] == 7)
    assert d7["status"] == "removed" and d7["rule_id"] == "angle" and "Rear Passenger side" in d7["rule"]

    # car parts copied, geometry normalized (flat ring -> [x, y] points) with the original kept
    fl = ims["ext_front_left.jpg"]
    door = next(cp for cp in fl["car_parts"] if cp["prediction_id"] == 1001)
    assert (door["car_part"], door["sub_part"], door["score"]) == ("door", "left_front_door", 0.95)
    assert door["bounding_box"] == [0.0, 0.0, 400.0, 300.0] and door["coords"] == "xyxy"
    assert door["polygon"] == [[0.0, 0.0], [400.0, 0.0], [400.0, 300.0], [0.0, 300.0]]
    assert door["polygon_raw"] == _rect(0, 0, 400, 300) and door["bounding_box_raw"] == [0, 0, 400, 300]
    assert len(ims["int_front_seat.jpg"]["car_parts"]) == 1           # interior part detections too

    # every detection present with its status: kept / suppressed / removed / upstream
    for scope in (ext, intr):
        img_keys = sorted(d["key"] for im in scope["images"] for d in im["damages"])
        assert img_keys == sorted(d["key"] for d in scope["damages"])
    dm = {d["prediction_id"]: d for d in fl["damages"]}
    assert {pid: d["status"] for pid, d in dm.items()} == {1: "kept", 2: "removed", 3: "removed", 4: "removed",
                                                           5: "removed", 9: "suppressed", 99: "upstream"}
    kept = dm[1]
    assert kept["severity"] and kept["area"] and kept["sub_area"] and kept["deduction"] > 0
    assert kept["bounding_box"] == [50.0, 50.0, 150.0, 150.0] and kept["polygon"][0] == [50.0, 50.0]
    assert dm[9]["severity"] and dm[9]["rule_id"] == "suppressed"
    rust = dm[2]
    assert (rust["removed_by"], rust["rule_id"]) == ("enrich", "rust") and rust["rule"]
    assert rust["severity"] is None and rust["severity_note"] == "not resolved (removed before severity)"
    assert dm[3]["rule_id"] == "enrich_dedup" and dm[4]["rule_id"] == "sheet" and dm[4]["severity"]
    assert dm[99]["rule_id"] == "aicdb_rejected" and dm[99]["bounding_box"] == [10.0, 10.0, 30.0, 30.0]
    assert fl["counts"] == {"kept": 1, "removed": 4, "suppressed": 1, "upstream": 1}

    # files: only under images/<uuid>/, sanitized names, right formats, thumbnails
    assert fl["download"] == "ok" and fl["file"] == f"images/{UA}/101.jpg" and fl["thumb"] == f"images/{UA}/101.thumb.jpg"
    assert left["file"] == f"images/{UA}/102.png"                     # octet-stream -> type from the magic bytes
    assert rear["file"] == f"images/{UA}/103.webp"
    assert ims["int_front_seat.jpg"]["download_error"].startswith("too large")
    assert ims["int_rear_view.jpg"]["download_error"].startswith("not an image (content-type text/html")
    assert Image.open(out / fl["thumb"]).size == (360, 360)
    all_files = sorted(f.relative_to(out).as_posix() for f in out.rglob("*") if f.is_file())
    assert all(f.endswith(".json") and "/" not in f or re.fullmatch(r"images/[0-9a-f-]{36}/[A-Za-z0-9_-]+(\.thumb)?\.(jpg|png|webp)", f)
               for f in all_files), all_files
    assert not any(f.endswith(".part") or f.endswith(".tmp") for f in all_files)

    # prod rows when the cache is empty; a failing angle source -> {} + note, the run still scores
    fb = json.loads((out / f"{UB}.json").read_text())
    rb = {im["image_name"]: im for im in fb["scopes"]["exterior"]["images"]}
    assert rb["ext_rear_angle.jpg"]["angle_source"] == "prod core.assessment_files"
    assert rb["ext_front_left.jpg"]["angle_source"] == "none — polygon visibility fallback"
    assert rb["ext_front_left.jpg"]["file"] == f"images/{UB}/101.jpg"   # each assessment its own folder
    fc = json.loads((out / f"{UC}.json").read_text())
    assert fc["status"] == "ok" and any("car-angle labels unavailable" in n for n in fc["notes"])
    assert all(im["angle_label"] is None for im in fc["scopes"]["exterior"]["images"])

    # other encodings: [[x, y], ...] part polygon, bare flat damage polygon; a download timeout is per image
    fd = json.loads((out / f"{UD}.json").read_text())
    im, unknown = fd["scopes"]["exterior"]["images"]
    assert unknown["download_error"] == "presign 404" and unknown["download"] == "failed"
    assert im["car_parts"][0]["polygon"] == [[0.0, 0.0], [400.0, 0.0], [400.0, 300.0], [0.0, 300.0]]
    assert im["damages"][0]["polygon"] == [[50.0, 50.0], [150.0, 50.0], [150.0, 150.0], [50.0, 150.0]]
    assert im["download_error"] == "download timeout" and im["file"] is None


@needs_platform
def test_real_runner_images_disabled(tmp_path):
    p, out = _run_images(tmp_path, [UA], load_images=False, scopes="exterior")
    assert p.returncode == 0, p.stdout + p.stderr
    full = json.loads((out / f"{UA}.json").read_text())
    ims = full["scopes"]["exterior"]["images"]
    assert ims and all(im["download"] == "disabled" and im["file"] is None for im in ims)
    assert all(im["angle_label"] for im in ims if im["image_name"] != "ext_left_side.jpg")
    assert not (out / "images").exists() and "images off" in p.stdout


def test_slow_images_finish_and_progress_is_saved_per_image(tmp_path, monkeypatch):
    """Large images over a slow VPN: a transfer that keeps moving is not cut at 90 s any more, and every finished
    image is reported (and persistable) at once instead of only when the whole assessment is done."""
    rn = _runner_module()
    jpg = _img_bytes("JPEG", (800, 600))

    class SlowResp(_FakeResp):                      # 5 chunks; the fake clock moves 100 s per chunk
        def iter_content(self, chunk_size=8192):
            step = -(-len(self.body) // 5)
            for i in range(0, len(self.body), step):
                clock[0] += 100.0
                yield self.body[i:i + step]

    clock = [1000.0]
    monkeypatch.setattr(rn.time, "monotonic", lambda: clock[0])
    dl = _fake_dl({"slow": (200, jpg, {"Content-Type": "image/jpeg"}), "fast": (200, jpg, {"Content-Type": "image/jpeg"})})
    plain = dl.open_image_stream
    def stream(url):
        r = plain(url)
        return SlowResp(r.body, r.headers) if "slow" in url else r
    dl.open_image_stream = stream

    loader = rn.ImageLoader({"downloader": dl}, TOKEN, tmp_path / "out", {"image_workers": 1})
    assert loader.deadline_s == 900                # default cap per image: 15 min, not 90 s
    loader._tls.session = object()
    ims = [{"image_id": "fast", "file_key": "fast"}, {"image_id": "slow", "file_key": "slow"}]
    full = {"uuid": UA, "status": "ok", "scopes": {"exterior": {"images": ims}}}
    seen = []
    r = loader.load(full, on_image=lambda: seen.append(sorted(im["image_id"] for im in ims if im.get("download") == "ok")))
    loader.close()
    assert r == {"uuid": UA, "total": 2, "ok": 2, "failed": 0}       # the 500 s download succeeded
    assert seen == [["fast"], ["fast", "slow"]]                        # saved image by image
    assert loader.totals == {"ok": 2, "failed": 0}

    # a transfer that goes on past the configured cap still fails as a timeout
    loader = rn.ImageLoader({"downloader": dl}, TOKEN, tmp_path / "out2", {"image_workers": 1, "image_timeout_s": 300})
    loader._tls.session = object()
    ims = [{"image_id": "slow", "file_key": "slow"}]
    loader.load({"uuid": UA, "scopes": {"exterior": {"images": ims}}})
    loader.close()
    assert ims[0]["download_error"] == "download timeout" and ims[0]["download"] == "failed"
