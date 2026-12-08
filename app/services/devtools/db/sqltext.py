"""Pure SQL text helpers for the database console: statement splitting, classification, the read-only guard,
{{placeholder}} filling with proper literal quoting, and the auto-LIMIT wrapper. No I/O, no database.

The splitter follows psql's lexing rules closely enough to find statement boundaries: '' strings (E'' with
backslash escapes), "identifiers", $tag$ dollar quotes $tag$, -- and nested /* */ comments. A backslash outside
of those starts a psql meta-command, which runs to the end of the line.
"""

from __future__ import annotations

import datetime as _dt
import json
import re

READ_FIRST = {"select", "with", "values", "table"}
WRITE_FIRST = {"insert", "update", "delete", "merge", "copy", "truncate", "lock", "call", "do"}
DDL_FIRST = {"create", "alter", "drop", "grant", "revoke", "comment", "reindex", "vacuum", "analyze", "analyse",
             "cluster", "refresh", "security", "import", "discard", "load", "notify", "listen", "unlisten"}
SESSION_FIRST = {"set", "reset", "begin", "start", "commit", "rollback", "end", "savepoint", "release", "abort",
                 "show", "prepare", "execute", "deallocate", "checkpoint", "fetch", "declare", "close", "move"}
_WRITE_WORDS = {"insert", "update", "delete", "merge"}
# psql meta-commands that only describe things (no files, no shell, no variables, no output redirection)
_META_OK = re.compile(r"^\\(d[A-Za-z]{0,3}[+S]{0,2}|l\+?|list\+?|conninfo|encoding|timing)(?=\s|$)")
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_]\w*)\s*(?::([^}]*))?\}\}")
_NUMBER = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?$")
_IDENT = r'(?:"[^"]+"|[A-Za-z_][\w$]*)'
_IN_LIST = re.compile(r"\bin\s*\(\s*$", re.I)
_TABLE = re.compile(rf"\b(?:from|into|update|join|table)\s+({_IDENT}(?:\.{_IDENT})?)", re.I)


class SqlTextError(ValueError):
    pass


def split(text: str) -> list[dict]:
    """[{text, words, meta}] — text without the trailing ';', words lower-cased outside strings/comments."""
    out: list[dict] = []
    buf: list[str] = []
    words: list[str] = []
    i, n = 0, len(text)

    def flush():
        s = "".join(buf).strip()
        if s and words:
            out.append({"text": s, "words": list(words), "meta": False})
        buf.clear()
        words.clear()

    while i < n:
        c = text[i]
        two = text[i:i + 2]
        if two == "--":
            j = text.find("\n", i)
            j = n if j < 0 else j
            buf.append(text[i:j]); i = j
        elif two == "/*":
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth += 1; j += 2
                elif text.startswith("*/", j):
                    depth -= 1; j += 2
                else:
                    j += 1
            buf.append(text[i:j]); i = j
        elif c == "'":
            escape = i > 0 and text[i - 1] in "eE" and (i < 2 or not (text[i - 2].isalnum() or text[i - 2] == "_"))
            j = i + 1
            while j < n:
                if escape and text[j] == "\\":
                    j += 2; continue
                if text[j] == "'":
                    if text.startswith("''", j):
                        j += 2; continue
                    break
                j += 1
            buf.append(text[i:j + 1]); i = j + 1
            words.append("'")
        elif c == '"':
            j = text.find('"', i + 1)
            while j >= 0 and text.startswith('""', j):
                j = text.find('"', j + 2)
            j = n - 1 if j < 0 else j
            buf.append(text[i:j + 1]); words.append(text[i + 1:j].lower()); i = j + 1
        elif c == "$" and (m := re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", text[i:])) and not (i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_")):
            tag = m.group(0)
            j = text.find(tag, i + len(tag))
            j = n if j < 0 else j + len(tag)
            buf.append(text[i:j]); words.append("$$"); i = j
        elif c == ";":
            flush(); i += 1
        elif c == "\\":
            j = text.find("\n", i)
            j = n if j < 0 else j
            line = text[i:j].strip()
            if "".join(buf).strip() and words:
                raise SqlTextError("psql backslash commands must be on their own line (end the SQL before it with ;)")
            buf.clear(); words.clear()
            out.append({"text": line, "words": [], "meta": True})
            i = j
        elif c.isalpha() or c == "_":
            m = re.match(r"[A-Za-z_][\w$]*", text[i:])
            words.append(m.group(0).lower()); buf.append(m.group(0)); i += len(m.group(0))
        else:
            if not c.isspace():
                words.append(c)
            buf.append(c); i += 1
    flush()
    return out


def kind(stmt: dict) -> str:
    if stmt["meta"]:
        return "meta"
    w = stmt["words"]
    first = w[0] if w else ""
    if first == "(":
        first = next((x for x in w if x.isalpha()), "")
    if first in READ_FIRST:
        if first == "with" and _WRITE_WORDS & set(w):
            return "write"
        if "into" in w and first == "select":
            return "write"  # SELECT … INTO new_table
        return "select"
    if first == "explain":
        return "explain"
    if first in WRITE_FIRST:
        return "write"
    if first in DDL_FIRST:
        return "ddl"
    if first in SESSION_FIRST:
        return "session"
    return "other"


def overall_kind(stmts: list[dict]) -> str:
    if len(stmts) == 1:
        return kind(stmts[0])
    kinds = {kind(s) for s in stmts}
    for k in ("ddl", "write"):
        if k in kinds:
            return f"script ({len(stmts)} statements, {k})"
    return f"script ({len(stmts)} statements)"


def check_meta(stmt: dict) -> None:
    line = stmt["text"]
    if not _META_OK.match(line) or "`" in line or "\\" in line[1:] or "|" in line:
        cmd = line.split()[0] if line.split() else line
        raise SqlTextError(f"psql command {cmd} is not allowed here — only describe commands (\\d, \\dt, \\l, …)")


_TXN_CONTROL = {"begin", "start", "commit", "rollback", "end", "abort", "checkpoint"}
# functions that switch the session to read-write, reach other connections or touch server files / processes —
# looked for in the raw text (dollar-quoted bodies and strings included), so building a name by concatenation in a
# DO body or an EXECUTE string does not get past it either
_RO_FORBIDDEN_RAW = re.compile(
    r"set_config|read_only|read\s+write|session\s+characteristics|pg_cancel_backend|pg_terminate_backend|dblink"
    r"|lo_export|lo_import|pg_read_file|pg_read_binary_file|pg_ls_dir|pg_stat_file|pg_file_write"
    r"|pg_reload_conf|pg_rotate_logfile|pg_switch_wal|pg_promote", re.I)


def _copy_problem(stmt: dict) -> str | None:
    """COPY may only talk to the client (TO STDOUT / FROM STDIN) — never a server file or a server-side program."""
    w = stmt["words"]
    if "program" in w:
        return "COPY … PROGRAM runs a command on the database server — not allowed here"
    for i, x in enumerate(w):
        if x in ("to", "from") and i + 1 < len(w) and w[i + 1] == "'":
            return "COPY to / from a server file is not allowed — use COPY … TO STDOUT or the Export button"
    if "stdout" not in w and "stdin" not in w:
        return "COPY must use TO STDOUT / FROM STDIN — use the Export button for files"
    return None


def read_only_guard(stmts: list[dict], allow_writes: bool, *, explain: bool = False) -> None:
    """Static checks before a run. The real read-only protection is the transaction psql runs in (pg.build_script:
    BEGIN READ ONLY + a snapshot, so it can no longer be switched to read-write); this refuses everything that could
    leave or weaken that transaction, every write / DDL statement, DO / CALL (arbitrary server-side code), and
    server-file / process functions. With allow_writes only psql meta-commands and COPY to server files/programs
    are checked."""
    for s in stmts:
        if s["meta"]:
            check_meta(s)
            continue
        k = kind(s)
        first = next((x for x in s["words"] if x.isalpha()), "")
        if first == "copy":
            problem = _copy_problem(s)
            if problem:
                raise SqlTextError(problem)
        if allow_writes:
            continue
        w = s["words"]
        if first in ("do", "call"):
            raise SqlTextError(f"{first.upper()} runs server-side code — tick “Allow writes” to run it")
        if first in _TXN_CONTROL or (first in ("prepare", "commit", "rollback") and "prepared" in w) \
                or w[:2] == ["prepare", "transaction"]:
            raise SqlTextError("read-only session: transaction control (BEGIN / COMMIT / ROLLBACK / END) is not "
                               "allowed — every run is one read-only transaction")
        if first in ("reset", "discard") and (w[1:2] in (["all"], ["session"]) or first == "discard"):
            raise SqlTextError("read-only session: RESET ALL / DISCARD are not allowed")
        m = _RO_FORBIDDEN_RAW.search(s["text"])
        if m:
            what = m.group(0).lower()
            if what in ("pg_cancel_backend", "pg_terminate_backend"):
                raise SqlTextError("cancelling or terminating backends needs “Allow writes”")
            raise SqlTextError(f"read-only session: “{m.group(0)}” is not allowed without “Allow writes”")
        if not explain and k in ("write", "ddl", "other"):
            raise SqlTextError(f"read-only session: this is a {k} statement — tick “Allow writes” to run it")


def can_wrap(stmts: list[dict]) -> bool:
    if len(stmts) != 1 or stmts[0]["meta"] or kind(stmts[0]) != "select":
        return False
    w = stmts[0]["words"]
    if _WRITE_WORDS & set(w) or "into" in w:
        return False
    for a, b in zip(w, w[1:]):
        if a == "for" and b in ("update", "share", "no", "key"):
            return False
    return True


def wrap_limit(stmt_text: str, limit: int) -> str:
    return f"SELECT * FROM (\n{stmt_text}\n) AS _eu LIMIT {int(limit)}"


def table_of(stmt_text: str) -> str:
    no_comments = re.sub(r"--[^\n]*|/\*.*?\*/", " ", stmt_text, flags=re.S)
    m = _TABLE.search(no_comments)
    return m.group(1)[:120] if m else ""


# ---------------------------------------------------------------- placeholders
def _builtin(name: str):
    now = _dt.datetime.now()
    return {"today": now.strftime("%Y-%m-%d"), "now": now.strftime("%Y-%m-%d %H:%M:%S")}.get(name)


def _param(params: dict, name: str, default):
    raw = params.get(name) if params else None
    vtype = "auto"
    if isinstance(raw, dict) and "value" in raw:
        vtype, raw = raw.get("type") or "auto", raw.get("value")
    if raw is None or raw == "":
        b = _builtin(name)
        if b is not None:
            return b, "text"
        if default is not None:
            return default, "auto"
        raise SqlTextError(f"no value for {{{{{name}}}}}")
    return raw, vtype


def _items(value) -> list:
    if isinstance(value, list):
        return value
    text = str(value).strip()
    if text.startswith("["):
        try:
            v = json.loads(text)
            if isinstance(v, list):
                return v
        except ValueError:
            pass
    return [x.strip() for x in re.split(r"[,\n]", text) if x.strip()]


def sql_literal(value, vtype: str = "auto") -> str:
    if vtype == "raw":
        return str(value)
    if vtype == "list":
        items = _items(value)
        if not items:
            raise SqlTextError("empty list")
        numeric = all(isinstance(x, (int, float)) and not isinstance(x, bool) or _NUMBER.match(str(x)) for x in items)
        return ", ".join(str(x) if numeric else sql_literal(str(x), "text") for x in items)
    if vtype == "number":
        if not _NUMBER.match(str(value).strip()):
            raise SqlTextError(f"not a number: {str(value)[:40]}")
        return str(value).strip()
    if vtype == "text":
        return "'" + str(value).replace("'", "''") + "'"
    # auto
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return sql_literal(value, "list")
    s = str(value)
    return s if _NUMBER.match(s) else sql_literal(s, "text")


def fill_sql(text: str, params: dict | None) -> str:
    def rep(m: re.Match) -> str:
        value, vtype = _param(params or {}, m.group(1), m.group(2))
        quoted = m.start() > 0 and text[m.start() - 1] == "'" and text[m.end():m.end() + 1] == "'"
        if quoted:  # '{{name}}' — the quotes are already there
            return str(value).replace("'", "''")
        if vtype == "auto" and isinstance(value, str) and _IN_LIST.search(text[:m.start()]) \
                and text[m.end():].lstrip().startswith(")"):
            vtype = "list"  # IN ({{ids}}) — a comma / newline separated value is a list
        return sql_literal(value, vtype)
    return _PLACEHOLDER.sub(rep, text)


def json_literal(value, vtype: str = "auto") -> str:
    if vtype == "raw":
        return str(value)
    if vtype == "list":
        return json.dumps([_auto_json(x) for x in _items(value)], ensure_ascii=False)
    if vtype == "number":
        if not _NUMBER.match(str(value).strip()):
            raise SqlTextError(f"not a number: {str(value)[:40]}")
        return str(value).strip()
    if vtype == "text":
        return json.dumps(str(value), ensure_ascii=False)
    return json.dumps(_auto_json(value), ensure_ascii=False)


def _auto_json(v):
    if isinstance(v, str):
        s = v.strip()
        if _NUMBER.match(s):
            return json.loads(s)
        if s in ("true", "false", "null"):
            return json.loads(s)
        return v
    return v


def fill_json(text: str, params: dict | None) -> str:
    """Placeholders in Mongo shell / JSON text: values JSON-encoded; inside existing quotes only escaped."""
    def rep(m: re.Match) -> str:
        value, vtype = _param(params or {}, m.group(1), m.group(2))
        before, after = text[m.start() - 1:m.start()], text[m.end():m.end() + 1]
        if before and before == after and before in "'\"":
            return json.dumps(str(value), ensure_ascii=False)[1:-1].replace("'", "\\'")
        return json_literal(value, vtype)
    return _PLACEHOLDER.sub(rep, text)


def has_placeholders(text: str) -> bool:
    return bool(_PLACEHOLDER.search(text or ""))
