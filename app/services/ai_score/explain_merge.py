"""Merges the rule explainer's answer (explain/<uuid>.json, written by runner.py) into the score API's answer.

The API answer stays the source of truth for what was kept (and stored). The explainer adds, per damage, WHY:
the step and rule that removed it (with detail), or 'kept but not deducted'. A damage is matched by image name +
bounding box (both are AICDB pixel boxes). When the two disagree (API kept it, explainer says removed, or the
reverse) the damage is flagged `disagree` — the explainer mirrors the platform code, so a disagreement means the
platform changed or the inputs differed (e.g. car angles).
"""

from __future__ import annotations

SCOPES = ("exterior", "interior")
RULE_FIELDS = ("removed_by", "step", "rule_id", "rule", "detail", "note", "broken_fp_p")


def _box(b):
    if isinstance(b, (list, tuple)) and len(b) >= 4:
        try:
            return [float(v) for v in b[:4]]
        except (TypeError, ValueError):
            return None
    return None


def _same(a, b, tol: float = 2.0) -> bool:
    a, b = _box(a), _box(b)
    return bool(a and b) and all(abs(x - y) <= tol for x, y in zip(a, b))


def _ex_box(rec: dict):
    return rec.get("bounding_box") or rec.get("bbox")


def _kept(status) -> bool:
    return status in ("kept", "suppressed")


def rule_list(scope: dict) -> list[dict]:
    """[{rule, kind: removed|suppressed|upstream, n}] — grouped by the rule text the explainer wrote."""
    out: dict = {}
    for d in scope.get("damages") or []:
        st = d.get("status")
        if st in ("removed", "suppressed", "upstream"):
            label = d.get("rule") or d.get("removed_by") or d.get("step_label") or "unclassified"
            k = (label, st)
            out[k] = out.get(k, 0) + 1
    order = {"removed": 0, "suppressed": 1, "upstream": 2}
    return [{"rule": r, "kind": st, "n": n} for (r, st), n in sorted(out.items(), key=lambda kv: (order[kv[0][1]], -kv[1]))]


def summary(explain: dict | None) -> dict | None:
    """Compact per-assessment explain info for the results table."""
    if not explain:
        return None
    if explain.get("status") != "ok":
        return {"status": explain.get("status") or "error", "error": explain.get("error")}
    removed, top, scopes = 0, {}, {}
    for s in SCOPES:
        sc = (explain.get("scopes") or {}).get(s) or {}
        if not sc or sc.get("missing_images"):
            continue
        rules = rule_list(sc)
        for r in rules:
            if r["kind"] == "removed":
                removed += r["n"]
                top[r["rule"]] = top.get(r["rule"], 0) + r["n"]
        # per-scope data for the run overview: funnel counts + which rules hit this assessment
        scopes[s] = {"funnel": [{"label": f.get("label"), "count": f.get("count", 0)} for f in sc.get("funnel") or []],
                     "rules": rules, "score": sc.get("score")}
    return {"status": "ok", "removed": removed, "mismatch": bool(explain.get("attribution_mismatch")),
            "top_rule": max(top.items(), key=lambda kv: kv[1])[0] if top else None, "scopes": scopes}


def merge(detail: dict, explain: dict | None, explain_state: str) -> dict:
    """Returns `detail` with, per scope, `explain` (funnel, rules, …) and `all_damages` (every detection with its
    status and rule), and the viewer image entries' damages carrying the rule fields."""
    detail["explain_state"] = explain_state          # off | running | done | error | missing
    ok = bool(explain) and explain.get("status") == "ok"
    if explain and not ok:
        detail["explain_error"] = explain.get("error")
    for s, sc in (detail.get("scopes") or {}).items():
        ex = ((explain or {}).get("scopes") or {}).get(s) if ok else None
        ex_by_image: dict = {}
        if ex:
            for rec in ex.get("damages") or []:
                ex_by_image.setdefault(rec.get("image_name"), []).append(rec)
            sc["explain"] = {
                "score": ex.get("score"), "condition": ex.get("condition"), "funnel": ex.get("funnel") or [],
                "rules": rule_list(ex), "broken_fp": ex.get("broken_fp"),
                "attribution_mismatch": ex.get("attribution_mismatch"), "mismatch_detail": ex.get("mismatch_detail"),
                "score_differs": ex.get("score") is not None and sc.get("score") is not None
                and abs(float(ex["score"]) - float(sc["score"])) > 0.05,
            }

        def find(image_name, box, used: set):
            for rec in ex_by_image.get(image_name) or []:
                if id(rec) not in used and _same(_ex_box(rec), box):
                    used.add(id(rec))
                    return rec
            return None

        used: set = set()
        images = [im for im in sc.get("images") or [] if isinstance(im, dict) and isinstance(im.get("damages"), list)]
        all_damages = []
        if images:
            for im in images:
                for d in im["damages"]:
                    rec = find(im.get("image_name"), d.get("bounding_box"), used) if ex else None
                    if rec:
                        if rec.get("status") != "kept":          # removed / suppressed / upstream: say why
                            for f in RULE_FIELDS:
                                if rec.get(f) is not None:
                                    d[f] = rec[f]
                            d["removed_by"] = rec.get("removed_by") or rec.get("step_label") or d.get("removed_by")
                        d["explain_status"] = rec.get("status")
                        if d.get("severity") is None:
                            d["severity"] = rec.get("severity")
                        for f in ("area", "sub_area", "car_part", "sub_part"):
                            if not d.get(f) and rec.get(f):
                                d[f] = rec[f]
                        if d.get("status") == "removed" and rec.get("status") == "upstream":
                            d["status"] = "upstream"
                        if _kept(d.get("status")) != _kept(rec.get("status")) and rec.get("status") != "upstream":
                            d["disagree"] = (f"score API {'kept' if _kept(d.get('status')) else 'dropped'} it, the explainer "
                                             f"says {rec.get('status')}")
                            d["note"] = "⚠ " + d["disagree"] + (f" — {d['note']}" if d.get("note") else "")
                    all_damages.append({"image_name": im.get("image_name"), "image_id": im.get("image_id"), **d})
                im["counts"] = {st: sum(1 for d in im["damages"] if d.get("status") == st)
                                for st in ("kept", "suppressed", "removed", "upstream")}
        elif ex:
            api_by_image: dict = {}
            for d in sc.get("damages") or []:
                api_by_image.setdefault(d.get("image_name"), []).append(d)
            for rec in ex.get("damages") or []:
                row = {k: rec.get(k) for k in ("image_name", "image_id", "damage_type", "severity", "area", "sub_area",
                                               "car_part", "status", "deduction", *RULE_FIELDS)}
                row["bounding_box"] = _ex_box(rec)
                row["removed_by"] = rec.get("removed_by") or rec.get("step_label")
                api = next((a for a in api_by_image.get(rec.get("image_name")) or [] if _same(a.get("bounding_box"), row["bounding_box"])), None)
                if api:
                    row.update(car_angle=api.get("car_angle"), part_name=api.get("part_name"), severity=api.get("severity") or row["severity"])
                if _kept(rec.get("status")) != bool(api) and rec.get("status") != "upstream":
                    row["disagree"] = f"score API {'kept' if api else 'dropped'} it, the explainer says {rec.get('status')}"
                all_damages.append(row)
        else:
            all_damages = [{**d, "status": "suppressed" if d.get("suppressed") else "kept"} for d in sc.get("damages") or []]
        sc["all_damages"] = all_damages
        sc["disagreements"] = sum(1 for d in all_damages if d.get("disagree"))
    return detail
