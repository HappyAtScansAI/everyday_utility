"""Assessment uuid parsing for pasted text: newlines, commas, spaces, semicolons; quotes / brackets stripped.

Only canonical 8-4-4-4-12 hex uuids pass (case-insensitive, normalised to lower case); everything else is reported.
"""

from __future__ import annotations

import re

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SPLIT_RE = re.compile(r"[\s,;]+")
_EDGE = "\"'`[](){}<>"
MAX_UUIDS = 500


def valid_uuid(value: str) -> bool:
    return bool(UUID_RE.match((value or "").lower()))


def parse_uuids(text: str) -> dict:
    """-> {"uuids": [...], "rejected": [...], "rejected_count": n, "duplicates": n, "too_many": bool}"""
    uuids: list[str] = []
    seen: set[str] = set()
    rejected: list[str] = []
    rejected_count = 0
    duplicates = 0
    for raw in _SPLIT_RE.split(text or ""):
        token = raw.strip(_EDGE)
        if not token:
            continue
        value = token.lower()
        if not valid_uuid(value):
            rejected_count += 1
            if raw[:80] not in rejected:
                rejected.append(raw[:80])
            continue
        if value in seen:
            duplicates += 1
            continue
        seen.add(value)
        uuids.append(value)
    return {"uuids": uuids, "rejected": rejected[:50], "rejected_count": rejected_count, "duplicates": duplicates,
            "too_many": len(uuids) > MAX_UUIDS, "max": MAX_UUIDS}
