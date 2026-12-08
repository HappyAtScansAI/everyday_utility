"""/api/devtools/db — the 🗄️ Database console (MongoDB + PostgreSQL): connections, query, explain, schema, export.

Safety model:
* connection URIs / passwords never leave the server (GET /connections is masked; errors are scrubbed);
* read-only by default — Postgres sessions run with default_transaction_read_only=on, Mongo only runs read
  operations; writes need ``allow_writes`` and, on connections tagged prod, ``confirm_name`` = the connection name;
* every run has a row/document cap, a statement timeout and can be cancelled (POST /cancel/{request_id});
* the audit log gets the connection label, statement kind / op, table or collection and row count — never the
  query text, values, URI or password. The query text is kept only in the local, git-ignored run history.

All endpoints are plain ``def`` so FastAPI runs them in its thread pool (psql / pymongo calls block).
"""

from __future__ import annotations

import datetime as _dt
import importlib.util
import re
import shutil
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.core import audit

from . import formats, mongo, mongoshell, pg, runs, sqltext, store
from .envfile import EnvFileError, variable_names

router = APIRouter(prefix="/db")

DEFAULT_CAP, MAX_CAP = 500, 50_000
DEFAULT_EXPORT, MAX_EXPORT = 100_000, 2_000_000
CHUNK = 64 * 1024


class ConnIn(BaseModel):
    name: str
    kind: Literal["postgres", "mongo"]
    env_tag: Literal["", "local", "staging", "prod"] = ""
    source: Literal["uri", "env_file"] = "uri"
    uri: str = ""
    env_file: str = ""
    env_var: str = ""
    default_db: str = ""
    notes: str = ""


class PathIn(BaseModel):
    path: str


class MongoIn(BaseModel):
    mode: Literal["shell", "form"] = "shell"
    text: str = ""
    collection: str = ""
    op: str = "find"
    filter: Any = None
    projection: Any = None
    sort: Any = None
    skip: int | None = None
    limit: int | None = None
    pipeline: Any = None
    field: str = ""
    documents: Any = None
    update: Any = None
    options: Any = None


class QueryIn(BaseModel):
    conn_id: str
    database: str = ""
    language: Literal["sql", "mongo"] = "sql"
    text: str = ""
    mongo: MongoIn | None = None
    params: dict = Field(default_factory=dict)
    limit: int = Field(DEFAULT_CAP, ge=1, le=MAX_CAP)
    auto_limit: bool = True
    allow_writes: bool = False
    confirm_name: str = ""
    timeout_s: int = Field(30, ge=1, le=600)
    analyze: bool = False
    request_id: str = ""


class ExportIn(QueryIn):
    format: Literal["csv", "json", "jsonl", "sql_insert", "markdown"] = "csv"
    max_rows: int = Field(DEFAULT_EXPORT, ge=1, le=MAX_EXPORT)
    table_name: str = ""


# ---------------------------------------------------------------- helpers
def _conn(conn_id: str) -> dict:
    try:
        return store.get(conn_id)
    except KeyError:
        raise HTTPException(404, "connection not found") from None


def _http(e: Exception, secrets: list[str] | None = None) -> HTTPException:
    status = getattr(e, "status", 400)
    if isinstance(e, (store.ConnError, EnvFileError, sqltext.SqlTextError, mongoshell.MongoParseError)):
        status = 400
    return HTTPException(status, store.scrub(str(e), secrets or []))


def _gate(c: dict, body: QueryIn) -> None:
    if body.allow_writes and c.get("env_tag") == "prod" and body.confirm_name.strip() != c.get("name"):
        raise HTTPException(403, "writes on a prod connection need the connection name typed to confirm")


def _audit(c: dict, action: str, status: str, **detail) -> None:
    audit.record("db-console", action, store.label(c), env=c.get("env_tag") or None, status=status,
                 detail={k: v for k, v in detail.items() if v not in (None, "")})


def _history(c: dict, body: QueryIn, *, ok: bool, row_count: int | None, elapsed_ms: int | None, error: str = "") -> None:
    entry = {"ts": time.time(), "conn_id": c["id"], "database": body.database, "language": body.language,
             "row_count": row_count, "elapsed_ms": elapsed_ms, "ok": ok, "error": error[:300]}
    if body.language == "sql":
        entry["text"] = body.text
    else:
        m = body.mongo or MongoIn(text=body.text)
        entry["text"] = m.text if m.mode == "shell" else ""
        entry["mongo"] = m.model_dump(exclude_none=True)
    store.add_history(entry)


def _jsonish(value, what: str, params: dict):
    """Form-mode field: text in relaxed JSON (placeholders filled) or an already-decoded value."""
    if isinstance(value, str):
        return mongoshell.parse_value(sqltext.fill_json(value, params), what)
    return value


def mongo_request(body: QueryIn) -> dict:
    m = body.mongo or MongoIn(text=body.text)
    if m.mode == "shell":
        text = m.text or body.text
        if not text.strip():
            raise sqltext.SqlTextError("nothing to run")
        return mongoshell.parse_shell(sqltext.fill_json(text, body.params))
    op = m.op
    if op not in mongoshell.READ_OPS | mongoshell.WRITE_OPS:
        raise sqltext.SqlTextError(f"unknown operation {op}")
    req: dict = {"collection": m.collection.strip(), "op": op}
    for key in ("filter", "projection", "sort", "pipeline", "documents", "update", "options"):
        v = _jsonish(getattr(m, key), key, body.params)
        if v is not None:
            req[key] = v
    for key in ("filter", "projection", "sort", "options"):
        if key in req and not isinstance(req[key], dict):
            raise sqltext.SqlTextError(f"{key} must be an object {{…}}")
    if op == "aggregate" and not isinstance(req.get("pipeline", []), list):
        raise sqltext.SqlTextError("pipeline must be a list [{…}, …]")
    if op in ("insert_one", "insert_many"):
        docs = req.get("documents")
        req["documents"] = docs if isinstance(docs, list) else [docs] if isinstance(docs, dict) else []
        if not req["documents"]:
            raise sqltext.SqlTextError("documents: give a document {…} or a list of documents")
    if op == "distinct":
        if not m.field.strip():
            raise sqltext.SqlTextError("distinct needs a field")
        req["field"] = m.field.strip()
    if op in ("create_index",):
        req["keys"] = req.pop("filter", None) or {}
    if op == "drop_index":
        req["index"] = m.field.strip()
    if m.skip:
        req["skip"] = int(m.skip)
    if m.limit:
        req["limit"] = int(m.limit)
    return req


# ---------------------------------------------------------------- status & connections
@router.get("/status")
def status():
    return {"psql": bool(shutil.which("psql")), "pymongo": importlib.util.find_spec("pymongo") is not None,
            "limits": {"default_rows": DEFAULT_CAP, "max_rows": MAX_CAP, "default_export": DEFAULT_EXPORT,
                       "max_export": MAX_EXPORT, "max_timeout_s": 600}, "running": len(runs.running())}


@router.get("/connections")
def connections():
    return store.list_connections()


@router.post("/connections")
def create_connection(body: ConnIn):
    try:
        c = store.create(body.model_dump())
    except (store.ConnError, OSError) as e:
        raise HTTPException(400, str(e)) from None
    audit.record("db-console", "connection-add", f"{c['name']} ({c['kind']}, {c['env_tag'] or 'no env'})", env=c["env_tag"] or None)
    return c


@router.put("/connections/{conn_id}")
def update_connection(conn_id: str, body: ConnIn):
    try:
        c = store.update(conn_id, body.model_dump())
    except KeyError:
        raise HTTPException(404, "connection not found") from None
    except (store.ConnError, OSError) as e:
        raise HTTPException(400, str(e)) from None
    audit.record("db-console", "connection-edit", f"{c['name']} ({c['kind']}, {c['env_tag'] or 'no env'})", env=c["env_tag"] or None)
    return c


@router.delete("/connections/{conn_id}")
def delete_connection(conn_id: str):
    c = _conn(conn_id)
    store.delete(conn_id)
    audit.record("db-console", "connection-delete", store.label(c), env=c.get("env_tag") or None)
    return {"deleted": True}


@router.post("/env-vars")
def env_vars(body: PathIn):
    try:
        return variable_names(body.path)
    except EnvFileError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/connections/{conn_id}/test")
def test_connection(conn_id: str):
    c = _conn(conn_id)
    secrets: list[str] = []
    t0 = time.monotonic()
    try:
        if c["kind"] == "postgres":
            env, secrets = store.pg_target(c)
            info = pg.json_scalar(env, pg.TEST_SQL, secrets=secrets, timeout_s=15) or {}
            out = {"ok": True, "server_version": info.get("server_version"), "database": info.get("database"),
                   "user": info.get("user"), "databases": info.get("databases"),
                   "latency_ms": round((time.monotonic() - t0) * 1000)}
        else:
            uri, db, secrets = store.mongo_target(c)
            out = mongo.test(uri, db)
    except (store.ConnError, pg.PgError, mongo.MongoError, EnvFileError) as e:
        if getattr(e, "status", 400) == 503:
            raise _http(e, secrets) from None
        out = {"ok": False, "error": store.scrub(str(e), secrets), "latency_ms": round((time.monotonic() - t0) * 1000)}
    audit.record("db-console", "test", store.label(c), env=c.get("env_tag") or None, status="ok" if out["ok"] else "error")
    return out


# ---------------------------------------------------------------- query / explain
@router.post("/query")
def query(body: QueryIn):
    c = _conn(body.conn_id)
    _gate(c, body)
    secrets: list[str] = []
    detail: dict = {}
    action = "query"
    try:
        if c["kind"] == "postgres":
            if body.language != "sql":
                raise sqltext.SqlTextError("this is a Postgres connection — switch the editor to SQL")
            env, secrets = store.pg_target(c, body.database or None)
            text = sqltext.fill_sql(body.text, body.params)
            stmts = sqltext.split(text)
            if not stmts:
                raise sqltext.SqlTextError("nothing to run")
            sqltext.read_only_guard(stmts, body.allow_writes)
            kind = sqltext.overall_kind(stmts)
            detail = {"statement_kind": kind, "table": sqltext.table_of(stmts[0]["text"]) if len(stmts) == 1 else "",
                      "statements": len(stmts)}
            if body.allow_writes and ("write" in kind or "ddl" in kind or kind in ("other", "session")):
                action = "write"
            res = pg.run(env, stmts, read_only=not body.allow_writes, timeout_s=body.timeout_s, cap=body.limit,
                         auto_limit=body.auto_limit, secrets=secrets, request_id=body.request_id)
            if res["error"]:
                raise pg.PgError(res["error"], 502 if res.get("connect_error") else 400)
            notes = list(res["messages"])
            if not body.allow_writes:
                notes.insert(0, "read-only: write statements are rejected")
            if res["truncated"]:
                notes.append(f"showing the first {body.limit:,} rows" + ("" if res["wrapped"] else " (psql stopped after the cap)"))
            out = {"language": "sql", "columns": res["columns"], "types": res["types"], "rows": res["rows"],
                   "row_count": len(res["rows"]), "truncated": res["truncated"], "elapsed_ms": res["elapsed_ms"],
                   "statement_kind": kind, "messages": res["messages"], "notice": " · ".join(notes)}
        else:
            if body.language != "mongo":
                raise sqltext.SqlTextError("this is a MongoDB connection — switch the editor to Mongo")
            mongo.require()
            uri, default_db, secrets = store.mongo_target(c)
            req = mongo_request(body)
            if req.get("explain"):
                raise sqltext.SqlTextError(".explain() — use the Explain button")
            kind = mongo.check_allowed(req, body.allow_writes)
            detail = {"statement_kind": req["op"], "collection": req.get("collection")}
            action = "write" if kind == "write" else "query"
            res = mongo.execute(uri, body.database or default_db, req, allow_writes=body.allow_writes, cap=body.limit,
                                timeout_s=body.timeout_s, request_id=body.request_id)
            notes = [] if body.allow_writes else ["read-only: write operations are rejected"]
            if res["notice"]:
                notes.append(res["notice"])
            if res["truncated"]:
                notes.append(f"showing the first {body.limit:,} documents")
            out = {"language": "mongo", **res, "notice": " · ".join(notes), "database": body.database or default_db}
    except HTTPException:
        raise
    except (store.ConnError, EnvFileError, sqltext.SqlTextError, mongoshell.MongoParseError, pg.PgError, mongo.MongoError) as e:
        err = _http(e, secrets)
        if err.status_code != 503:
            _history(c, body, ok=False, row_count=None, elapsed_ms=None, error=str(err.detail))
            _audit(c, action, "error", **detail)
        raise err from None
    _history(c, body, ok=True, row_count=out["row_count"], elapsed_ms=out["elapsed_ms"])
    _audit(c, action, "ok", row_count=out["row_count"], **detail)
    return out


@router.post("/explain")
def explain(body: QueryIn):
    c = _conn(body.conn_id)
    secrets: list[str] = []
    detail: dict = {}
    try:
        if c["kind"] == "postgres":
            env, secrets = store.pg_target(c, body.database or None)
            stmts = sqltext.split(sqltext.fill_sql(body.text, body.params))
            if len(stmts) != 1:
                raise sqltext.SqlTextError("explain one statement at a time (select it in the editor)")
            sqltext.read_only_guard(stmts, False, explain=True)
            detail = {"statement_kind": sqltext.kind(stmts[0]), "table": sqltext.table_of(stmts[0]["text"])}
            out = {"language": "sql", **pg.explain(env, stmts[0], analyze=body.analyze, timeout_s=body.timeout_s,
                                                   secrets=secrets, request_id=body.request_id)}
        else:
            mongo.require()
            uri, default_db, secrets = store.mongo_target(c)
            req = mongo_request(body)
            detail = {"statement_kind": req["op"], "collection": req.get("collection")}
            out = {"language": "mongo", **mongo.explain(uri, body.database or default_db, req, timeout_s=body.timeout_s,
                                                       request_id=body.request_id)}
    except HTTPException:
        raise
    except (store.ConnError, EnvFileError, sqltext.SqlTextError, mongoshell.MongoParseError, pg.PgError, mongo.MongoError) as e:
        _audit(c, "explain", "error", **detail)
        raise _http(e, secrets) from None
    _audit(c, "explain", "ok", analyze=bool(out.get("analyze")), **detail)
    return out


@router.post("/cancel/{request_id}")
def cancel(request_id: str):
    return {"cancelled": runs.cancel(request_id)}


# ---------------------------------------------------------------- schema
@router.get("/schema/{conn_id}")
def schema(conn_id: str, database: str = ""):
    c = _conn(conn_id)
    secrets: list[str] = []
    try:
        if c["kind"] == "postgres":
            env, secrets = store.pg_target(c, database or None)
            data = pg.json_scalar(env, pg.SCHEMA_SQL, secrets=secrets, timeout_s=60) or {}
            return {"kind": "postgres", **data}
        mongo.require()
        uri, default_db, secrets = store.mongo_target(c)
        return {"kind": "mongo", **mongo.schema(uri, database or default_db)}
    except (store.ConnError, EnvFileError, pg.PgError, mongo.MongoError) as e:
        raise _http(e, secrets) from None


@router.get("/schema/{conn_id}/pg-table")
def pg_table(conn_id: str, schema: str, table: str, database: str = ""):
    c = _conn(conn_id)
    if c["kind"] != "postgres":
        raise HTTPException(400, "not a Postgres connection")
    secrets: list[str] = []
    try:
        env, secrets = store.pg_target(c, database or None)
        return pg.json_scalar(env, pg.table_sql(schema, table), secrets=secrets, timeout_s=30) or {}
    except (store.ConnError, EnvFileError, pg.PgError) as e:
        raise _http(e, secrets) from None


@router.get("/schema/{conn_id}/mongo-fields")
def mongo_fields(conn_id: str, collection: str, database: str = "", sample: int = 200):
    c = _conn(conn_id)
    if c["kind"] != "mongo":
        raise HTTPException(400, "not a MongoDB connection")
    secrets: list[str] = []
    try:
        mongo.require()
        uri, default_db, secrets = store.mongo_target(c)
        return mongo.fields(uri, database or default_db, collection, max(1, min(int(sample), 1000)))
    except (store.ConnError, EnvFileError, mongo.MongoError) as e:
        raise _http(e, secrets) from None


# ---------------------------------------------------------------- history
@router.get("/history")
def get_history(conn_id: str = ""):
    return store.history(conn_id or None)


@router.delete("/history")
def delete_history(conn_id: str = ""):
    return {"deleted": store.clear_history(conn_id or None)}


# ---------------------------------------------------------------- export
def _filename(c: dict, what: str, ext: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{c.get('name', 'db')}-{what or 'query'}").strip("-")[:80] or "export"
    return f"{slug}-{_dt.datetime.now():%Y%m%d-%H%M%S}.{ext}"


def _chunked(parts):
    buf, size = [], 0
    for p in parts:
        if p:
            buf.append(p)
            size += len(p)
            if size >= CHUNK:
                yield "".join(buf)
                buf, size = [], 0
    if buf:
        yield "".join(buf)


@router.post("/export")
def export(body: ExportIn):
    c = _conn(body.conn_id)
    secrets: list[str] = []
    media, ext = formats.FORMATS[body.format]
    detail: dict = {"format": body.format}
    try:
        if c["kind"] == "postgres":
            env, secrets = store.pg_target(c, body.database or None)
            stmts = sqltext.split(sqltext.fill_sql(body.text, body.params))
            if len(stmts) != 1 or stmts[0]["meta"]:
                raise sqltext.SqlTextError("export runs exactly one SQL statement (select it in the editor)")
            sqltext.read_only_guard(stmts, False)
            stmt = stmts[0]
            what = sqltext.table_of(stmt["text"])
            detail.update(statement_kind=sqltext.kind(stmt), table=what)
            path, marker, null, types = pg.export_file(env, stmt, read_only=True, timeout_s=body.timeout_s,
                                                       max_rows=body.max_rows, secrets=secrets, request_id=body.request_id)
            skip = 1 if sqltext.kind(stmt) == "select" else 0

            def gen():
                n = 0
                status = "error"
                try:
                    rows = pg.iter_export_rows(path, marker, null, skip_segments=skip)
                    header = next(rows, None) or []
                    w = formats.Writer(body.format, header, types, body.table_name or what)

                    def parts():
                        nonlocal n
                        yield w.header()
                        for r in rows:
                            if n >= body.max_rows:
                                break
                            n += 1
                            yield w.row(r)
                        yield w.footer()
                    yield from _chunked(parts())
                    status = "ok"
                finally:
                    path.unlink(missing_ok=True)
                    _audit(c, "export", status, row_count=n, **detail)
        else:
            mongo.require()
            uri, default_db, secrets = store.mongo_target(c)
            req = mongo_request(body)
            what = req.get("collection") or ""
            detail.update(statement_kind=req["op"], collection=what)
            client, docs = mongo.export_cursor(uri, body.database or default_db, req, allow_writes=False,
                                               max_rows=body.max_rows, timeout_s=body.timeout_s)

            def gen():
                n = 0
                status = "error"
                try:
                    def parts():
                        nonlocal n
                        if body.format in ("json", "jsonl"):
                            w = formats.DocWriter(body.format)
                            yield w.header()
                            for d in docs:
                                if n >= body.max_rows:
                                    break
                                n += 1
                                yield w.row(mongo.to_ejson(d))
                            yield w.footer()
                            return
                        first: list = []
                        for d in docs:  # columns come from the first 1000 documents
                            first.append(mongo.to_ejson(d))
                            if len(first) >= 1000:
                                break
                        columns, _ = mongo.table(first)
                        w = formats.Writer(body.format, columns, None, body.table_name or what)
                        yield w.header()

                        def rest():
                            yield from first
                            for d in docs:
                                yield mongo.to_ejson(d)
                        for d in rest():
                            if n >= body.max_rows:
                                break
                            n += 1
                            flat = mongo.flatten(d) if isinstance(d, dict) else {}
                            yield w.row([flat.get(col) for col in columns])
                        yield w.footer()
                    yield from _chunked(parts())
                    status = "ok"
                finally:
                    client.close()
                    _audit(c, "export", status, row_count=n, **detail)
    except HTTPException:
        raise
    except (store.ConnError, EnvFileError, sqltext.SqlTextError, mongoshell.MongoParseError, pg.PgError, mongo.MongoError) as e:
        _audit(c, "export", "error", **detail)
        raise _http(e, secrets) from None
    name = _filename(c, what, ext)
    return StreamingResponse(gen(), media_type=f"{media}; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store",
                                      "X-Export-Max-Rows": str(body.max_rows)})
