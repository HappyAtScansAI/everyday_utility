"""Remembered tokens, only when the user ticks "Remember on this computer" — one per kind:
  score -> data/ai_score/token        (Authorization for the score API)
  aicdb -> data/ai_score/aicdb_token  (AICDB: images + the rule explainer)
Owner-only files in the git-ignored data folder. Never logged, never audited, never returned — only a masked preview."""

from __future__ import annotations

import os
from pathlib import Path

from app.core import config
from app.core.platform import O_BINARY, chmod_private, fchmod_private

MAX_LEN = 16_384
MIN_LEN = 8


def clean(value: str | None) -> str:
    """Strip whitespace and an optional leading 'Bearer '."""
    t = (value or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    return t


def plausible(token: str) -> bool:
    return MIN_LEN <= len(token) <= MAX_LEN and not any(c in token for c in "\r\n\0")


def preview(token: str) -> str:
    if not token:
        return ""
    return f"{token[:4]}…{token[-4:]}" if len(token) >= 12 else "••••"


KINDS = {"score": "token", "aicdb": "aicdb_token"}


def path(kind: str = "score") -> Path:
    return config.DATA_DIR / "ai_score" / KINDS[kind]


def load(kind: str = "score") -> str:
    try:
        return clean(path(kind).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ""


def save(token: str, kind: str = "score") -> str:
    token = clean(token)
    if not token:
        raise ValueError("empty token")
    if not plausible(token):
        raise ValueError("that does not look like a token")
    p = path(kind)
    p.parent.mkdir(parents=True, exist_ok=True)
    chmod_private(p.parent, 0o700)
    tmp = p.with_name(f".{p.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_BINARY, 0o600)
    try:
        fchmod_private(fd, 0o600)
        os.write(fd, token.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, p)
    chmod_private(p, 0o600)
    return token


def forget(kind: str = "score") -> bool:
    p = path(kind)
    existed = p.exists()
    p.unlink(missing_ok=True)
    return existed


def status(kind: str = "score") -> dict:
    t = load(kind)
    return {"saved": bool(t), "preview": preview(t)}
