"""AI Damage Score Explainer tab.

* API tests run the job with a FAKE platform python (a script that prints what the real runner prints), so they
  need nothing but this repo. No network, no platform, no database.
* Runner tests run the REAL runner.py with the REAL platform code (its venv) against a SYNTHETIC tag-analysis
  payload built below, in fixture mode: AICDB + car angles come from a file, every socket connection is refused, the
  platform .env is not loaded. They are skipped when the platform venv is not on this machine.
"""

import csv
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.ai_score import commands, token_store
from app.services.ai_score.router import EXPORT_COLUMNS, parse_output
from app.services.ai_score.uuids import MAX_UUIDS, parse_uuids

H = {"x-everyday-utility": "1"}
API = "/api/ai-score"
TOKEN = "eyJFAKE.tok_SHOULD_NEVER_LEAK_7d1e.sig9"   # distinctive, fake
TOKEN2 = "eyJOTHER.saved_token_NEVER_LEAK_42.zz"
RUNNER = Path(commands.RUNNER)


def _find_platform() -> Path:
    """EU_TEST_PLATFORM_DIR, else the first ~/workspace/*/server that has the platform's scoring modules + a venv."""
    env = os.environ.get("EU_TEST_PLATFORM_DIR")
    if env:
        return Path(env).expanduser()
    for cand in sorted((Path.home() / "workspace").glob("*/server")):
        if (cand / "services" / "aicdb_source.py").is_file() and (cand / "venv" / "bin" / "python").is_file():
            return cand
    return Path("~/workspace/your-platform-repo/server").expanduser()


PLATFORM_DIR = _find_platform()
PLATFORM_PY = PLATFORM_DIR / "venv" / "bin" / "python"

U1 = "0f1e2d3c-4b5a-4697-8877-665544332211"
U2 = "11111111-2222-4333-8444-555555555555"
U3 = "22222222-3333-4444-8555-666666666666"
U4 = "33333333-4444-4555-8666-777777777777"
U5 = "44444444-5555-4666-8777-888888888888"
U_SLOW = "55555555-6666-4777-8888-999999999999"
US = "5f000000-0000-4000-8000-000000000001"
U_CHAIN = "66666666-7777-4888-8999-aaaaaaaaaaaa"
U_TWIN = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
U_UP = "88888888-9999-4aaa-8bbb-cccccccccccc"   # fake runner: slow (lock test)


# ---- uuid parsing ---------------------------------------------------------------------------------------------
def test_parse_uuids_separators_quotes_dupes_and_rejects():
    text = f"""assessment_uuid
"{U1}",{U2}  {U1.upper()} ; '{U3}'
[{U4}]\t`{U5}`;{U2};not-a-uuid {U1[:-1]} 0f1e2d3c4b5a46978877665544332211 $(id)
"""
    r = parse_uuids(text)
    assert r["uuids"] == [U1, U2, U3, U4, U5]
    assert r["duplicates"] == 2
    for bad in ("assessment_uuid", "not-a-uuid", U1[:-1], "0f1e2d3c4b5a46978877665544332211", "$(id)"):
        assert bad in r["rejected"]
    assert not r["too_many"]


def test_parse_uuids_cap():
    many = "\n".join(f"{i:08x}-0000-4000-8000-000000000000" for i in range(MAX_UUIDS + 1))
    r = parse_uuids(many)
    assert len(r["uuids"]) == MAX_UUIDS + 1 and r["too_many"]
    assert not parse_uuids("\n".join(many.splitlines()[:MAX_UUIDS]))["too_many"]


def test_parse_output_merges_lines():
    lines = ["noise", "AI_SCORE_RESULT " + json.dumps({"uuid": U1, "status": "ok"}), "AI_SCORE_RESULT {broken",
             "AI_SCORE_RESULT " + json.dumps({"uuid": "x", "status": "ok"}), 'AI_SCORE_DONE {"total": 1}']
    p = parse_output(lines)
    assert list(p["results"]) == [U1] and p["done"] == {"total": 1} and p["fatal"] is None
    assert parse_output(["PLATFORM_IMPORT_ERROR ModuleNotFoundError: x"])["fatal"].startswith("PLATFORM_IMPORT_ERROR")


# ---- command line ---------------------------------------------------------------------------------------------
def test_command_quoting_and_default_python(tmp_path, monkeypatch):
    pdir = tmp_path / "plat dir; $(x)"
    s = {"platform_dir": str(pdir), "platform_python": ""}
    assert commands.python_path(s) == pdir / "venv" / "bin" / "python"
    from app.core import platform as plat
    monkeypatch.setattr(plat, "IS_WINDOWS", True)
    assert commands.python_path(s) == pdir / "venv" / "Scripts" / "python.exe"
    monkeypatch.setattr(plat, "IS_WINDOWS", False)
    cmd = commands.run(s, tmp_path / "in put.json", tmp_path / "o ut", 3)
    parts = shlex.split(cmd.script)
    assert parts[:6] == ["cd", str(pdir), "&&", "exec", str(pdir / "venv" / "bin" / "python"), "-u"]
    assert parts[6:] == [str(RUNNER), "--input", str(tmp_path / "in put.json"), "--out", str(tmp_path / "o ut")]
    assert cmd.display == cmd.script and "3 assessments" in cmd.title


# ---- API with a fake platform python --------------------------------------------------------------------------
FAKE_PY = r'''#!{python}
import json, os, sys, time
args = sys.argv[1:]
inp = args[args.index("--input") + 1]
out = args[args.index("--out") + 1]
token = os.environ.get("EU_AICDB_TOKEN")
with open(os.environ["FAKE_ARGS"], "a") as f:
    f.write(json.dumps({{"argv": args, "cwd": os.getcwd(), "token": token}}) + "\n")
opts = json.load(open(inp))
print("Explaining", len(opts["uuids"]), flush=True)
for i, u in enumerate(opts["uuids"], 1):
    if u.startswith("5f"):
        time.sleep(30)
    full = {{"uuid": u, "status": "ok", "attribution_mismatch": u.startswith("0f"), "endpoint": {{}},
            "scopes": {{"exterior": {{"score": 88.0, "condition": "Good", "counts": {{}},
                "damages": [{{"image_name": "a.jpg", "prediction_id": 1, "damage_type": "dent", "car_part": "left_front_door",
                              "area": "LEFT", "sub_area": "FRONT_DOOR", "bbox": [1, 2, 3, 4], "status": "kept",
                              "deduction": 12.0, "severity": "medium"}},
                            {{"image_name": "b.jpg", "prediction_id": 2, "damage_type": "rust", "status": "removed",
                              "step_label": "enrich", "rule_id": "rust", "rule": "rust is never scored", "detail": "d"}}]}}}}}}
    json.dump(full, open(os.path.join(out, u + ".json"), "w"))
    compact = {{"uuid": u, "status": "ok", "attribution_mismatch": full["attribution_mismatch"],
               "exterior": {{"score": 88.0, "condition": "Good", "detected": 2, "kept": 1, "removed": 1, "suppressed": 0}},
               "interior": None, "rules": {{"rust": {{"label": "Rust is never scored", "n": 1}}}},
               "top_rule": "Rust is never scored"}}
    print(f"[{{i}}/{{len(opts['uuids'])}}] {{u[:8]}}… exterior: 2 detected → 1 kept, 1 removed", flush=True)
    print("AI_SCORE_RESULT " + json.dumps(compact), flush=True)
print('AI_SCORE_DONE {{"total": %d}}' % len(opts["uuids"]), flush=True)
'''


@pytest.fixture()
def fake_platform(tmp_path):
    if os.name == "nt":
        pytest.skip("the fake platform python is a shebang script")
    pdir = tmp_path / "my platform" / "server"
    (pdir / "services").mkdir(parents=True)
    (pdir / "main.py").write_text("")
    (pdir / "services" / "pipeline.py").write_text("")
    py = tmp_path / "fake python"
    py.write_text(FAKE_PY.format(python=sys.executable))
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    return pdir, py


@pytest.fixture()
def client(tmp_path, monkeypatch, fake_platform):
    from app.core import config, context
    from app.core.jobs import JobManager
    from app.core.settings_store import SettingsStore

    pdir, py = fake_platform
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(context, "jobs", JobManager(tmp_path / "data" / "jobs"))
    monkeypatch.setattr(context, "settings", SettingsStore(tmp_path / "data" / "settings"))
    monkeypatch.setenv("FAKE_ARGS", str(tmp_path / "args.jsonl"))
    from app.main import app

    with TestClient(app) as c:
        r = c.put("/api/services/ai-score/settings", headers=H,
                  json={"platform_dir": str(pdir), "platform_python": str(py), "aicdb_base_url": "http://aicdb.test/aicdb/",
                        "concurrency": 99})
        assert r.status_code == 200, r.text
        yield c
        for j in context.jobs.list():
            context.jobs.cancel(j.id, grace=1)


def _wait(client, run_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"{API}/runs/{run_id}").json()
        if not r["running"] and r["job"]["status"] != "running":
            return r
        time.sleep(0.1)
    raise AssertionError("run did not finish")


def _calls(tmp_path):
    p = tmp_path / "args.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def _no_token_anywhere(tmp_path, *texts):
    for t in texts:
        assert TOKEN not in t and TOKEN2 not in t
    for p in (tmp_path / "data").rglob("*"):
        if p.is_file() and p.name != "token":
            body = p.read_bytes()
            assert TOKEN.encode() not in body and TOKEN2.encode() not in body, p


def test_run_end_to_end_token_never_leaks(client, tmp_path, fake_platform):
    status = client.get(f"{API}/status").json()
    assert status["platform_dir"]["exists"] and status["python"]["found"] and status["token"] == {"saved": False, "preview": ""}
    assert status["concurrency"] == 32  # clamped
    r = client.post(f"{API}/runs", headers=H, json={"uuids": f"{U1}\n{U2}, {U3} junk {U1}", "token": f"Bearer {TOKEN}",
                                                     "scopes": "both"})
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["count"] == 3 and run["aicdb_base_url"] == "http://aicdb.test/aicdb"
    done = _wait(client, run["id"])
    assert done["job"]["status"] == "succeeded"
    assert [x["uuid"] for x in done["results"]] == [U1, U2, U3]
    assert all(x["status"] == "ok" for x in done["results"])
    assert done["counts"]["mismatch"] == 1 and done["counts"]["ok"] == 3
    assert done["rules"] == [{"rule_id": "rust", "label": "Rust is never scored", "kind": "removed", "n": 3,
                              "assessments": 3}]

    # the token reached the job ONLY through the environment, without "Bearer "
    call = _calls(tmp_path)[0]
    assert call["token"] == TOKEN
    assert TOKEN not in " ".join(call["argv"]) and call["cwd"] == str(fake_platform[0])
    inp = json.loads(Path(call["argv"][call["argv"].index("--input") + 1]).read_text())
    assert inp["uuids"] == [U1, U2, U3] and inp["concurrency"] == 32 and inp["angle_labels_mode"] == "platform"

    # ... and nowhere else: job display, audit, run files, API responses
    from app.core import context
    job = context.jobs.get(done["job"]["id"])
    detail = client.get(f"{API}/runs/{run['id']}/assessments/{U2}")
    assert detail.status_code == 200 and detail.json()["scopes"]["exterior"]["score"] == 88.0
    csv_text = client.get(f"{API}/runs/{run['id']}/export", params={"format": "csv"}).text
    json_text = client.get(f"{API}/runs/{run['id']}/export", params={"format": "json"}).text
    audit_text = (tmp_path / "data" / "audit" / "audit.jsonl").read_text()
    _no_token_anywhere(tmp_path, job.display, job.script, json.dumps(job.to_dict()), audit_text, r.text,
                       json.dumps(done), detail.text, csv_text, json_text, client.get(f"{API}/runs").text,
                       client.get(f"{API}/status").text, client.get("/api/jobs").text,
                       client.get(f"/api/jobs/{job.id}/log").text)
    events = [json.loads(line) for line in audit_text.splitlines()]
    run_ev = [e for e in events if e["kind"] == "ai-score" and e["action"] == "run"]
    assert run_ev and run_ev[0]["detail"] == {"count": 3, "scopes": "both"} and run_ev[0]["target"] == f"run {run['id']}"

    # export: one row per damage, fixed columns
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert tuple(rows[0]) == EXPORT_COLUMNS
    assert len(rows) == 1 + 3 * 2
    by = dict(zip(rows[0], rows[2]))
    assert by["status"] == "removed" and by["rule"] == "rust is never scored" and by["removed_by"] == "enrich"
    assert json.loads(json_text)["assessments"][0]["uuid"] == U1

    # search + delete
    from app.services.ai_score.router import search
    hits = search(U2[:13])
    assert hits and hits[0]["ref"] == f"run:{run['id']}:{U2}"
    assert client.get(f"{API}/runs/{run['id']}/assessments/{U4}").status_code == 404
    assert client.delete(f"{API}/runs/{run['id']}", headers=H).status_code == 200
    assert client.get(f"{API}/runs/{run['id']}").status_code == 404


def test_saved_token_flow(client, tmp_path):
    assert client.post(f"{API}/runs", headers=H, json={"uuids": U1}).status_code == 400  # no token at all
    r = client.post(f"{API}/token", headers=H, json={"token": f"  Bearer {TOKEN2}\n"})
    assert r.status_code == 200 and r.json() == {"saved": True, "preview": f"{TOKEN2[:4]}…{TOKEN2[-4:]}"}
    p = tmp_path / "data" / "ai_score" / "token"
    assert p.read_text() == TOKEN2
    if os.name != "nt":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert client.get(f"{API}/token").json()["saved"] is True
    run = client.post(f"{API}/runs", headers=H, json={"uuids": U2}).json()   # no token in the body -> saved one
    _wait(client, run["id"])
    assert _calls(tmp_path)[-1]["token"] == TOKEN2
    run = client.post(f"{API}/runs", headers=H, json={"uuids": U3, "token": TOKEN}).json()  # explicit wins
    _wait(client, run["id"])
    assert _calls(tmp_path)[-1]["token"] == TOKEN
    audit_text = (tmp_path / "data" / "audit" / "audit.jsonl").read_text()
    _no_token_anywhere(tmp_path, audit_text, client.get(f"{API}/status").text)
    assert client.delete(f"{API}/token", headers=H).json() == {"saved": False, "preview": ""}
    assert not p.exists()
    assert client.post(f"{API}/token", headers=H, json={"token": "a\nb"}).status_code == 400


def test_one_run_at_a_time(client):
    r1 = client.post(f"{API}/runs", headers=H, json={"uuids": US, "token": TOKEN})
    assert r1.status_code == 200
    r2 = client.post(f"{API}/runs", headers=H, json={"uuids": U1, "token": TOKEN})
    assert r2.status_code == 409
    assert client.delete(f"{API}/runs/{r1.json()['id']}", headers=H).status_code == 409  # still running
    run = client.get(f"{API}/runs/{r1.json()['id']}").json()
    assert run["running"] and run["results"][0]["status"] == "pending"
    client.post(f"/api/jobs/{run['job']['id']}/cancel", headers=H)
    done = _wait(client, run["id"])
    assert done["results"][0]["status"] == "error" and "cancelled" in done["results"][0]["error"]


def test_run_validation(client):
    bad = client.post(f"{API}/runs", headers=H, json={"uuids": "nope, 123", "token": TOKEN})
    assert bad.status_code == 400 and "nope" in bad.text
    many = "\n".join(f"{i:08x}-0000-4000-8000-000000000000" for i in range(MAX_UUIDS + 1))
    assert client.post(f"{API}/runs", headers=H, json={"uuids": many, "token": TOKEN}).status_code == 400
    assert client.post(f"{API}/runs", headers=H, json={"uuids": U1, "token": TOKEN, "scopes": "roof"}).status_code == 400
    assert client.post(f"{API}/uuids/check", headers=H, json={"text": f"{U1} {U1} x"}).json()["duplicates"] == 1
    assert client.get(f"{API}/runs/../../etc").status_code == 404
    assert client.get(f"{API}/runs/20250101-000000-abcdef").status_code == 404


def test_validation_errors_never_echo_the_token(client, tmp_path):
    """FastAPI's automatic 422 echoes the request body ("input"): these bodies carry the token, so they are validated
    by hand and answered with a 400 that names only the field."""
    long_tok = TOKEN + "x" * (token_store.MAX_LEN + 100)
    cases = [
        ("/runs", {"token": TOKEN, "scopes": "both"}),                 # uuids missing
        ("/runs", {"token": long_tok, "uuids": U1}),                    # token too long
        ("/runs", {"token": TOKEN, "uuids": 5}),                        # wrong type next to the token
        ("/runs", {"token": TOKEN, "uuids": U1, "scopes": ["x", TOKEN]}),
        ("/runs", TOKEN),                                               # not an object at all
        ("/runs", [TOKEN]),
        ("/token", {"token": long_tok}),
        ("/token", {"tok": TOKEN}),
        ("/token", TOKEN),
    ]
    for path, body in cases:
        r = client.post(f"{API}{path}", headers=H, json=body)
        assert r.status_code == 400, (path, body if body is not long_tok else "long", r.status_code)
        assert TOKEN not in r.text, (path, r.text[:200])
    r = client.post(f"{API}/runs", headers=H, json={"token": TOKEN, "scopes": "both"})
    assert "no valid assessment uuids" in r.text
    _no_token_anywhere(tmp_path, (tmp_path / "data" / "audit" / "audit.jsonl").read_text()
                       if (tmp_path / "data" / "audit" / "audit.jsonl").exists() else "")


def _runner_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("eu_ai_score_runner_under_test", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runner_dedup_cluster_explanation_offline():
    rn = _runner_module()
    preds = [{"prediction_id": 1, "damage_type": "dent", "bounding_box": [0, 0, 100, 100]}] + [
        {"prediction_id": i + 2, "damage_type": "scratch", "bounding_box": [20 * (i + 1), 0, 20 * (i + 1) + 100, 100]}
        for i in range(5)]
    clusters = rn.dedup_clusters(preds, rn._iou, 0.6)
    assert all(id(q) in clusters for q in preds) and len(clusters[id(preds[0])]["members"]) == 6
    surv = {id(preds[0])}
    rid, rule, _ = rn.explain_dedup(preds[1], surv, clusters[id(preds[1])], 0.6)
    assert rid == "enrich_dedup" and rule.startswith("overlapping duplicate of dent (prediction 1) — IoU 0.67 ≥ 0.6")
    rid, rule, _ = rn.explain_dedup(preds[5], surv, clusters[id(preds[5])], 0.6)
    assert "in an overlap cluster of 6 kept as dent (prediction 1)" in rule and "chain via prediction 5" in rule
    assert "only 0.00" in rule
    assert rn.explain_dedup(preds[1], surv, None, 0.6)[0] == "enrich_dedup"


def test_runner_identity_tag_and_compact_offline():
    rn = _runner_module()
    a = {"prediction_id": None, "damage_type": "scratch", "bounding_box": [1, 1, 5, 5], "score": 0.3}
    b = {**a, "score": 0.95}
    raw = {"images": [{"image_id": 7, "damage_predictions": [a, b]}]}
    tagged = rn.tag_damages(raw)
    keys = [k for k, _i, _p in rn.keyed(tagged)]
    assert len(set(keys)) == 2 and rn.TAG not in a                          # input untouched
    survivor = {"images": [{"image_id": 7, "damage_predictions": [tagged["images"][0]["damage_predictions"][1]]}]}
    assert [k for k, _i, _p in rn.keyed(survivor)] == [keys[1]]             # follows the object, not the position
    assert rn.signatures(survivor) == rn.signatures({"images": [{"image_id": 7, "damage_predictions": [b]}]})

    full = {"uuid": U1, "status": "ok", "scopes": {"exterior": {
        "score": 90, "condition": "Excellent", "counts": {"detected": 6, "removed": 6},
        "rules": {"broken_fp": 6}, "upstream_rules": {"aicdb_excluded": 10}}}}
    c = rn.compact(full)
    assert c["top_rule"] == rn.RULES["broken_fp"] and set(c["rules"]) == {"broken_fp"}
    assert c["upstream"]["aicdb_excluded"]["n"] == 10


def test_token_store_helpers():
    assert token_store.clean(" bearer abc ") == "abc" and token_store.clean("Bearer\tx") == "Bearer\tx"
    assert token_store.preview("short") == "••••" and token_store.preview("") == ""


# ---- the REAL runner against the REAL platform code (offline, fixture mode) ----------------------------------
needs_platform = pytest.mark.skipif(not PLATFORM_PY.is_file() or not (PLATFORM_DIR / "services" / "pipeline.py").is_file(),
                                    reason=f"platform venv not found at {PLATFORM_PY} (set EU_TEST_PLATFORM_DIR)")


def _rect(x1, y1, x2, y2):
    return [[x1, y1, x2, y1, x2, y2, x1, y2]]  # one flat ring, the AICDB polygon shape


def _part(pid, car_part, sub_part, box):
    return {"prediction_id": pid, "score": 0.95, "bounding_box": list(box), "polygon": _rect(*box),
            "car_part": car_part, "sub_part": sub_part}


def _dmg(pid, dtype, box, subtype=None):
    return {"prediction_id": pid, "damage_type": dtype, "damage_subtype": subtype, "score": 0.9,
            "bounding_box": list(box), "polygon": _rect(*box), "nested_subpart": None}


def _ipart(pid, sub_part, box):
    return {"prediction_id": pid, "score": 0.95, "bounding_box": list(box), "polygon": _rect(*box),
            "interior_part": "seat", "sub_part": sub_part}


def synthetic_fixture() -> dict:
    """A synthetic tag-analysis payload (no real assessment data) built so the real platform rules fire:
    exterior d1 dent on the door's best view -> kept · d9 2nd door damage -> suppressed · d2 rust · d3 overlapping
    duplicate of d1 · d4 chip on the mirror (no sheet row) · d5 on no part (no area) · d6 door on a smaller view ·
    d7 rear number plate on a 'Rear Passenger side' image (angle) · d8 broken on the roof · fp99 AICDB-rejected;
    interior i11 stain kept · i12 nested in i11 · i13 on no part (unassigned, kept) · i14 seat on a worse view."""
    exterior = [
        {"image_id": 101, "image_name": "ext_front_left.jpg", "width": 1000, "height": 1000,
         "car_parts_predictions": [_part(1001, "door", "left_front_door", (0, 0, 400, 300)),
                                   _part(1002, "mirror", "left_mirror", (420, 0, 520, 80)),
                                   _part(1003, "bumper", "front_bumper", (550, 0, 800, 300))],
         "damage_predictions": [_dmg(1, "dent", (50, 50, 150, 150)), _dmg(2, "rust", (200, 50, 260, 110)),
                                _dmg(3, "scratch", (52, 52, 150, 150)), _dmg(4, "chip", (440, 10, 480, 50)),
                                _dmg(5, "scratch", (850, 850, 900, 900)), _dmg(9, "scratch", (300, 200, 380, 280))],
         "rejected_false_positives": [{"original": _dmg(99, "scratch", (10, 10, 30, 30))}]},
        {"image_id": 102, "image_name": "ext_left_side.jpg", "width": 1000, "height": 1000,
         "car_parts_predictions": [_part(1011, "door", "left_front_door", (0, 0, 200, 200))],
         "damage_predictions": [_dmg(6, "scratch", (20, 20, 80, 80))]},
        {"image_id": 103, "image_name": "ext_rear_angle.jpg", "width": 1000, "height": 1000,
         "car_parts_predictions": [_part(1021, "number_plate", "rear_number_plate", (100, 100, 400, 200)),
                                   _part(1022, "roof", "roof", (500, 0, 900, 150))],
         "damage_predictions": [_dmg(7, "broken", (150, 120, 250, 180)), _dmg(8, "broken", (600, 20, 700, 100))]},
    ]
    interior = [
        {"image_id": 201, "image_name": "int_front_seat.jpg", "width": 1000, "height": 1000, "car_parts_predictions": [],
         "interior_parts_predictions": [_ipart(2001, "left_front_seat", (0, 0, 600, 600))],
         "damage_predictions": [_dmg(11, "interior_damage", (100, 100, 300, 300), "interior_stains"),
                                _dmg(12, "interior_damage", (150, 150, 200, 200), "interior_stains"),
                                _dmg(13, "scratch", (800, 800, 900, 900))]},
        {"image_id": 202, "image_name": "int_rear_view.jpg", "width": 1000, "height": 1000, "car_parts_predictions": [],
         "interior_parts_predictions": [_ipart(2011, "left_front_seat", (0, 0, 200, 200))],
         "damage_predictions": [_dmg(14, "torn", (20, 20, 60, 60))]},
    ]
    # a transitive dedup chain: dent, then scratches shifted by 20 px — each neighbour pair IoU 0.67, the far ones
    # far below the threshold; the platform keeps only the dent
    chain_image = {"image_id": 301, "image_name": "chain.jpg", "width": 1000, "height": 1000,
                   "car_parts_predictions": [_part(3001, "door", "left_front_door", (0, 0, 600, 300))],
                   "damage_predictions": [_dmg(1, "dent", (0, 0, 100, 100))]
                   + [_dmg(i + 2, "scratch", (20 * (i + 1), 0, 20 * (i + 1) + 100, 100)) for i in range(5)]}
    # two identical-looking damages without a prediction id: the platform keeps the higher score (the 2nd one)
    twin_lo = {**_dmg(None, "scratch", (50, 50, 150, 150)), "score": 0.30}
    twin_hi = {**_dmg(None, "scratch", (50, 50, 150, 150)), "score": 0.95}
    twin_image = {"image_id": 401, "image_name": "twin.jpg", "width": 1000, "height": 1000,
                  "car_parts_predictions": [_part(4001, "door", "left_front_door", (0, 0, 400, 300))],
                  "damage_predictions": [twin_lo, twin_hi]}
    # one code removal (rust) next to a long AICDB-side list: the top rule must be the code rule
    upstream_image = {"image_id": 501, "image_name": "up.jpg", "width": 1000, "height": 1000,
                      "car_parts_predictions": [_part(5001, "door", "left_front_door", (0, 0, 400, 300))],
                      "damage_predictions": [_dmg(1, "rust", (50, 50, 150, 150))],
                      "rejected_false_positives": [{"original": _dmg(90 + i, "scratch", (10 * i, 10, 10 * i + 5, 15))}
                                                   for i in range(5)],
                      "excluded_damage_predictions": [_dmg(80 + i, "broken", (10 * i, 20, 10 * i + 5, 25))
                                                      for i in range(4)]}
    return {
        U1: {"by_tag": {"exterior": exterior, "interior": interior},
             "angle_labels": {"ext_rear_angle.jpg": "Rear Passenger side",
                              "int_front_seat.jpg": "Front Seat (Passenger side)"}},
        U2: {"error": "401"}, U3: {"error": "refused"}, U4: {"by_tag": {"exterior": [], "interior": []}},
        U5: {"error": "echo_token"}, U_SLOW: {"error": "sleep", "seconds": 60},
        U_CHAIN: {"by_tag": {"exterior": [chain_image]}},
        U_TWIN: {"by_tag": {"exterior": [twin_image]}},
        U_UP: {"by_tag": {"exterior": [upstream_image]}},
    }


def _platform_status() -> str:
    try:
        return subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--ignored"], cwd=PLATFORM_DIR,
                              capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _real_cmd(tmp_path, uuids, *, scopes="both", timeout_s=60, wrapper=None, concurrency=4):
    (tmp_path / "fixture.json").write_text(json.dumps(synthetic_fixture()))
    inp = tmp_path / "input.json"
    inp.write_text(json.dumps({"uuids": uuids, "scopes": scopes, "aicdb_base_url": "http://aicdb.invalid/aicdb",
                               "concurrency": concurrency, "timeout_s": timeout_s, "angle_labels_mode": "platform",
                               "platform_dir": str(PLATFORM_DIR)}))
    out = tmp_path / "out"
    script = [str(wrapper)] if wrapper else [str(RUNNER)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AU_", "AICDB", "MONGO"))}
    env.update(EU_AICDB_TOKEN=f"Bearer {TOKEN}", PYTHONIOENCODING="utf-8")
    cmd = [str(PLATFORM_PY), "-u", *script, "--input", str(inp), "--out", str(out),
           "--fixture-file", str(tmp_path / "fixture.json"), "--no-dotenv"]
    return cmd, env, out


def _run_real(tmp_path, uuids, **kw):
    cmd, env, out = _real_cmd(tmp_path, uuids, **kw)
    p = subprocess.run(cmd, cwd=PLATFORM_DIR, env=env, capture_output=True, text=True, timeout=180)
    results = {}
    for line in p.stdout.splitlines():
        if line.startswith("AI_SCORE_RESULT "):
            r = json.loads(line[16:])
            results[r["uuid"]] = r
    return p, results, out


@needs_platform
def test_real_runner_explains_every_removal(tmp_path):
    before = _platform_status()
    p, results, out = _run_real(tmp_path, [U1, U2, U3, U4, U5])
    assert p.returncode == 0, p.stdout + p.stderr
    assert "AI_SCORE_DONE" in p.stdout and "PLATFORM_IMPORT_ERROR" not in p.stdout
    # the token: never printed, never written — even when an error message carries it
    for text in (p.stdout, p.stderr, *[f.read_text() for f in out.glob("*.json")]):
        assert TOKEN not in text
    assert results[U5]["status"] == "error" and "••••" in results[U5]["error"]
    assert results[U2]["error"] == "token rejected by AICDB (expired?)"
    assert results[U3]["error"] == "AICDB not reachable at http://aicdb.invalid/aicdb"
    assert results[U4]["status"] == "error" and "No exterior or interior images" in results[U4]["error"]

    r = results[U1]
    assert r["status"] == "ok" and r["attribution_mismatch"] is False and r["drift"] is False
    full = json.loads((out / f"{U1}.json").read_text())
    assert full["attribution_mismatch"] is False
    ext, intr = full["scopes"]["exterior"], full["scopes"]["interior"]
    # the instrumented kept set equals pipeline.resolve_ai_model_damages (the runner's own guard compared them)
    assert ext["attribution_mismatch"] is False and ext["mismatch_detail"] is None
    for s in (ext, intr):
        for d in s["damages"]:
            if d["status"] in ("removed", "upstream", "suppressed"):
                assert d["step"] and d["rule"] and d["rule_id"], d
                assert "unclassified" not in d["rule_id"], d
    rule = {(d["scope"], d["prediction_id"]): d for s in (ext, intr) for d in s["damages"]}
    expect = {("exterior", 1): ("kept", None), ("exterior", 9): ("suppressed", "suppressed"),
              ("exterior", 2): ("removed", "rust"), ("exterior", 3): ("removed", "enrich_dedup"),
              ("exterior", 4): ("removed", "sheet"), ("exterior", 5): ("removed", "no_area"),
              ("exterior", 6): ("removed", "not_best_view"), ("exterior", 7): ("removed", "angle"),
              ("exterior", 8): ("removed", "roof_broken"), ("exterior", 99): ("upstream", "aicdb_rejected"),
              ("interior", 11): ("kept", None), ("interior", 12): ("removed", "interior_nested"),
              ("interior", 13): ("kept", None), ("interior", 14): ("removed", "interior_not_best_view")}
    for k, (st, rid) in expect.items():
        assert (rule[k]["status"], rule[k]["rule_id"]) == (st, rid), (k, rule[k])
    assert "Rear Passenger side" in rule[("exterior", 7)]["rule"]
    assert "ext_front_left.jpg" in rule[("exterior", 6)]["rule"]
    assert "unassigned" in rule[("interior", 13)]["note"]
    assert rule[("exterior", 1)]["deduction"] > 0
    assert ext["counts"] == {"detected": 9, "kept": 1, "removed": 7, "suppressed": 1, "upstream": 1, "deducting": 1}
    assert [f["count"] for f in ext["funnel"]][:6] == [9, 7, 7, 3, 3, 2]
    # the would-be endpoint answer (never executed)
    ep = full["endpoint"]
    assert ep["exterior_model_score"] == ext["score"] and ep["interior_model_score"] == intr["score"]
    assert set(ep["outcomes"]) == {"exterior", "interior"} and ep["would"]
    # read-only: nothing in the platform folder changed (no data dirs, no files)
    assert _platform_status() == before


@needs_platform
def test_real_runner_single_scope_and_mismatch_guard(tmp_path):
    p, results, out = _run_real(tmp_path, [U1], scopes="exterior")
    assert p.returncode == 0, p.stderr
    full = json.loads((out / f"{U1}.json").read_text())
    assert list(full["scopes"]) == ["exterior"] and full["endpoint"]["action"] == "skipped"
    assert full["endpoint"]["reason"] == "single_scope_run"

    # a platform whose resolve_ai_model_damages keeps something else -> attribution_mismatch, never silent
    wrapper = tmp_path / "wrap.py"
    wrapper.write_text(f"""import sys
sys.path.insert(0, {str(RUNNER.parent)!r})
import runner
_orig = runner.load_platform
def load_platform(*a, **k):
    m = _orig(*a, **k)
    real = m["pl"].resolve_ai_model_damages
    def changed(*a, **k):
        r = real(*a, **k)
        return {{**r, "images": [{{**im, "damage_predictions": []}} for im in r["images"]]}}
    m["pl"].resolve_ai_model_damages = changed
    return m
runner.load_platform = load_platform
sys.exit(runner.main())
""")
    (tmp_path / "w").mkdir()
    p, results, out = _run_real(tmp_path / "w", [U1], wrapper=wrapper)
    assert p.returncode == 0, p.stderr
    assert results[U1]["attribution_mismatch"] is True
    full = json.loads((out / f"{U1}.json").read_text())
    assert full["scopes"]["exterior"]["mismatch_detail"]["only_explainer"]


@needs_platform
def test_real_runner_timeout_does_not_block(tmp_path):
    t0 = time.time()
    p, results, _out = _run_real(tmp_path, [U_SLOW, U2], timeout_s=5)
    assert p.returncode == 0, p.stderr
    assert time.time() - t0 < 40
    assert results[U_SLOW]["status"] == "timeout" and "timeout" in results[U_SLOW]["error"]
    assert results[U2]["status"] == "error"
    assert '"timeout": 1' in p.stdout


@needs_platform
def test_real_runner_timeout_frees_the_slot(tmp_path):
    """concurrency 1: the stuck assessment (sleeps 60 s) must not hold the only slot — the queued ones start as soon
    as it times out, and the run ends without waiting for the stuck thread."""
    t0 = time.time()
    p, results, _out = _run_real(tmp_path, [U_SLOW, U2, U1], timeout_s=5, concurrency=1)
    elapsed = time.time() - t0
    assert p.returncode == 0, p.stderr
    assert elapsed < 30, elapsed
    assert results[U_SLOW]["status"] == "timeout"
    assert results[U2]["error"] == "token rejected by AICDB (expired?)"
    assert results[U1]["status"] == "ok"
    assert "AI_SCORE_DONE" in p.stdout and '"timeout": 1' in p.stdout and "abandoned" in p.stdout


@needs_platform
def test_real_runner_dedup_chain_twins_and_upstream(tmp_path):
    p, results, out = _run_real(tmp_path, [U_CHAIN, U_TWIN, U_UP], scopes="exterior")
    assert p.returncode == 0, p.stdout + p.stderr
    import re
    for u in (U_CHAIN, U_TWIN, U_UP):
        assert results[u]["status"] == "ok" and results[u]["attribution_mismatch"] is False, results[u]

    # [1] a transitive chain: every member names the cluster's kept dent; no IoU below the threshold claimed as >=
    ext = json.loads((out / f"{U_CHAIN}.json").read_text())["scopes"]["exterior"]
    by = {d["prediction_id"]: d for d in ext["damages"]}
    assert by[1]["status"] == "kept"
    for pid in range(2, 7):
        d = by[pid]
        assert (d["status"], d["rule_id"]) == ("removed", "enrich_dedup"), d
        assert "prediction 1" in d["rule"], d
        assert not re.search(r"IoU 0\.[0-5]\d ≥", d["rule"]), d["rule"]
    assert "overlapping duplicate of dent" in by[2]["rule"]
    assert "chain via prediction" in by[4]["rule"] and "only" in by[4]["rule"]

    # [2] identical-looking twins without a prediction id: the survivor is the 0.95 one, the 0.30 one is removed
    ext = json.loads((out / f"{U_TWIN}.json").read_text())["scopes"]["exterior"]
    by = {d["score"]: d for d in ext["damages"]}
    assert by[0.95]["status"] in ("kept", "suppressed"), by[0.95]
    assert (by[0.3]["status"], by[0.3]["rule_id"]) == ("removed", "enrich_dedup"), by[0.3]
    assert "unclassified" not in json.dumps(ext["damages"])

    # [3] AICDB-side lists are counted apart and never become the top removal rule
    r = results[U_UP]
    assert r["top_rule"] == "Rust is never scored"
    assert set(r["rules"]) == {"rust"}
    assert r["upstream"] == {"aicdb_rejected": {"label": "Rejected upstream (AICDB false-positive list)", "n": 5},
                             "aicdb_excluded": {"label": "Excluded upstream (AICDB excluded predictions)", "n": 4}}
    assert r["exterior"]["detected"] == 1 and r["exterior"]["removed"] == 1


@needs_platform
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/<pid>/environ is Linux-only")
def test_real_runner_scrubs_token_from_proc_environ(tmp_path):
    cmd, env, _out = _real_cmd(tmp_path, [U_SLOW], timeout_s=30)
    proc = subprocess.Popen(cmd, cwd=PLATFORM_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True)
    try:
        deadline = time.time() + 60
        line = ""
        while time.time() < deadline and not line.startswith("Explaining"):
            line = proc.stdout.readline()
            if not line:
                break
        assert line.startswith("Explaining"), line
        environ = Path(f"/proc/{proc.pid}/environ").read_bytes()
        assert TOKEN.encode() not in environ
        assert not any(e.startswith(b"EU_AICDB_TOKEN=") and len(e) > len(b"EU_AICDB_TOKEN=")
                       for e in environ.split(b"\0"))
    finally:
        proc.kill()
        proc.wait(timeout=10)


@needs_platform
def test_real_runner_needs_a_token_outside_fixture_mode(tmp_path):
    inp = tmp_path / "input.json"
    inp.write_text(json.dumps({"uuids": [U1], "aicdb_base_url": "http://aicdb.invalid/aicdb",
                               "platform_dir": str(PLATFORM_DIR)}))
    env = {k: v for k, v in os.environ.items() if k != "EU_AICDB_TOKEN"}
    p = subprocess.run([str(PLATFORM_PY), str(RUNNER), "--input", str(inp), "--out", str(tmp_path / "o")],
                       cwd=PLATFORM_DIR, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "AI_SCORE_FATAL no AICDB token" in p.stdout


def test_runner_imports_nothing_from_the_app():
    src = RUNNER.read_text(encoding="utf-8")
    assert "from app" not in src and "import app" not in src


def test_image_presign_base_url_settings_and_run_input(client, tmp_path):
    from app.services.ai_score.settings import DEFAULT_AICDB_BASE_URL
    st = client.get(f"{API}/status").json()
    assert st["aicdb_base_url"] == "http://aicdb.test/aicdb"
    assert st["image_aicdb_base_url"] == DEFAULT_AICDB_BASE_URL

    r = client.post(f"{API}/runs", headers=H, json={"uuids": U1, "token": TOKEN, "load_images": True})
    assert r.status_code == 200, r.text
    _wait(client, r.json()["id"])
    call = _calls(tmp_path)[-1]
    inp = json.loads(Path(call["argv"][call["argv"].index("--input") + 1]).read_text())
    assert inp["aicdb_base_url"] == "http://aicdb.test/aicdb"
    assert inp["image_aicdb_base_url"] == DEFAULT_AICDB_BASE_URL

    cur_settings = client.get("/api/services/ai-score/settings").json()
    # trailing /imagesdata/ is normalized so presign never doubles the path
    client.put("/api/services/ai-score/settings", headers=H,
               json={**cur_settings, "image_aicdb_base_url": "https://aicdb.carscan.ai/aicdb/imagesdata/"})
    assert client.get(f"{API}/status").json()["image_aicdb_base_url"] == "https://aicdb.carscan.ai/aicdb"

    # empty image_aicdb_base_url falls back to aicdb_base_url
    client.put("/api/services/ai-score/settings", headers=H, json={**cur_settings, "image_aicdb_base_url": ""})
    assert client.get(f"{API}/status").json()["image_aicdb_base_url"] == "http://aicdb.test/aicdb"

    # invalid scheme rejected only when load_images is on
    client.put("/api/services/ai-score/settings", headers=H, json={**cur_settings, "image_aicdb_base_url": "ftp://bad"})
    assert client.post(f"{API}/runs", headers=H, json={"uuids": U1, "token": TOKEN, "load_images": True}).status_code == 400
    r2 = client.post(f"{API}/runs", headers=H, json={"uuids": U1, "token": TOKEN, "load_images": False})
    assert r2.status_code == 200
    _wait(client, r2.json()["id"])


def test_runner_image_loader_uses_presign_base_url(tmp_path, monkeypatch):
    import types
    rn = _runner_module()
    monkeypatch.setenv("AICDB_BASE_URL", "http://127.0.0.1:8000/aicdb")
    seen = {}

    def _presign_base():
        return "http://127.0.0.1:8000/aicdb/imagesdata"

    dl = types.SimpleNamespace(
        DownloadError=RuntimeError,
        _presign_base=_presign_base,
        _auth_header=lambda t: f"Bearer {t}",
    )

    def _presign_url(session, image_id, auth, *, token_source=""):
        seen["url"] = f"{dl._presign_base()}/{image_id}/presign_url"
        seen["auth"] = auth
        seen["token_source"] = token_source
        return None

    dl._presign_url = _presign_url
    loader = rn.ImageLoader({"downloader": dl}, TOKEN, tmp_path / "out", {
        "aicdb_base_url": "http://127.0.0.1:8000/aicdb",
        "image_aicdb_base_url": "https://aicdb.carscan.ai/aicdb",
    })
    loader._tls.session = object()
    url, err = loader.presign(21047894)
    loader.close()
    assert url is None and err == "presign: no url"
    assert seen == {
        "url": "https://aicdb.carscan.ai/aicdb/imagesdata/21047894/presign_url",
        "auth": f"Bearer {TOKEN}",
        "token_source": TOKEN,
    }
    assert os.environ["AICDB_BASE_URL"] == "http://127.0.0.1:8000/aicdb"


def test_runner_image_loader_accepts_bare_image_content_types(tmp_path):
    import types
    rn = _runner_module()
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    class _Resp:
        def __init__(self, ctype):
            self.headers = {"Content-Type": ctype}

        def iter_content(self, chunk_size=65536):
            yield png_bytes

        def close(self):
            pass

    dl = types.SimpleNamespace(
        DownloadError=RuntimeError,
        _auth_header=lambda t: f"Bearer {t}",
        _presign_url=lambda session, image_id, auth, *, token_source="": f"https://s3.invalid/{image_id}",
        open_image_stream=lambda url: _Resp("png"),
    )
    loader = rn.ImageLoader({"downloader": dl}, TOKEN, tmp_path / "out", {"image_workers": 1})
    loader._tls.session = object()
    res = loader.one("11111111-2222-4333-8444-555555555555", "21047894", 21047894)
    loader.close()
    assert res["download_error"] is None
    assert res["file"] == "images/11111111-2222-4333-8444-555555555555/21047894.png"
