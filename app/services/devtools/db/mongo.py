"""MongoDB through pymongo (imported lazily: the console answers 503 with an install hint when it is missing).

One short-lived client per request (closing it is how a run is cancelled), serverSelectionTimeoutMS=8000,
appname "everyday-utility", maxTimeMS on every command. Read operations only unless the request allowed writes;
drop_database / drop_collection are not offered at all.
"""

from __future__ import annotations

import json
import time

from . import runs
from .mongoshell import MAX_TIME_MS, READ_OPS, WRITE_OPS, MongoParseError, has_write_stage

SELECTION_TIMEOUT_MS = 8000
FLAT_DEPTH = 2
MAX_COLUMNS = 200


class MongoError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def require():
    try:
        import pymongo  # noqa: PLC0415
        return pymongo
    except ImportError as e:
        raise MongoError("pip install -r requirements.txt (pymongo missing)", 503) from e


def client(uri: str, timeout_ms: int):
    pymongo = require()
    return pymongo.MongoClient(uri, serverSelectionTimeoutMS=SELECTION_TIMEOUT_MS, connectTimeoutMS=SELECTION_TIMEOUT_MS,
                               socketTimeoutMS=timeout_ms + 10_000, appname="everyday-utility", maxPoolSize=4,
                               tz_aware=True, uuidRepresentation="standard")


def error_text(e: Exception) -> str:
    try:
        from pymongo.errors import OperationFailure, ServerSelectionTimeoutError  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        return str(e)
    if isinstance(e, ServerSelectionTimeoutError):
        return "could not reach the server within 8 s (server selection timeout) — check host, VPN and TLS options"
    if isinstance(e, OperationFailure):
        return f"{e.details.get('codeName') or 'error'}: {e.details.get('errmsg') or e}" if e.details else str(e)
    return f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- JSON / table conversion
def to_ejson(doc):
    from bson import json_util  # noqa: PLC0415
    return json.loads(json_util.dumps(doc, json_options=json_util.RELAXED_JSON_OPTIONS))


def _cell(v):
    """Relaxed EJSON value -> table cell (strings/numbers/bools/None; wrappers shown as their inner value)."""
    if isinstance(v, dict) and len(v) == 1:
        (k, inner), = v.items()
        if k in ("$oid", "$date", "$numberDecimal", "$numberLong") and not isinstance(inner, (dict, list)):
            return inner
        if k == "$date" and isinstance(inner, dict) and "$numberLong" in inner:
            return inner["$numberLong"]
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return v


def _is_wrapper(v) -> bool:
    return isinstance(v, dict) and len(v) == 1 and next(iter(v)).startswith("$")


def flatten(doc: dict, depth: int = FLAT_DEPTH, prefix: str = "") -> dict:
    out = {}
    for k, v in doc.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and v and not _is_wrapper(v) and depth > 1:
            out.update(flatten(v, depth - 1, key + "."))
        else:
            out[key] = _cell(v)
    return out


def table(docs: list) -> tuple[list[str], list[list]]:
    cols: dict[str, None] = {}
    flat = []
    for d in docs:
        f = flatten(d) if isinstance(d, dict) else {"value": _cell(d)}
        flat.append(f)
        for k in f:
            if len(cols) < MAX_COLUMNS:
                cols.setdefault(k, None)
    columns = list(cols)
    return columns, [[f.get(c) for c in columns] for f in flat]


# ---------------------------------------------------------------- running a request
def _coll(db, name):
    if not name:
        raise MongoError("pick a collection")
    return db[name]


def check_allowed(req: dict, allow_writes: bool) -> str:
    op = req.get("op")
    if op not in READ_OPS | WRITE_OPS | {"list_databases"}:
        raise MongoError(f"unsupported operation {op}")
    if op in WRITE_OPS and not allow_writes:
        raise MongoError(f"read-only: {op} needs “Allow writes”", 403)
    if op == "aggregate" and has_write_stage(req.get("pipeline")) and not allow_writes:
        raise MongoError("read-only: $out / $merge stages need “Allow writes”", 403)
    return "write" if op in WRITE_OPS or (op == "aggregate" and has_write_stage(req.get("pipeline"))) else "read"


def _max_ms(req: dict, timeout_s: int) -> int:
    """maxTimeMS for a run: a positive .maxTimeMS(n) from the query or the timeout setting, never above 600 s."""
    try:
        asked = int(req.get("max_time_ms") or 0)
    except (TypeError, ValueError):
        asked = 0
    return max(1, min(asked if asked > 0 else int(timeout_s) * 1000, MAX_TIME_MS))


def _find_kwargs(req, max_ms):
    kw = {"filter": req.get("filter") or {}, "max_time_ms": max_ms}
    if req.get("projection"):
        kw["projection"] = req["projection"]
    if req.get("sort"):
        kw["sort"] = list(req["sort"].items())
    if req.get("skip"):
        kw["skip"] = int(req["skip"])
    if req.get("hint"):
        kw["hint"] = req["hint"] if isinstance(req["hint"], str) else list(req["hint"].items())
    if req.get("collation"):
        kw["collation"] = req["collation"]
    return kw


def _pipeline(req, cap: int | None):
    pipe = list(req.get("pipeline") or [])
    if not all(isinstance(s, dict) for s in pipe):
        raise MongoError("a pipeline is a list of stage objects [{$match: …}, …]")
    if cap is not None and not has_write_stage(pipe):
        pipe.append({"$limit": cap})
    return pipe


def execute(uri: str, database: str, req: dict, *, allow_writes: bool, cap: int, timeout_s: int,
            request_id: str | None = None) -> dict:
    """Run one request; returns {columns, rows, docs, row_count, truncated, notice, statement_kind}."""
    check_allowed(req, allow_writes)
    op = req["op"]
    max_ms = _max_ms(req, timeout_s)
    t0 = time.monotonic()
    c = client(uri, max_ms)
    docs: list = []
    truncated = False
    notice = ""
    try:
        with runs.track(request_id) as handle:
            handle.set(c.close)
            if op == "list_databases":
                docs = [{"name": d["name"], "sizeOnDisk": d.get("sizeOnDisk"), "empty": d.get("empty")}
                        for d in c.list_databases()]
            else:
                if not database:
                    raise MongoError("pick a database (none in the URI or the connection's default)")
                db = c[database]
                if op == "list_collections":
                    docs = sorted(({"name": x["name"], "type": x.get("type"), "options": x.get("options") or {}}
                                   for x in db.list_collections(maxTimeMS=max_ms)), key=lambda d: d["name"])
                elif op == "list_indexes":
                    docs = list(_coll(db, req.get("collection")).list_indexes())
                elif op in ("find", "find_one"):
                    limit = 1 if op == "find_one" else max(0, int(req.get("limit") or 0))
                    if limit and limit <= cap:
                        fetch = limit           # the query's own limit fits under the cap: nothing is cut
                    else:
                        fetch = cap + 1         # one extra document tells us the result was cut at the cap
                    docs = list(_coll(db, req.get("collection")).find(**_find_kwargs(req, max_ms)).limit(fetch))
                    if len(docs) > cap:
                        docs, truncated = docs[:cap], True
                elif op == "aggregate":
                    opts = dict(req.get("options") or {})
                    pipe = _pipeline(req, cap + 1)
                    docs = list(_coll(db, req.get("collection")).aggregate(pipe, maxTimeMS=max_ms, **{k: v for k, v in opts.items() if k in ("allowDiskUse", "collation", "hint", "comment")}))
                    if len(docs) > cap:
                        docs, truncated = docs[:cap], True
                    if has_write_stage(pipe):
                        notice = "pipeline with $out / $merge ran (writes allowed)"
                elif op == "count_documents":
                    kw = {"maxTimeMS": max_ms}
                    if req.get("hint"):
                        kw["hint"] = req["hint"]
                    docs = [{"count": _coll(db, req.get("collection")).count_documents(req.get("filter") or {}, **kw)}]
                elif op == "estimated_document_count":
                    docs = [{"estimated_count": _coll(db, req.get("collection")).estimated_document_count(maxTimeMS=max_ms)}]
                elif op == "distinct":
                    vals = _coll(db, req.get("collection")).distinct(req["field"], req.get("filter") or {}, maxTimeMS=max_ms)
                    truncated = len(vals) > cap
                    docs = [{req["field"]: v} for v in vals[:cap]]
                else:
                    docs, notice = _write(_coll(db, req.get("collection")), req)
    except MongoError:
        raise
    except Exception as e:  # noqa: BLE001 - pymongo errors -> clean message
        if "handle" in locals() and handle.cancelled:
            raise MongoError("cancelled") from None
        raise MongoError(error_text(e)) from None
    finally:
        c.close()
    ej = [to_ejson(d) for d in docs]
    columns, rows = table(ej)
    return {"columns": columns, "rows": rows, "docs": ej, "row_count": len(ej), "truncated": truncated,
            "notice": notice, "statement_kind": op, "elapsed_ms": round((time.monotonic() - t0) * 1000)}


def _write(coll, req) -> tuple[list, str]:
    op = req["op"]
    opts = req.get("options") or {}
    if op == "insert_one":
        r = coll.insert_one(req["documents"][0])
        return [{"inserted_id": r.inserted_id}], "1 document inserted"
    if op == "insert_many":
        docs = req.get("documents") or []
        if not docs or not all(isinstance(d, dict) for d in docs):
            raise MongoError("insertMany needs a list of documents")
        r = coll.insert_many(docs)
        return [{"inserted_ids": r.inserted_ids}], f"{len(r.inserted_ids)} documents inserted"
    if op in ("update_one", "update_many"):
        upd = req.get("update")
        if isinstance(upd, dict) and upd and not all(k.startswith("$") for k in upd):
            raise MongoError("update documents use operators ($set, $inc, …) — use replaceOne to replace a document")
        r = getattr(coll, op)(req.get("filter") or {}, upd, upsert=bool(opts.get("upsert")))
        return [{"matched": r.matched_count, "modified": r.modified_count, "upserted_id": r.upserted_id}], \
            f"{r.modified_count} of {r.matched_count} matched documents modified"
    if op == "replace_one":
        r = coll.replace_one(req.get("filter") or {}, req.get("update"), upsert=bool(opts.get("upsert")))
        return [{"matched": r.matched_count, "modified": r.modified_count, "upserted_id": r.upserted_id}], \
            f"{r.modified_count} document replaced"
    if op in ("delete_one", "delete_many"):
        if op == "delete_many" and not req.get("filter"):
            raise MongoError("deleteMany({}) would delete every document — give a filter")
        r = getattr(coll, op)(req.get("filter") or {})
        return [{"deleted": r.deleted_count}], f"{r.deleted_count} documents deleted"
    if op == "create_index":
        name = coll.create_index(list((req.get("keys") or {}).items()), **opts)
        return [{"index": name}], f"index {name} created"
    if op == "drop_index":
        idx = req["index"]
        coll.drop_index(idx if isinstance(idx, str) else list(idx.items()))
        return [{"dropped": idx}], "index dropped"
    raise MongoError(f"unsupported write {op}")


# ---------------------------------------------------------------- export cursor
def export_cursor(uri: str, database: str, req: dict, *, allow_writes: bool, max_rows: int, timeout_s: int):
    """(client, iterator of documents). The first batch is fetched here so errors surface before streaming."""
    kind = check_allowed(req, allow_writes)
    if kind == "write" or req["op"] not in ("find", "aggregate", "distinct", "list_collections", "list_indexes"):
        raise MongoError("export runs find, aggregate or distinct queries")
    if not database:
        raise MongoError("pick a database")
    max_ms = _max_ms(req, timeout_s)
    c = client(uri, max_ms)
    try:
        coll = _coll(c[database], req.get("collection")) if req["op"] not in ("list_collections",) else None
        if req["op"] == "find":
            limit = int(req.get("limit") or 0)
            cur = coll.find(**_find_kwargs(req, max_ms)).batch_size(1000).limit(min(limit, max_rows) if limit else max_rows)
        elif req["op"] == "aggregate":
            cur = coll.aggregate(_pipeline(req, max_rows), maxTimeMS=max_ms, batchSize=1000, allowDiskUse=True)
        elif req["op"] == "distinct":
            cur = iter([{req["field"]: v} for v in coll.distinct(req["field"], req.get("filter") or {}, maxTimeMS=max_ms)[:max_rows]])
        elif req["op"] == "list_indexes":
            cur = iter(list(coll.list_indexes()))
        else:
            cur = iter(list(c[database].list_collections()))
        it = iter(cur)
        first = next(it, None)
    except MongoError:
        c.close()
        raise
    except Exception as e:  # noqa: BLE001
        c.close()
        raise MongoError(error_text(e)) from None

    def docs():
        if first is not None:
            yield first
            yield from it
    return c, docs()


# ---------------------------------------------------------------- explain
def _walk(node, out, depth=0):
    if not isinstance(node, dict):
        return
    stage = node.get("stage")
    if stage:
        out.append({"depth": depth, "stage": stage, "index": node.get("indexName"),
                    "keys": node.get("keyPattern"), "direction": node.get("direction")})
        depth += 1
    for k in ("inputStage", "queryPlan", "winningPlan"):
        if isinstance(node.get(k), dict):
            _walk(node[k], out, depth)
    for child in node.get("inputStages") or []:
        _walk(child, out, depth)
    for shard in node.get("shards") or []:
        _walk(shard.get("winningPlan") or shard, out, depth)


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def summarize_explain(raw: dict) -> dict:
    planner = _find_key(raw, "queryPlanner") or {}
    stats = _find_key(raw, "executionStats") or {}
    stages: list = []
    _walk(planner.get("winningPlan") or {}, stages)
    indexes = sorted({s["index"] for s in stages if s.get("index")})
    agg_stages = [next(iter(s)) for s in raw.get("stages", []) if isinstance(s, dict) and s] if isinstance(raw.get("stages"), list) else []
    return {
        "stages": stages, "indexes": indexes, "collscan": any(s["stage"] == "COLLSCAN" for s in stages),
        "n_returned": stats.get("nReturned"), "keys_examined": stats.get("totalKeysExamined"),
        "docs_examined": stats.get("totalDocsExamined"), "time_ms": stats.get("executionTimeMillis"),
        "rejected_plans": len(planner.get("rejectedPlans") or []), "pipeline_stages": agg_stages,
        "namespace": planner.get("namespace"),
    }


def explain(uri: str, database: str, req: dict, *, timeout_s: int, request_id: str | None = None) -> dict:
    op = req.get("op")
    if not database:
        raise MongoError("pick a database")
    coll = req.get("collection")
    max_ms = _max_ms(req, timeout_s)
    if op in ("find", "find_one"):
        cmd = {"find": coll, "filter": req.get("filter") or {}}
        for k in ("projection", "sort", "skip", "hint", "collation"):
            if req.get(k):
                cmd[k] = req[k]
        cmd["limit"] = 1 if op == "find_one" else int(req.get("limit") or 0) or 0
        if not cmd["limit"]:
            cmd.pop("limit")
    elif op == "aggregate":
        if has_write_stage(req.get("pipeline")):
            raise MongoError("pipelines with $out / $merge are not explained here")
        cmd = {"aggregate": coll, "pipeline": _pipeline(req, None), "cursor": {}}
    elif op == "count_documents":
        cmd = {"count": coll, "query": req.get("filter") or {}}
    elif op == "distinct":
        cmd = {"distinct": coll, "key": req.get("field"), "query": req.get("filter") or {}}
    else:
        raise MongoError("explain works for find, findOne, aggregate, countDocuments and distinct")
    t0 = time.monotonic()
    c = client(uri, max_ms)
    try:
        with runs.track(request_id) as handle:
            handle.set(c.close)
            raw = c[database].command({"explain": cmd, "verbosity": "executionStats"}, maxTimeMS=max_ms)
    except Exception as e:  # noqa: BLE001
        raise MongoError(error_text(e)) from None
    finally:
        c.close()
    ej = to_ejson(raw)
    for k in ("serverInfo", "$clusterTime", "operationTime", "command"):
        ej.pop(k, None)
    return {"summary": summarize_explain(ej), "raw": ej, "elapsed_ms": round((time.monotonic() - t0) * 1000),
            "statement_kind": op}


# ---------------------------------------------------------------- schema
def schema(uri: str, database: str, *, timeout_s: int = 20) -> dict:
    c = client(uri, timeout_s * 1000)
    out = {"databases": [], "database": database, "collections": [], "errors": []}
    try:
        try:
            out["server_version"] = c.server_info().get("version")
        except Exception as e:  # noqa: BLE001
            raise MongoError(error_text(e), 502) from None
        try:
            out["databases"] = sorted(c.list_database_names())
        except Exception as e:  # noqa: BLE001 - user may lack listDatabases
            out["errors"].append(f"databases: {error_text(e)}")
        if not database:
            return out
        db = c[database]
        try:
            colls = sorted(db.list_collections(maxTimeMS=timeout_s * 1000), key=lambda x: x["name"])
        except Exception as e:  # noqa: BLE001
            raise MongoError(error_text(e)) from None
        for i, info in enumerate(colls):
            item = {"name": info["name"], "type": info.get("type", "collection"), "count": None, "size": None,
                    "storage_size": None, "index_size": None}
            if item["type"] == "collection" and i < 300 and not info["name"].startswith("system."):
                try:
                    st = next(db[info["name"]].aggregate([{"$collStats": {"storageStats": {}}}], maxTimeMS=5000), {})
                    ss = st.get("storageStats") or {}
                    item.update(count=ss.get("count"), size=ss.get("size"), storage_size=ss.get("storageSize"),
                                index_size=ss.get("totalIndexSize"))
                except Exception:  # noqa: BLE001 - $collStats needs a privilege; fall back to the cheap count
                    try:
                        item["count"] = db[info["name"]].estimated_document_count(maxTimeMS=3000)
                    except Exception:  # noqa: BLE001
                        pass
            out["collections"].append(item)
    finally:
        c.close()
    return out


_TYPE_NAMES = {bool: "bool", int: "int", float: "double", str: "string", list: "array", dict: "object", type(None): "null"}


def _type_name(v) -> str:
    t = _TYPE_NAMES.get(type(v))
    if t:
        return t
    name = type(v).__name__
    return {"ObjectId": "objectId", "datetime": "date", "Int64": "long", "Decimal128": "decimal", "Regex": "regex",
            "Binary": "binData", "UUID": "uuid", "Timestamp": "timestamp", "bytes": "binData"}.get(name, name)


def _example(v) -> str:
    try:
        text = json.dumps(to_ejson({"v": v})["v"], ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(v)
    return text if len(text) <= 80 else text[:79] + "…"


def infer_fields(docs: list, max_depth: int = 4) -> list[dict]:
    stats: dict[str, dict] = {}

    def visit(d: dict, prefix: str, depth: int, seen: set):
        for k, v in d.items():
            path = f"{prefix}{k}"
            s = stats.setdefault(path, {"path": path, "types": {}, "present": 0, "example": None})
            if path not in seen:
                seen.add(path)
                s["present"] += 1
            t = _type_name(v)
            s["types"][t] = s["types"].get(t, 0) + 1
            if s["example"] is None and v is not None and not isinstance(v, (dict, list)):
                s["example"] = _example(v)
            if depth < max_depth:
                if isinstance(v, dict):
                    visit(v, path + ".", depth + 1, seen)
                elif isinstance(v, list):
                    for item in v[:20]:
                        if isinstance(item, dict):
                            visit(item, path + ".", depth + 1, seen)
    for d in docs:
        if isinstance(d, dict):
            visit(d, "", 1, set())
    n = max(1, len(docs))
    out = []
    for s in stats.values():
        out.append({"path": s["path"], "types": sorted(s["types"], key=lambda t: -s["types"][t]),
                    "pct": round(100 * s["present"] / n, 1), "example": s["example"]})
    return sorted(out, key=lambda f: (f["path"] != "_id", f["path"]))


def fields(uri: str, database: str, collection: str, sample: int, *, timeout_s: int = 20) -> dict:
    if not database or not collection:
        raise MongoError("database and collection are required")
    c = client(uri, timeout_s * 1000)
    try:
        coll = c[database][collection]
        try:
            docs = list(coll.aggregate([{"$sample": {"size": sample}}], maxTimeMS=timeout_s * 1000))
        except Exception:  # noqa: BLE001 - views / old servers: plain find
            docs = list(coll.find({}, max_time_ms=timeout_s * 1000).limit(sample))
        try:
            idx = [to_ejson(i) for i in coll.list_indexes()]
        except Exception:  # noqa: BLE001 - views have no indexes
            idx = []
    except MongoError:
        raise
    except Exception as e:  # noqa: BLE001
        raise MongoError(error_text(e)) from None
    finally:
        c.close()
    return {"collection": collection, "sampled": len(docs), "fields": infer_fields(docs), "indexes": idx}


def test(uri: str, database: str) -> dict:
    t0 = time.monotonic()
    c = client(uri, 10_000)
    try:
        c.admin.command("ping")
        latency = round((time.monotonic() - t0) * 1000)
        info = c.server_info()
        out = {"ok": True, "server_version": info.get("version"), "latency_ms": latency, "database": database}
        try:
            out["databases"] = sorted(c.list_database_names())
        except Exception:  # noqa: BLE001
            out["databases"] = None
        return out
    except Exception as e:  # noqa: BLE001
        raise MongoError(error_text(e), 502) from None
    finally:
        c.close()


def parse_error(e: MongoParseError) -> MongoError:
    return MongoError(str(e))
