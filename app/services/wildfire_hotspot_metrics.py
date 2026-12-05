"""Published FIRMS hotspot counts per event, cached by the event's last sync (finding C-7).

Counting hotspots reads the JSON ``stats`` of every published row to classify confidence.
With hundreds of thousands of rows (712,648 on staging, 877 MB) one list request spent
0.45-2 s in that single aggregation. The rows change only when
``wildfire_hotspot_service`` synchronises an event, and that sync always ends by setting
``disaster_events.hotspot_last_synced_at``. The cache key therefore includes that timestamp:
a sync in any process produces a new key, so a cached count is never served for data that
changed. The TTL only bounds memory and protects against manual database edits.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models.wildfire_hotspot import WildfireHotspot

TTL_SECONDS = 3600.0
MAX_ENTRIES = 4096

_lock = threading.Lock()
_cache: dict[tuple[int, str], tuple[float, int, int]] = {}


def _key(event: Any) -> tuple[int, str]:
    synced = getattr(event, "hotspot_last_synced_at", None)
    return int(event.id), synced.isoformat() if synced is not None else "never"


def clear() -> None:
    with _lock:
        _cache.clear()


def published_counts(db: Session, events: Iterable[Any]) -> dict[int, tuple[int, int]]:
    """``{event_id: (published hotspots, high-confidence hotspots)}`` from ``wildfire_hotspots``.

    Events without published rows map to ``(0, 0)``. One grouped query covers every event
    whose count is not cached for its current sync timestamp.
    """
    keys = {int(event.id): _key(event) for event in events}
    if not keys:
        return {}
    now = time.monotonic()
    result: dict[int, tuple[int, int]] = {}
    with _lock:
        for event_id, key in keys.items():
            hit = _cache.get(key)
            if hit is not None and now - hit[0] < TTL_SECONDS:
                result[event_id] = (hit[1], hit[2])
    missing = [event_id for event_id in keys if event_id not in result]
    if missing:
        confidence = func.lower(func.coalesce(
            WildfireHotspot.stats["confidence_category"].as_string(),
            WildfireHotspot.stats["confidence_label"].as_string(),
            "",
        ))
        fresh = {event_id: (0, 0) for event_id in missing}
        for event_id, total, high in db.execute(
            select(WildfireHotspot.event_id, func.count(), func.count().filter(confidence == "high"))
            .where(WildfireHotspot.event_id.in_(missing), WildfireHotspot.is_published.is_(True))
            .group_by(WildfireHotspot.event_id)
        ):
            fresh[int(event_id)] = (int(total), int(high or 0))
        with _lock:
            if len(_cache) + len(fresh) > MAX_ENTRIES:
                _cache.clear()
            for event_id, (total, high) in fresh.items():
                _cache[keys[event_id]] = (now, total, high)
        result.update(fresh)
    return result
