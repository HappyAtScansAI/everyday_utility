"""Reading connection details out of ``.env`` files and ``export KEY=VALUE`` credential scripts — never sourced.

Two styles are understood, line by line (later lines win):

* ``export KEY=VALUE`` (the aicdb ``*credentials*.sh`` scripts, same result as app.core.postgres.read_env_file)
* plain ``KEY=VALUE`` (python-dotenv style): ``'single'`` quotes are literal, ``"double"`` quotes understand
  ``\\n \\" \\\\ \\$`` escapes, unquoted values end at `` #`` comments; ``$VAR`` / ``${VAR}`` refer to keys defined
  earlier in the same file (no access to the process environment).

Values stay on the server: the API only ever returns variable names and whether they are set.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.core.postgres import REQUIRED as PG_REQUIRED, read_env_file

MAX_BYTES = 1024 * 1024
_KEY = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s?(.*)$")
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
# variable names offered in the connection form
_INTERESTING = re.compile(r"URL|URI|MONGO|POSTGRES|PG|DATABASE|DB|DSN", re.I)
POSTGRES_VARS = "POSTGRES_*"  # env_var value meaning: build the connection from POSTGRES_HOST/PORT/USER/PASSWORD/DB


class EnvFileError(ValueError):
    pass


def _expand(value: str, env: dict) -> str:
    return _VAR.sub(lambda m: env.get(m.group(1) or m.group(2), ""), value)


def _value(raw: str, env: dict) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    q = raw[0]
    if q == "'":
        end = raw.find("'", 1)
        return raw[1:end] if end > 0 else raw[1:]
    if q == '"':
        out, i = [], 1
        while i < len(raw):
            c = raw[i]
            if c == "\\" and i + 1 < len(raw):
                nxt = raw[i + 1]
                out.append({"n": "\n", "t": "\t", "r": "\r"}.get(nxt, nxt) if nxt in 'ntr"\\$`' else "\\" + nxt)
                i += 2
                continue
            if c == '"':
                break
            if c == "$":  # expand here so an escaped \$ stays literal
                m = _VAR.match(raw, i)
                if m:
                    out.append(env.get(m.group(1) or m.group(2), ""))
                    i = m.end()
                    continue
            out.append(c)
            i += 1
        return "".join(out)
    # unquoted: an inline comment starts at whitespace + '#'
    raw = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
    return _expand(raw, env)


def parse_env_text(text: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _KEY.match(line)
        if m:
            env[m.group(1)] = _value(m.group(2), env)
    return env


def read_env(path: str | Path) -> dict[str, str]:
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise EnvFileError(f"file not found: {p}")
    try:
        if p.stat().st_size > MAX_BYTES:
            raise EnvFileError(f"{p} is larger than 1 MB — not an env file?")
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise EnvFileError(f"cannot read {p}: {e.strerror or e}") from e
    env = parse_env_text(text)
    try:
        # the export-script rules of the inference pipeline win for the lines they understand
        env.update(read_env_file(p))
    except (OSError, ValueError):
        pass
    return env


def variable_names(path: str | Path) -> dict:
    """Names worth offering in the connection form, with set/empty flags — never the values."""
    env = read_env(path)
    names = [{"name": k, "set": bool(v)} for k, v in env.items() if _INTERESTING.search(k)]
    return {
        "path": str(Path(str(path)).expanduser()),
        "variables": names,
        "total": len(env),
        "postgres_vars": {k: bool(env.get(k)) for k in (*PG_REQUIRED, "POSTGRES_PORT", "POSTGRES_PASSWORD")},
        "postgres_vars_complete": all(env.get(k) for k in PG_REQUIRED),
    }
