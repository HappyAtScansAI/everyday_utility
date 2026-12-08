"""PostgreSQL through the ``psql`` CLI (this app has no Python driver): queries, EXPLAIN, schema, export files.

Every run: argv list (never a shell), the SQL in a temp file (-f), PG* variables in the child environment (the
inherited PG* are dropped), ``PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=<ms>`` unless
writes were allowed, PGCONNECT_TIMEOUT=10, stdin closed and a wall-clock timeout. Output is ``--csv`` with a
per-run NULL sentinel and a per-run marker line echoed after each statement, so result sets, command tags and
NULLs can be told apart while streaming (we stop reading — and stop psql — once the row cap is passed).
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from app.core import config
from app.core.platform import IS_WINDOWS, O_BINARY, fchmod_private, no_window_kwargs

from . import runs, sqltext
from .store import scrub

CONNECT_TIMEOUT_S = 10
_TAG = re.compile(r"^[A-Z][A-Z ]*[A-Z](?: \d+){0,2}$")
_PSQL_PREFIX = re.compile(r"^psql:[^\n]*?:\d+: ", re.M)
csv.field_size_limit(1 << 30)


class PgError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def psql_path() -> str:
    p = shutil.which("psql")
    if not p:
        raise PgError("psql not found on PATH — install the PostgreSQL client (e.g. apt install postgresql-client)", 503)
    return p


def tmp_dir() -> Path:
    d = config.DATA_DIR / "devtools" / "db_tmp"
    d.mkdir(parents=True, exist_ok=True)
    # leftovers of interrupted exports
    cutoff = time.time() - 3600
    for f in d.glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass
    return d


def private_temp(suffix: str, text: str | None = None) -> Path:
    fd, name = tempfile.mkstemp(suffix=suffix, dir=tmp_dir())
    fchmod_private(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        if text is not None:
            f.write(text)
    return Path(name)


def child_env(pg: dict, *, read_only: bool, timeout_ms: int) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    env.update(pg)
    opts = [f"-c statement_timeout={int(timeout_ms)}"]
    if read_only:
        opts.insert(0, "-c default_transaction_read_only=on")
    env.update({"PGOPTIONS": " ".join(opts), "PGCONNECT_TIMEOUT": str(CONNECT_TIMEOUT_S),
                "PGAPPNAME": "everyday-utility db console", "PGCLIENTENCODING": "UTF8"})
    return env


# Read-only runs are one explicit READ ONLY transaction. The \\gset query takes the transaction's snapshot right away
# (output goes to psql variables, nothing is printed); after that PostgreSQL refuses to switch the transaction to
# read-write ("transaction read-write mode must be set before any query"), whatever the statements do — set_config
# in a DO body included. sqltext.read_only_guard refuses COMMIT/ROLLBACK/BEGIN/END, so the script cannot leave it.
_RO_PRELUDE = ["\\set QUIET on", "BEGIN TRANSACTION READ ONLY;", "SELECT 1 AS snapshot \\gset _eu_", "\\set QUIET off"]
_RO_EPILOGUE = ["\\set QUIET on", "ROLLBACK;"]


def build_script(stmts: list[dict], marker: str, *, wrap_limit: int | None = None, describe: bool = False,
                 read_only: bool = True) -> str:
    """psql script: each statement then ``\\echo <marker>``. describe adds a ``\\gdesc`` pass for column types."""
    parts = list(_RO_PRELUDE) if read_only else []
    if wrap_limit is not None:
        body = sqltext.wrap_limit(stmts[0]["text"], wrap_limit)
        if describe:
            parts += [body, "\\gdesc", f"\\echo {marker}"]
        parts += [body, ";", f"\\echo {marker}"]
    else:
        for s in stmts:
            if s["meta"]:
                parts += [s["text"], f"\\echo {marker}"]
            else:
                if describe and sqltext.kind(s) == "select":
                    parts += [s["text"], "\\gdesc", f"\\echo {marker}"]
                parts += [s["text"], ";", f"\\echo {marker}"]  # ';' on its own line: a trailing -- comment can't eat it
    if read_only:
        parts += _RO_EPILOGUE
    return "\n".join(parts) + "\n"


def clean_error(stderr: str, secrets: list[str]) -> str:
    text = _PSQL_PREFIX.sub("", stderr or "").strip()
    text = text.replace("psql: error: ", "")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return scrub("\n".join(lines[:30]), secrets) or "psql failed"


class _Proc:
    """A psql child with a watchdog timer, stderr collected in a thread, and cancel support."""

    def __init__(self, args, env, stdout, timeout_s: float, handle):
        self.p = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
                                  **no_window_kwargs())
        self.timed_out = False
        self.err: list[str] = []
        self._t = threading.Thread(target=self._read_err, daemon=True)
        self._t.start()
        self._timer = threading.Timer(timeout_s, self._timeout)
        self._timer.daemon = True
        self._timer.start()
        handle.set(self.cancel)

    def _read_err(self):
        total = 0
        for chunk in iter(lambda: self.p.stderr.read(4096), b""):
            if total < 64 * 1024:
                self.err.append(chunk.decode("utf-8", "replace"))
                total += len(chunk)

    def _timeout(self):
        self.timed_out = True
        self.kill()

    def cancel(self):
        """SIGINT makes psql send a cancel request to the server; kill if it is still around 2 s later."""
        if self.p.poll() is not None:
            return
        try:
            if IS_WINDOWS:
                self.p.terminate()
            else:
                self.p.send_signal(signal.SIGINT)
        except OSError:
            pass
        threading.Timer(2.0, self.kill).start()

    def kill(self):
        if self.p.poll() is None:
            try:
                self.p.kill()
            except OSError:
                pass

    def finish(self) -> int:
        try:
            rc = self.p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.kill()
            rc = self.p.wait()
        self._timer.cancel()
        self._t.join(timeout=5)
        return rc

    @property
    def stderr(self) -> str:
        return "".join(self.err)


def _args(sql_file: Path, null: str) -> list[str]:
    # FETCH_COUNT: psql reads big results in chunks instead of holding all of them in memory first
    return [psql_path(), "-X", "-v", "ON_ERROR_STOP=1", "-v", "FETCH_COUNT=1000", "--csv", "-P", f"null={null}", "-f", str(sql_file)]


def run(pg: dict, stmts: list[dict], *, read_only: bool, timeout_s: int, cap: int, auto_limit: bool,
        secrets: list[str], request_id: str | None = None) -> dict:
    """Run statements; keep the last result set (columns, types, rows ≤ cap)."""
    marker, null = f"__EU_END_{uuid.uuid4().hex}__", f"__EU_NULL_{uuid.uuid4().hex}__"
    wrapped = auto_limit and sqltext.can_wrap(stmts)
    describe = len(stmts) == 1 and not stmts[0]["meta"] and sqltext.kind(stmts[0]) == "select"
    script = build_script(stmts, marker, wrap_limit=cap + 1 if wrapped else None, describe=describe,
                          read_only=read_only)
    sql_file = private_temp(".sql", script)
    t0 = time.monotonic()
    out = {"columns": [], "types": [], "rows": [], "truncated": False, "messages": [], "result_sets": 0,
           "wrapped": wrapped, "error": None}
    try:
        with runs.track(request_id) as handle:
            proc = _Proc(_args(sql_file, null), child_env(pg, read_only=read_only, timeout_ms=timeout_s * 1000),
                         subprocess.PIPE, timeout_s + CONNECT_TIMEOUT_S + 5, handle)
            stream = io.TextIOWrapper(proc.p.stdout, encoding="utf-8", errors="replace", newline="")
            seg_index, header, rows, in_desc = 0, None, [], describe
            stopped = False
            try:
                for row in csv.reader(stream):
                    if row == [marker]:
                        if header is not None:
                            if in_desc:
                                out["types"] = [r[1] if len(r) > 1 else "" for r in rows]
                            elif not rows and len(header) == 1 and _TAG.match(header[0]) and header[0] != "?column?":
                                out["messages"].append(header[0])
                            else:
                                out["result_sets"] += 1
                                out["columns"], out["rows"] = header, rows
                        in_desc = False
                        seg_index += 1
                        header, rows = None, []
                        continue
                    if header is None:
                        header = row
                        continue
                    if len(rows) > cap and not in_desc:
                        out["truncated"] = True
                        out["result_sets"] += 1
                        out["columns"], out["rows"] = header, rows
                        stopped = True
                        proc.cancel()
                        stream.close()  # psql gets EPIPE instead of blocking on a full pipe
                        break
                    rows.append([None if v == null else v for v in row])
            finally:
                rc = proc.finish()
            if handle.cancelled:
                out["error"] = "cancelled"
            elif proc.timed_out:
                out["error"] = f"timed out after {timeout_s} s"
            elif rc != 0 and not stopped:
                msg = clean_error(proc.stderr, secrets)
                n_stmt = seg_index - (1 if describe and seg_index >= 1 else 0)
                if len(stmts) > 1:
                    msg = f"statement {min(n_stmt, len(stmts) - 1) + 1} of {len(stmts)}: {msg}"
                out["error"] = msg
                out["connect_error"] = rc == 2
            elif header is not None and not stopped:  # output after the last marker (should not happen)
                out["columns"], out["rows"] = header, rows
            if wrapped and len(out["rows"]) > cap:
                out["truncated"] = True
            if len(out["rows"]) > cap:
                out["rows"] = out["rows"][:cap]
                out["truncated"] = True
            if out["types"] and len(out["types"]) != len(out["columns"]):
                out["types"] = []
            if out["result_sets"] > 1:
                out["messages"].append(f"{out['result_sets']} result sets — showing the last one")
    finally:
        try:
            sql_file.unlink()
        except OSError:
            pass
    out["elapsed_ms"] = round((time.monotonic() - t0) * 1000)
    return out


def scalar(pg: dict, sql: str, *, secrets: list[str], timeout_s: int = 30, request_id: str | None = None) -> str | None:
    """Run one read-only statement and return the first cell (raises PgError)."""
    res = run(pg, sqltext.split(sql), read_only=True, timeout_s=timeout_s, cap=5, auto_limit=False, secrets=secrets,
              request_id=request_id)
    if res["error"]:
        raise PgError(res["error"], 502 if res.get("connect_error") else 400)
    return res["rows"][0][0] if res["rows"] and res["rows"][0] else None


def json_scalar(pg: dict, sql: str, *, secrets: list[str], timeout_s: int = 30, request_id: str | None = None):
    v = scalar(pg, sql, secrets=secrets, timeout_s=timeout_s, request_id=request_id)
    return json.loads(v) if v else None


# ---------------------------------------------------------------- export to a temp file
def export_file(pg: dict, stmt: dict, *, read_only: bool, timeout_s: int, max_rows: int, secrets: list[str],
                request_id: str | None = None) -> tuple[Path, str, str, list[str]]:
    """Runs one statement and copies psql's CSV stdout into a private temp file, stopping psql once the data segment
    has max_rows rows (so the file never grows past the cap, even when the statement could not be wrapped in a
    LIMIT). Returns (file, marker, null sentinel, types)."""
    marker, null = f"__EU_END_{uuid.uuid4().hex}__", f"__EU_NULL_{uuid.uuid4().hex}__"
    wrapped = sqltext.can_wrap([stmt])
    describe = sqltext.kind(stmt) == "select"
    data_seg = 1 if describe else 0
    script = build_script([stmt], marker, wrap_limit=max_rows if wrapped else None, describe=describe,
                          read_only=read_only)
    sql_file = private_temp(".sql", script)
    out_file = private_temp(".csv")
    ok = False
    try:
        with runs.track(request_id) as handle:
            proc = _Proc(_args(sql_file, null), child_env(pg, read_only=read_only, timeout_ms=timeout_s * 1000),
                         subprocess.PIPE, timeout_s + CONNECT_TIMEOUT_S + 5, handle)
            stream = io.TextIOWrapper(proc.p.stdout, encoding="utf-8", errors="replace", newline="")
            stopped = False
            try:
                with out_file.open("w", encoding="utf-8", newline="") as f:
                    w = csv.writer(f, lineterminator="\n")
                    seg, header_seen, n = 0, False, 0
                    for row in csv.reader(stream):
                        if row == [marker]:
                            w.writerow(row)
                            seg += 1
                            header_seen = False
                            if seg > data_seg:
                                break
                            continue
                        if seg == data_seg:
                            if header_seen:
                                if n >= max_rows:
                                    stopped = True
                                    break
                                n += 1
                            header_seen = True
                        w.writerow(row)
            finally:
                if stopped:
                    proc.cancel()
                    stream.close()  # psql gets EPIPE instead of blocking on a full pipe
                else:
                    for _ in iter(lambda: stream.read(65536), ""):  # drain whatever follows (normally nothing)
                        pass
                rc = proc.finish()
            if handle.cancelled or proc.timed_out or (rc != 0 and not stopped):
                msg = "cancelled" if handle.cancelled else f"timed out after {timeout_s} s" if proc.timed_out \
                    else clean_error(proc.stderr, secrets)
                raise PgError(msg, 502 if rc == 2 else 400)
        ok = True
    finally:
        sql_file.unlink(missing_ok=True)
        if not ok:
            out_file.unlink(missing_ok=True)
    types: list[str] = []
    if describe:
        with out_file.open(encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if row == [marker]:
                    break
                types.append(row[1] if len(row) > 1 else "")
    return out_file, marker, null, types


def iter_export_rows(path: Path, marker: str, null: str, *, skip_segments: int):
    """Yields the header then each row of the data segment of an export file."""
    with path.open(encoding="utf-8", errors="replace", newline="") as f:
        seg = 0
        header_sent = False
        for row in csv.reader(f):
            if row == [marker]:
                seg += 1
                if seg > skip_segments:
                    return
                continue
            if seg < skip_segments:
                continue
            if not header_sent:
                header_sent = True
                yield row
                continue
            yield [None if v == null else v for v in row]


# ---------------------------------------------------------------- explain
def explain(pg: dict, stmt: dict, *, analyze: bool, timeout_s: int, secrets: list[str], request_id: str | None = None) -> dict:
    k = sqltext.kind(stmt)
    notes = []
    if k == "explain":
        raise PgError("the statement already starts with EXPLAIN — remove it, the console adds it")
    if stmt["meta"]:
        raise PgError("psql commands cannot be explained")
    do_analyze = analyze and k == "select"
    if analyze and not do_analyze:
        notes.append("ANALYZE skipped: it executes the statement, so it only runs for SELECT queries")
    opts = "FORMAT JSON, VERBOSE" + (", ANALYZE, BUFFERS" if do_analyze else "")
    sql = f"EXPLAIN ({opts})\n{stmt['text']}\n"
    t0 = time.monotonic()
    plan = json_scalar(pg, sql, secrets=secrets, timeout_s=timeout_s, request_id=request_id)
    return {"plan": plan, "analyze": do_analyze, "notes": notes, "elapsed_ms": round((time.monotonic() - t0) * 1000),
            "statement_kind": k}


# ---------------------------------------------------------------- schema
_NS_FILTER = "n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg\\_toast%' AND n.nspname NOT LIKE 'pg\\_temp%'"

SCHEMA_SQL = f"""
SELECT json_build_object(
  'database', current_database(),
  'server_version', current_setting('server_version'),
  'databases', (SELECT coalesce(json_agg(datname ORDER BY datname), '[]') FROM pg_database WHERE datallowconn AND NOT datistemplate),
  'schemas', (SELECT coalesce(json_agg(nspname ORDER BY nspname), '[]') FROM pg_namespace n WHERE {_NS_FILTER}),
  'tables', (SELECT coalesce(json_agg(t ORDER BY t.schema, t.name), '[]') FROM (
      SELECT n.nspname AS schema, c.relname AS name,
             CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned' WHEN 'v' THEN 'view'
                            WHEN 'm' THEN 'matview' WHEN 'f' THEN 'foreign' ELSE c.relkind::text END AS kind,
             CASE WHEN c.reltuples < 0 THEN NULL ELSE c.reltuples::bigint END AS est_rows,
             CASE WHEN c.relkind IN ('r','p','m') THEN pg_total_relation_size(c.oid) END AS total_bytes,
             obj_description(c.oid, 'pg_class') AS comment
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE c.relkind IN ('r','p','v','m','f') AND NOT c.relispartition AND {_NS_FILTER}
      LIMIT 5000) t)
)
"""


def _lit(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def table_sql(schema: str, name: str) -> str:
    rel = f"(quote_ident({_lit(schema)}) || '.' || quote_ident({_lit(name)}))::regclass"
    return f"""
SELECT json_build_object(
  'columns', (SELECT coalesce(json_agg(x ORDER BY x.pos), '[]') FROM (
      SELECT a.attnum AS pos, a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, NOT a.attnotnull AS nullable,
             pg_get_expr(d.adbin, d.adrelid) AS "default", col_description(a.attrelid, a.attnum) AS comment
      FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
      WHERE a.attrelid = {rel} AND a.attnum > 0 AND NOT a.attisdropped) x),
  'indexes', (SELECT coalesce(json_agg(x ORDER BY x.name), '[]') FROM (
      SELECT ic.relname AS name, pg_get_indexdef(i.indexrelid) AS definition, i.indisprimary AS primary,
             i.indisunique AS unique, pg_relation_size(i.indexrelid) AS bytes
      FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid WHERE i.indrelid = {rel}) x),
  'constraints', (SELECT coalesce(json_agg(x ORDER BY x.type, x.name), '[]') FROM (
      SELECT con.conname AS name, CASE con.contype WHEN 'p' THEN 'primary key' WHEN 'f' THEN 'foreign key'
             WHEN 'u' THEN 'unique' WHEN 'c' THEN 'check' WHEN 'x' THEN 'exclusion' WHEN 'n' THEN 'not null' ELSE con.contype::text END AS type,
             pg_get_constraintdef(con.oid) AS definition
      FROM pg_constraint con WHERE con.conrelid = {rel}) x),
  'referenced_by', (SELECT coalesce(json_agg(x ORDER BY x.name), '[]') FROM (
      SELECT con.conname AS name, con.conrelid::regclass::text AS from_table, pg_get_constraintdef(con.oid) AS definition
      FROM pg_constraint con WHERE con.confrelid = {rel} AND con.contype = 'f') x),
  'view_definition', CASE WHEN (SELECT relkind FROM pg_class WHERE oid = {rel}) IN ('v','m') THEN pg_get_viewdef({rel}, true) END
)
"""


TEST_SQL = """
SELECT json_build_object('server_version', current_setting('server_version'), 'database', current_database(),
  'user', current_user, 'read_only', current_setting('default_transaction_read_only'),
  'databases', (SELECT coalesce(json_agg(datname ORDER BY datname), '[]') FROM pg_database WHERE datallowconn AND NOT datistemplate))
"""
