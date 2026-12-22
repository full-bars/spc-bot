"""Dedup keys for products whose numbers restart every calendar year."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

# Numbers stored before keys carried a year belong to this year.
_LEGACY_YEAR = 2026
# In January a number this high was issued in December: a new year's numbering
# (watches, mesoscale discussions) cannot have got this far yet.
_JANUARY_MAX = 400


def yearly_key(number: str, now: Optional[datetime] = None) -> str:
    """Return the key under which watch or MD ``number`` is remembered."""
    now = now or datetime.now(timezone.utc)
    year = now.year
    if now.month == 1 and number.isdigit() and int(number) > _JANUARY_MAX:
        year -= 1
    return number if year <= _LEGACY_YEAR else f"{year}:{number}"


def warning_event_id(vtec_id: str, now: Optional[datetime] = None) -> str:
    """Archive id for a warning event. VTEC numbers restart every year."""
    year = (now or datetime.now(timezone.utc)).year
    return f"NWS:WARN:{vtec_id}" if year <= _LEGACY_YEAR else f"NWS:WARN:{year}:{vtec_id}"
