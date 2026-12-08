"""Registry of running console requests so POST /cancel/{request_id} can stop them (psql process / Mongo client)."""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from typing import Callable

_lock = threading.Lock()
_running: dict[str, Callable[[], None]] = {}
_cancelled: set[str] = set()
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Cancelled(RuntimeError):
    pass


@contextmanager
def track(request_id: str | None):
    """Context for one run; use ``.set(cancel_fn)`` once the cancellable resource exists."""
    rid = request_id if request_id and _ID.match(request_id) else None

    class Handle:
        def set(self, fn: Callable[[], None]) -> None:
            if rid:
                with _lock:
                    _running[rid] = fn
                    pre_cancelled = rid in _cancelled
                if pre_cancelled:
                    fn()

        @property
        def cancelled(self) -> bool:
            return bool(rid) and rid in _cancelled

    try:
        yield Handle()
    finally:
        if rid:
            with _lock:
                _running.pop(rid, None)
                _cancelled.discard(rid)


def cancel(request_id: str) -> bool:
    with _lock:
        fn = _running.get(request_id)
        if fn:
            _cancelled.add(request_id)
    if not fn:
        return False
    try:
        fn()
    except Exception:  # noqa: BLE001 - best effort
        pass
    return True


def running() -> list[str]:
    with _lock:
        return list(_running)
