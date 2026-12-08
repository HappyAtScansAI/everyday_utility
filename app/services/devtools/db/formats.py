"""Streaming export writers: CSV, JSON, JSON Lines, SQL INSERT, Markdown — one row in, one chunk of text out.

Postgres rows arrive as strings (psql CSV) with optional column types from ``\\gdesc``, so JSON keeps numbers,
booleans and json/jsonb as real JSON values without a round-trip through floats. Mongo documents are written as
relaxed Extended JSON for json/jsonl and flattened (dot paths) for the tabular formats.
"""

from __future__ import annotations

import csv
import io
import json
import re

FORMATS = {"csv": ("text/csv", "csv"), "json": ("application/json", "json"), "jsonl": ("application/x-ndjson", "jsonl"),
           "sql_insert": ("application/sql", "sql"), "markdown": ("text/markdown", "md")}
_NUM_TYPES = re.compile(r"^(smallint|integer|bigint|int\d?|real|double precision|numeric|decimal|float\d?|oid|smallserial|serial|bigserial)\b")
_JSON_NUMBER = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?$")
INSERT_BATCH = 500


def quote_ident(name: str) -> str:
    s = str(name)
    if re.fullmatch(r"[a-z_][a-z0-9_]*", s):
        return s
    return '"' + s.replace('"', '""') + '"'


def quote_table(name: str) -> str:
    parts = [p for p in str(name or "exported_rows").split(".") if p][:3] or ["exported_rows"]
    return ".".join(quote_ident(p) for p in parts)


def _kind(pg_type: str) -> str:
    t = (pg_type or "").lower()
    if t.endswith("[]"):
        return "text"
    if t == "boolean":
        return "bool"
    if t in ("json", "jsonb"):
        return "json"
    if _NUM_TYPES.match(t):
        return "number"
    return "text"


def json_value(v, kind: str) -> str:
    """JSON text for one value (strings from psql are typed by kind; Python values from Mongo flattening as is)."""
    if v is None:
        return "null"
    if not isinstance(v, str):
        return json.dumps(v, ensure_ascii=False, default=str)
    if kind == "number" and _JSON_NUMBER.match(v):
        return v
    if kind == "bool" and v in ("t", "f", "true", "false"):
        return "true" if v in ("t", "true") else "false"
    if kind == "json":
        try:
            json.loads(v)
            return v
        except ValueError:
            pass
    return json.dumps(v, ensure_ascii=False)


def sql_value(v, kind: str) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    if not isinstance(v, str):
        v = json.dumps(v, ensure_ascii=False, default=str)
    if kind == "number" and _JSON_NUMBER.match(v):
        return v
    if kind == "bool" and v in ("t", "f"):
        return "TRUE" if v == "t" else "FALSE"
    return "'" + v.replace("'", "''") + "'"


def _md(v) -> str:
    s = "" if v is None else str(v)
    return s.replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")


class Writer:
    """header() once, row(values) per row, footer() once — each returns text to send."""

    def __init__(self, fmt: str, columns: list[str], types: list[str] | None = None, table_name: str = ""):
        if fmt not in FORMATS:
            raise ValueError(f"unknown format {fmt}")
        self.fmt, self.columns = fmt, list(columns)
        self.kinds = [_kind(t) for t in types] if types and len(types) == len(columns) else ["auto"] * len(columns)
        self.table = quote_table(table_name or "exported_rows")
        self.count = 0
        self._buf = io.StringIO()
        self._csv = csv.writer(self._buf, lineterminator="\n")
        self._keys = [json.dumps(c, ensure_ascii=False) for c in self.columns]

    def _csv_line(self, values) -> str:
        self._buf.seek(0)
        self._buf.truncate()
        self._csv.writerow(["" if v is None else (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
                                                    if isinstance(v, (dict, list)) else str(v)) for v in values])
        return self._buf.getvalue()

    def header(self) -> str:
        if self.fmt == "csv":
            return self._csv_line(self.columns)
        if self.fmt == "json":
            return "["
        if self.fmt == "markdown":
            return "| " + " | ".join(_md(c) for c in self.columns) + " |\n|" + "|".join(" --- " for _ in self.columns) + "|\n"
        return ""

    def _obj(self, values) -> str:
        return "{" + ", ".join(f"{k}: {json_value(v, kd)}" for k, v, kd in zip(self._keys, values, self.kinds)) + "}"

    def row(self, values) -> str:
        n = self.count
        self.count += 1
        if self.fmt == "csv":
            return self._csv_line(values)
        if self.fmt == "json":
            return ("\n  " if n == 0 else ",\n  ") + self._obj(values)
        if self.fmt == "jsonl":
            return self._obj(values) + "\n"
        if self.fmt == "markdown":
            return "| " + " | ".join(_md(v) for v in values) + " |\n"
        # sql_insert: multi-row INSERT statements of INSERT_BATCH rows
        vals = "(" + ", ".join(sql_value(v, kd) for v, kd in zip(values, self.kinds)) + ")"
        if n % INSERT_BATCH == 0:
            head = (";\n" if n else "") + f"INSERT INTO {self.table} ({', '.join(quote_ident(c) for c in self.columns)}) VALUES\n  "
            return head + vals
        return ",\n  " + vals

    def footer(self) -> str:
        if self.fmt == "json":
            return "\n]\n" if self.count else "]\n"
        if self.fmt == "sql_insert":
            return ";\n" if self.count else "-- no rows\n"
        return ""


class DocWriter:
    """Mongo documents (relaxed Extended JSON dicts) for json / jsonl."""

    def __init__(self, fmt: str):
        self.fmt, self.count = fmt, 0

    def header(self) -> str:
        return "[" if self.fmt == "json" else ""

    def row(self, doc) -> str:
        text = json.dumps(doc, ensure_ascii=False)
        n = self.count
        self.count += 1
        if self.fmt == "json":
            return ("\n  " if n == 0 else ",\n  ") + text
        return text + "\n"

    def footer(self) -> str:
        if self.fmt == "json":
            return "\n]\n" if self.count else "]\n"
        return ""
