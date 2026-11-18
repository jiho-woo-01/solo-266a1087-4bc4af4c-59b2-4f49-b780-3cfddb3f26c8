from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable

# A new session starts only when the gap between *adjacent* clicks exceeds
# this. A gap of exactly SESSION_GAP keeps both clicks in the same session.
SESSION_GAP = timedelta(minutes=30)


def compute_sessions(clicks: Iterable[tuple[datetime, str]]) -> list[dict]:
    """Group one user's clicks into sessions.

    ``clicks`` yields ``(ts, page)`` pairs with tz-aware UTC timestamps.
    Clicks are ordered by timestamp (ties broken by page so the output is
    deterministic across rebuilds); same-timestamp and duplicate clicks are
    all kept in the page sequence. Returns one dict per session with
    ``start``/``end`` (ISO-8601 UTC), the ordered ``pages`` and the click
    count.
    """
    ordered = sorted(clicks, key=lambda c: (c[0], c[1]))
    sessions: list[dict] = []
    current: dict | None = None
    for ts, page in ordered:
        if current is None or ts - current["end"] > SESSION_GAP:
            current = {"start": ts, "end": ts, "pages": [page]}
            sessions.append(current)
        else:
            current["end"] = ts
            current["pages"].append(page)
    return [
        {
            "start": s["start"].astimezone(timezone.utc).isoformat(),
            "end": s["end"].astimezone(timezone.utc).isoformat(),
            "pages": list(s["pages"]),
            "clicks": len(s["pages"]),
        }
        for s in sessions
    ]
