"""Dates shown to players, independent of the most recent download attempt."""
import math
import time

import data


def describe(label, fetched_at, max_age, error=None, now=None):
    now = time.time() if now is None else now
    if fetched_at is None or (type(fetched_at) in (int, float) and math.isfinite(fetched_at) and fetched_at <= 0):
        return f"{label}: нет даты данных", True
    if not data.valid_stamp(fetched_at, now):
        return f"{label}: неверная дата данных", True
    try:
        date = time.strftime("%d.%m %H:%M", time.localtime(fetched_at))
    except (OSError, OverflowError, ValueError):
        return f"{label}: неверная дата данных", True
    old = now - fetched_at > max_age
    note = " · обновление недоступно" if error else " · устарели" if old else ""
    return f"{label}: {date}{note}", old or bool(error)


def pro_summary(raw, now=None):
    now = time.time() if now is None else now
    heroes = raw.get("heroes") if isinstance(raw, dict) else None
    rows = [entry for positions in (heroes.values() if isinstance(heroes, dict) else ())
            if isinstance(positions, dict) for entry in positions.values()]
    stale = sum(not isinstance(entry, dict) or not data.valid_stamp(entry.get("fetched_at"), now)
                or now - entry["fetched_at"] > 8 * 86400 for entry in rows)
    return f"Раскачки: {len(rows)} позиций, устарели {stale}"
