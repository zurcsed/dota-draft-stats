"""Keep independent, validated copies of the published feed on our server.

Rebuild stale statistics from STRATZ and the local Valve export when Pages falls behind.
The local hybrid builds and draft prediction files are monitored only.
Run: python feed_mirror.py --to /opt/dota-collector/public
"""
import argparse
import json
import time
from pathlib import Path

import build_feed
from build_feed import read_stats
import builds
import dark_carnival
import data
import draft_prediction
import freshness
import protracker
import stratz

PRO_MAX_AGE = 8 * 86400
PRO_FILE_MAX_AGE = 48 * 3600


def rebuild_stats(folder, have_at, now):
    valve = data.load_valve(folder / "valve_stats.json", now)
    if build_feed.valve_problem({"valve": valve}, now) or not stratz.token():
        raise ValueError("local statistics inputs unavailable")
    started = time.time()
    raw = data.collect(local_valve=valve)
    done_now = now + max(0.0, time.time() - started)
    if raw.get("source") != "stratz" or build_feed.valve_problem(raw, done_now):
        raise ValueError("incomplete local statistics")
    return data.save_newer(build_feed.compact_stats(raw), folder / "stats.json", have_at,
                           lambda path: read_stats(path, done_now), strict=True, public=True, now=done_now)


def check_positions(row, items, pro, now):
    positions = {(hero, role): entry for hero, roles in (pro or {}).get("heroes", {}).items()
                 for role, entry in roles.items()}
    stale = sum(not isinstance(entry, dict) or not data.valid_stamp(entry.get("fetched_at"), now)
                or now - entry["fetched_at"] > PRO_MAX_AGE for entry in positions.values())
    row["stale_positions"] = stale
    expected = {(hero, role) for hero, roles in items["heroes"].items() for role in roles} if items else None
    missing = len(expected - positions.keys()) if items else None
    row["missing_positions"] = missing
    row["extra_positions"] = len(positions.keys() - expected) if items else None
    row["incomplete"] = bool(pro and pro.get("incomplete"))
    missing_warn = bool(expected) and missing > max(15, int(len(expected) * 0.10))
    if row["incomplete"]:
        row["message"] += " · сбор не завершён"
    if stale:
        row["message"] += f" · устарели {stale} поз."
    if missing_warn:
        row["message"] += f" · нет {missing} поз."
    row["warning"] |= row["incomplete"] or bool(stale) or missing_warn


def last_rebuild(path, now=None):
    try:
        stamp = json.loads(path.read_text(encoding="utf-8")).get("stats_rebuilt_at")
        return stamp if data.valid_stamp(stamp, now) else None
    except (OSError, ValueError, AttributeError):
        return None


def mirror(folder, now=None):
    fixed_now = now
    now = time.time() if fixed_now is None else fixed_now
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "health.json"
    errors = {}
    for name, version, loader in (("stats", data.CACHE_FORMAT, lambda p: read_stats(p, now)),
                                   ("builds", builds.FORMAT, lambda p: builds.load(p, now)),
                                   ("dark_carnival", dark_carnival.FORMAT,
                                    lambda p: dark_carnival.load_published(p, now))):
        path = folder / (name + ".json")
        have = loader(path)
        stamp = have.fetched_at if name == "stats" and have else (have or {}).get("fetched_at") or 0
        try:
            data.download_newer(data.FEED_URL.rsplit("/", 1)[0] + "/" + name + ".json",
                                path, version, stamp, loader, strict=True, https_only=True, public=True,
                                min_stamp=now - 2 * build_feed.RUN_EVERY if name == "stats" else None, now=now)
        except Exception as e:
            errors[name] = type(e).__name__
    if fixed_now is None:
        now = time.time()
    stats = read_stats(folder / "stats.json", now)
    rebuilt_at = None
    if "stats" in errors or not stats or now - stats.fetched_at > 2 * build_feed.RUN_EVERY:
        # During one outage, throttle only successful local rebuilds. A healthy Pages read resets the timer.
        previous = last_rebuild(target, now)
        if (previous and 0 <= now - previous < build_feed.RUN_EVERY and stats
                and 0 <= now - stats.fetched_at < build_feed.RUN_EVERY):
            rebuilt_at = previous
            errors.pop("stats", None)
        else:
            try:
                saved = rebuild_stats(folder, stats.fetched_at if stats else 0, now)
                if fixed_now is None:
                    now = time.time()
                stats = read_stats(folder / "stats.json", now)
                if saved is not True or not stats or not 0 <= now - stats.fetched_at < build_feed.RUN_EVERY:
                    raise ValueError("local statistics were not refreshed")
                rebuilt_at = now
                errors.pop("stats", None)
            except Exception as e:
                errors["stats"] = type(e).__name__
    items = builds.load(folder / "builds.json", now)
    pro = protracker.load(folder / "protracker.json", now=now)
    carnival = dark_carnival.load_published(folder / "dark_carnival.json", now)
    model = draft_prediction.load_weekly(folder / draft_prediction.FILENAME, now)
    local_valve = data.load_valve(folder / "valve_stats.json", now)
    checks = []
    for name, stamp, age in (("stats", stats.fetched_at if stats else None, 36 * 3600),
                              ("builds", (items or {}).get("fetched_at"), 48 * 3600),
                              ("protracker", (pro or {}).get("fetched_at"), PRO_FILE_MAX_AGE),
                              ("draft_prediction", model.fetched_at if model else None, 36 * 3600),
                              ("dark_carnival", (carnival or {}).get("fetched_at"), 36 * 3600),
                              ("valve_stats", (local_valve or {}).get("to"), build_feed.VALVE_FRESH_HOURS * 3600)):
        text, warning = freshness.describe(name, stamp, age, errors.get(name), now)
        checks.append({"name": name, "fetched_at": stamp, "warning": warning, "message": text})
        if name == "stats":
            if rebuilt_at is not None:
                checks[-1]["fallback"] = True
                checks[-1]["message"] += " · локальный пересчёт"
            if stats and build_feed.valve_problem({"valve": stats.valve}, now):
                checks[-1]["valve_warning"] = True
                checks[-1]["warning"] = True
                checks[-1]["message"] += " · нет свежих данных Valve"
        elif name == "protracker":
            check_positions(checks[-1], items, pro, now)
        elif name == "valve_stats" and build_feed.valve_problem({"valve": local_valve}, now):
            checks[-1]["warning"] = True
    checked_at = time.time() if fixed_now is None else fixed_now
    health = {"checked_at": checked_at, "warning": any(row["warning"] for row in checks),
              "files": checks, "protracker": freshness.pro_summary(pro, now)}
    if rebuilt_at is not None:
        health["stats_rebuilt_at"] = rebuilt_at
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(health, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.chmod(0o644)
    tmp.replace(target)
    print(json.dumps(health), flush=True)
    return not health["warning"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--to", type=Path, required=True)
    raise SystemExit(0 if mirror(parser.parse_args().to) else 1)
