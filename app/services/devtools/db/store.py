"""Saved database connections and the per-connection run history (both JSON files under data/devtools/).

Connection URIs (and therefore passwords) live only in ``db_connections.json`` (owner-only permissions, data/ is
git-ignored). Everything the API returns goes through :func:`masked` — scheme, hosts, port, user and database,
never the password or the raw URI. Env-file connections store the path and variable name only; the file is read
each time a connection is used.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qsl, unquote

from app.core import config
from app.core.platform import O_BINARY, chmod_private, fchmod_private

from .envfile import POSTGRES_VARS, EnvFileError, read_env
from app.core.postgres import REQUIRED as PG_REQUIRED

KINDS = ("postgres", "mongo")
ENV_TAGS = ("", "local", "staging", "prod")
SOURCES = ("uri", "env_file")
HISTORY_PER_CONN = 300
APP_NAME = "everyday-utility"

_lock = threading.RLock()


class ConnError(ValueError):
    """Bad connection definition / unresolvable connection (message is safe to show: no secrets)."""


# ---------------------------------------------------------------- files
def _dir() -> Path:
    return config.DATA_DIR / "devtools"


def _conn_path() -> Path:
    return _dir() / "db_connections.json"


def _history_path() -> Path:
    return _dir() / "db_history.json"


def _read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError):
        return fallback


def _write_json(path: Path, data) -> None:
    """Atomic, owner-only write: temp file in the same folder, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        chmod_private(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY, 0o600)
    try:
        fchmod_private(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        chmod_private(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- URIs
def split_uri(uri: str) -> dict:
    """postgresql:// / mongodb:// / mongodb+srv:// URI -> parts (hosts may be a comma list, sockets percent-encoded)."""
    uri = (uri or "").strip()
    if "://" not in uri:
        raise ConnError("not a connection URI (expected scheme://…)")
    scheme, rest = uri.split("://", 1)
    cut = min([i for i in (rest.find("/"), rest.find("?")) if i >= 0], default=len(rest))
    netloc, tail = rest[:cut], rest[cut:]
    userinfo, _, hostpart = netloc.rpartition("@")
    user, _, password = userinfo.partition(":")
    path, _, query = tail.partition("?")
    hosts = []
    for item in filter(None, hostpart.split(",")):
        if item.startswith("["):  # [ipv6]:port
            host, _, port = item[1:].partition("]")
            port = port.lstrip(":")
        elif item.count(":") == 1:
            host, port = item.split(":")
        else:
            host, port = item, ""
        hosts.append((unquote(host), port))
    return {"scheme": scheme.lower(), "user": unquote(user), "password": unquote(password), "hosts": hosts,
            "database": unquote(path.lstrip("/")), "params": dict(parse_qsl(query, keep_blank_values=True))}


def _check_uri(kind: str, uri: str) -> None:
    parts = split_uri(uri)
    scheme = parts["scheme"].split("+")[0] if kind == "postgres" else parts["scheme"]
    ok = ("postgresql", "postgres") if kind == "postgres" else ("mongodb", "mongodb+srv")
    if scheme not in ok:
        raise ConnError(f"a {kind} URI starts with {ok[0]}://" + (" or mongodb+srv://" if kind == "mongo" else ""))
    if not parts["hosts"] and not parts["params"].get("host"):
        raise ConnError("the URI has no host")


def _mask_uri(uri: str) -> dict:
    try:
        p = split_uri(uri)
    except ConnError:
        return {"problem": "invalid URI"}
    hosts = [(f"[{h}]" if ":" in h else h) + (f":{port}" if port else "") for h, port in p["hosts"]] or [p["params"].get("host", "")]
    return {"scheme": p["scheme"], "hosts": hosts, "user": p["user"], "database": p["database"],
            "password_set": bool(p["password"]),
            "options": sorted(k for k in p["params"] if "pass" not in k.lower() and "secret" not in k.lower())}


# ---------------------------------------------------------------- connections
def _all() -> list[dict]:
    data = _read_json(_conn_path(), [])
    return data if isinstance(data, list) else []


def _clean(payload: dict, existing: dict | None = None) -> dict:
    kind = payload.get("kind") or (existing or {}).get("kind")
    if kind not in KINDS:
        raise ConnError("kind must be postgres or mongo")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ConnError("give the connection a name")
    if len(name) > 80:
        raise ConnError("name is too long (80 characters max)")
    env_tag = payload.get("env_tag") or ""
    if env_tag not in ENV_TAGS:
        raise ConnError("env tag must be local, staging, prod or empty")
    source = payload.get("source") or "uri"
    if source not in SOURCES:
        raise ConnError("source must be uri or env_file")
    out = {"id": (existing or {}).get("id") or uuid.uuid4().hex[:12], "name": name, "kind": kind, "env_tag": env_tag,
           "source": source, "uri": "", "env_file": "", "env_var": "",
           "default_db": str(payload.get("default_db") or "").strip(), "notes": str(payload.get("notes") or "")[:2000],
           "created": (existing or {}).get("created") or time.time(), "updated": time.time()}
    if source == "uri":
        uri = str(payload.get("uri") or "").strip()
        if not uri and existing and existing.get("source") == "uri" and existing.get("kind") == kind:
            uri = existing.get("uri", "")  # blank in the edit form = keep the saved URI
        if not uri:
            raise ConnError("enter the connection URI")
        _check_uri(kind, uri)
        out["uri"] = uri
    else:
        env_file = str(payload.get("env_file") or "").strip()
        env_var = str(payload.get("env_var") or "").strip()
        if not env_file:
            raise ConnError("pick the env / credentials file")
        if not env_var:
            raise ConnError("pick the variable that holds the connection")
        if env_var == POSTGRES_VARS and kind != "postgres":
            raise ConnError("POSTGRES_* variables only describe a Postgres connection")
        if not Path(env_file).expanduser().is_file():
            raise ConnError(f"file not found: {env_file}")
        out["env_file"], out["env_var"] = str(Path(env_file).expanduser()), env_var
    return out


def list_connections() -> list[dict]:
    with _lock:
        return [masked(c) for c in _all()]


def get(conn_id: str) -> dict:
    for c in _all():
        if c.get("id") == conn_id:
            return c
    raise KeyError(conn_id)


def create(payload: dict) -> dict:
    with _lock:
        conns = _all()
        c = _clean(payload)
        conns.append(c)
        _write_json(_conn_path(), conns)
        return masked(c)


def update(conn_id: str, payload: dict) -> dict:
    with _lock:
        conns = _all()
        for i, c in enumerate(conns):
            if c.get("id") == conn_id:
                conns[i] = _clean(payload, c)
                _write_json(_conn_path(), conns)
                return masked(conns[i])
    raise KeyError(conn_id)


def delete(conn_id: str) -> bool:
    with _lock:
        conns = _all()
        keep = [c for c in conns if c.get("id") != conn_id]
        if len(keep) == len(conns):
            return False
        _write_json(_conn_path(), keep)
        clear_history(conn_id)
        return True


def masked(c: dict) -> dict:
    out = {k: c.get(k, "") for k in ("id", "name", "kind", "env_tag", "source", "default_db", "notes")}
    if c.get("source") == "uri":
        out["target"] = _mask_uri(c.get("uri", ""))
    else:
        out["env_file"], out["env_var"] = c.get("env_file", ""), c.get("env_var", "")
        try:
            env = read_env(c["env_file"])
            names = PG_REQUIRED + ("POSTGRES_PORT", "POSTGRES_PASSWORD") if c.get("env_var") == POSTGRES_VARS else (c["env_var"],)
            out["env_status"] = {n: bool(env.get(n)) for n in names}
        except (EnvFileError, KeyError) as e:
            out["env_status"] = {}
            out["problem"] = str(e)
    return out


def label(c: dict) -> str:
    return f"{c.get('name')} ({c.get('kind')}, {c.get('env_tag') or 'no env'})"


# ---------------------------------------------------------------- resolving to something we can connect with
def _uri_for(c: dict) -> str:
    if c.get("source") == "uri":
        return c.get("uri", "")
    try:
        env = read_env(c["env_file"])
    except EnvFileError as e:
        raise ConnError(str(e)) from e
    value = env.get(c.get("env_var", ""), "")
    if not value:
        raise ConnError(f"{c.get('env_var')} is not set in {c.get('env_file')}")
    return value


def pg_target(c: dict, database: str | None = None) -> tuple[dict, list[str]]:
    """(PG* environment for psql, secrets to scrub from messages). PGOPTIONS is added by the caller."""
    secrets: list[str] = []
    if c.get("source") == "env_file" and c.get("env_var") == POSTGRES_VARS:
        try:
            env = read_env(c["env_file"])
        except EnvFileError as e:
            raise ConnError(str(e)) from e
        missing = [k for k in PG_REQUIRED if not env.get(k)]
        if missing:
            raise ConnError(f"{c['env_file']}: missing {', '.join(missing)}")
        pg = {"PGHOST": env["POSTGRES_HOST"], "PGPORT": env.get("POSTGRES_PORT") or "5432", "PGUSER": env["POSTGRES_USER"],
              "PGPASSWORD": env.get("POSTGRES_PASSWORD", ""), "PGDATABASE": env["POSTGRES_DB"]}
    else:
        uri = _uri_for(c)
        secrets.append(uri)
        try:
            p = split_uri(uri)
        except ConnError as e:
            raise ConnError(f"{c.get('env_var') or 'URI'}: {e}") from e
        if p["scheme"].split("+")[0] not in ("postgresql", "postgres"):
            raise ConnError("that variable does not hold a postgresql:// URI")
        params = p["params"]
        hosts = p["hosts"]
        pg = {"PGHOST": params.get("host") or ",".join(h for h, _ in hosts),
              "PGPORT": params.get("port") or ",".join(port or "5432" for _, port in hosts) or "5432",
              "PGUSER": params.get("user") or p["user"], "PGPASSWORD": params.get("password") or p["password"],
              "PGDATABASE": params.get("dbname") or p["database"] or "postgres"}
        for key, var in (("sslmode", "PGSSLMODE"), ("sslrootcert", "PGSSLROOTCERT"), ("sslcert", "PGSSLCERT"),
                         ("sslkey", "PGSSLKEY"), ("target_session_attrs", "PGTARGETSESSIONATTRS"),
                         ("gssencmode", "PGGSSENCMODE"), ("channel_binding", "PGCHANNELBINDING")):
            if params.get(key):
                pg[var] = params[key]
        if not pg["PGUSER"]:
            pg.pop("PGUSER")
    if c.get("default_db"):
        pg["PGDATABASE"] = c["default_db"]
    if database:
        pg["PGDATABASE"] = database
    if pg.get("PGPASSWORD"):
        secrets.append(pg["PGPASSWORD"])
    else:
        pg.pop("PGPASSWORD", None)
    return pg, secrets


def mongo_target(c: dict) -> tuple[str, str, list[str]]:
    """(URI, default database or '', secrets to scrub)."""
    uri = _uri_for(c)
    try:
        p = split_uri(uri)
    except ConnError as e:
        raise ConnError(f"{c.get('env_var') or 'URI'}: {e}") from e
    if p["scheme"] not in ("mongodb", "mongodb+srv"):
        raise ConnError("that variable does not hold a mongodb:// URI")
    secrets = [uri] + ([p["password"]] if p["password"] else [])
    return uri, c.get("default_db") or p["database"], secrets


def scrub(message: str, secrets: list[str]) -> str:
    """Remove secret values and anything shaped like a URI with credentials from an error message."""
    msg = str(message or "")
    for s in sorted(filter(None, secrets), key=len, reverse=True):
        if len(s) >= 3:
            msg = msg.replace(s, "***")
    msg = re.sub(r"([a-z+]+://)[^\s/@'\"]*@", r"\1***@", msg, flags=re.I)
    msg = re.sub(r"(password\s*=\s*)\S+", r"\1***", msg, flags=re.I)
    return msg[:4000]


# ---------------------------------------------------------------- history
def add_history(entry: dict) -> None:
    with _lock:
        data = _read_json(_history_path(), {})
        if not isinstance(data, dict):
            data = {}
        items = data.setdefault(entry["conn_id"], [])
        items.append(entry)
        del items[:-HISTORY_PER_CONN]
        try:
            _write_json(_history_path(), data)
        except OSError:
            pass


def history(conn_id: str | None) -> list[dict]:
    data = _read_json(_history_path(), {})
    if not isinstance(data, dict):
        return []
    if conn_id:
        return list(reversed(data.get(conn_id, [])))
    return sorted((e for items in data.values() for e in items), key=lambda e: e.get("ts", 0), reverse=True)[:HISTORY_PER_CONN]


def clear_history(conn_id: str | None) -> int:
    with _lock:
        data = _read_json(_history_path(), {})
        if not isinstance(data, dict):
            data = {}
        if conn_id:
            n = len(data.pop(conn_id, []))
        else:
            n = sum(len(v) for v in data.values())
            data = {}
        _write_json(_history_path(), data)
        return n
