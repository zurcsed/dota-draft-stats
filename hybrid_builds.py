"""Role builds from up to 14 days (patch-aware) of Divine 1+ to ~8500 MMR games via STRATZ, Valve and OpenDota.

Only anonymized observations are cached. A failed or incomplete run leaves the public file intact.
"""
import argparse
import http.client
import json
import math
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from contextlib import closing
from itertools import groupby, islice, zip_longest
from pathlib import Path

import builds
import paths
import protracker
import stratz

DAY = 86400
WINDOW = 14 * DAY
NEGATIVE_RECHECK = 24 * 3600
BATCH = 20
OPENDOTA_HERO_BATCH = 12
RUN_DEADLINE = 25 * 60
DAILY_LIMIT = 1600  # includes all retries and restarts on the same UTC day
RUN_REQUEST_LIMIT = 400
TARGET_GAMES = 15  # minimum usable games per role to publish
COLLECTION_TARGET = 100  # targeted per-hero sampling goal for rare roles
TARGET_WINDOW_MATCHES = 70_000
STEADY_RUN_BUDGET = 75
PATCH_MIN_GAMES = 200
BULK_LAG = 12 * 3600
BULK_STALE_AGE = 48 * 3600
BULK_DAY_LIMIT = 4000
MAX_BULK_EXPLORER_CALLS = 6
OPENDOTA_CHUNK_DAYS = 7
DB_FILE = paths.CACHE / "hybrid_builds.sqlite"
MMR_FILE = paths.CACHE / "mmr_pilot.sqlite"
LAYOUT = paths.BUNDLED / "assets" / "talent_layout.json"
EXPLORER = "https://api.opendota.com/api/explorer"
EXPLORER_PAUSE = 10.1  # Explorer costs 10 of the 60 free units per minute (odota/core, svc/web.ts).
EXCLUDED_ITEMS = {42, 43, 45, 46, 84, 218, 241, 286}  # wards, courier, free teleport, shared tango
ATTRIBUTES = {730, 5002, 5690}
STARTING_GOLD = 600
LATER_WINDOW = 60
INVOKER_ORBS = {5370, 5371, 5372}
SUB_ABILITIES = {
    5489: 5485,  # wisp_tether_break -> wisp_tether
    1502: 1498,  # kez_falcon_rush -> kez_echo_slash
    1503: 1499,  # kez_talon_toss -> kez_grappling_claw
    1504: 1500,  # kez_shodo_sai -> kez_kazurai_katana
    1506: 1501,  # kez_ravens_veil -> kez_raptor_dance
    5510: 5509,  # troll_warlord_whirling_axes_melee -> troll_warlord_whirling_axes_ranged
}
BEASTMASTER_RAZORBACK = 7230
BEASTMASTER_RAPTOR = 7231
SLOTS = [f"item{i}" for i in range(6)] + [f"backPack{i}" for i in range(3)]
# itemPurchases contains the same purchase events without the one-replay-per-query restriction.
MATCH_FIELDS = ("id rank lobbyType gameMode didRadiantWin gameVersionId startDateTime durationSeconds players { "
                "heroId position variant isVictory abilities { abilityId level time isTalent } "
                "stats { itemPurchases { itemId time } inventoryReport { "
                + " ".join(slot + " { itemId }" for slot in SLOTS) + " } } }")


def talent_trees(catalog, layout=LAYOUT):
    """Valve stores the right choice first. Prefer the verified UI order for matching trees."""
    verified = json.loads(layout.read_text(encoding="utf-8"))
    trees = {}
    for hero in catalog["heroes"]:
        slots = catalog["talents"][hero]
        tree = verified.get(str(hero), [])
        # Some STRATZ constants use an older ID for the very same internal talent name.
        names = lambda ids: sorted(catalog["abilities"].get(i, [""])[0] for i in ids)
        if not tree or names(tree) != names(slots):
            tree = [slots[i ^ 1] for i in range(len(slots))]
        if len(set(tree)) != 8 or len(tree) != 8 or not all(i in catalog["abilities"] for i in tree):
            raise ValueError(f"invalid talent tree for hero {hero}")
        trees[hero] = tree
    return trees


def _valid_order(order, tree):
    if len(order) != 10 or not all(order):
        return False
    counts, tiers = Counter(), Counter()
    for idx, aid in enumerate(order):
        counts[aid] += 1
        if aid in tree:
            tier = tree.index(aid) // 2
            tiers[tier] += 1
            if counts[aid] > 1 or tiers[tier] > 1:
                return False
        else:
            limit = 7 if aid in INVOKER_ORBS else 4
            if counts[aid] > limit:
                return False
            if aid not in INVOKER_ORBS and counts[aid] > (idx // 2) + 1:
                return False
    return True


def ability_picks(events, tree, abilities):
    """Retain the first ten legal points and only the first choice on each talent tier."""
    valid = [e for e in (events or [])
             if isinstance(e, dict) and type(e.get("time")) in (int, float) and math.isfinite(e["time"])]
    valid.sort(key=lambda e: (e["time"], e["level"] if type(e.get("level")) is int else -1))
    points, choices, seen, norm_seen, corrupt = [], {}, {}, set(), False
    for event in valid:
        ev_time = event["time"]
        level = event.get("level")
        if type(level) is int and level < 0:
            continue
        raw_aid = event.get("abilityId")
        if type(raw_aid) is not int:
            points.append(None)
            continue
        aid = SUB_ABILITIES[raw_aid] if raw_aid in SUB_ABILITIES and SUB_ABILITIES[raw_aid] in abilities else raw_aid
        if aid in tree:
            choices.setdefault(tree.index(aid) // 2, aid)
            tkey = (aid, "talent")
            if tkey in seen:
                if seen[tkey] != ev_time and len(points) < 10:
                    corrupt = True
                continue
            seen[tkey] = ev_time
            points.append(aid)
            continue
        if aid in ATTRIBUTES or aid not in abilities or event.get("isTalent") or abilities[aid][2]:
            # Unknown picks and stat bonuses have no skill icon. Never shift point 11 to level 10.
            points.append(None)
            continue
        if type(level) is int and level >= 4 and aid not in INVOKER_ORBS:
            # Free bonus level (e.g. Winter Wyvern's Eldwurm's Edda), not a spent skill point.
            continue
        if type(level) is int:
            key = (raw_aid, level)
            if key in seen:
                if seen[key] == ev_time:
                    continue
                if raw_aid == BEASTMASTER_RAZORBACK and BEASTMASTER_RAPTOR in abilities:
                    # STRATZ emits ID 7230 for both Razorback (7230) and Raptor (7231), so we
                    # cannot distinguish which summon came first; remap the second pick at the same level.
                    alt = (BEASTMASTER_RAPTOR, level)
                    if alt in seen:
                        if seen[alt] != ev_time and len(points) < 10:
                            corrupt = True
                        continue
                    aid, key = BEASTMASTER_RAPTOR, alt
                else:
                    if len(points) < 10:
                        corrupt = True
                    continue
            seen[key] = ev_time
            norm_key = (aid, level, ev_time)
            if norm_key in norm_seen:
                continue
            norm_seen.add(norm_key)
        points.append(aid)
    order = points[:10]
    return (order if not corrupt and _valid_order(order, tree) else []), list(choices.values())


def starting_items(player, items):
    """Reconcile purchases at/before the horn with the first inventory (including duplicates)."""
    stats = player.get("stats") if isinstance(player.get("stats"), dict) else {}
    playback = player.get("playbackData") if isinstance(player.get("playbackData"), dict) else {}
    purchases = stats.get("itemPurchases") or playback.get("purchaseEvents") or []
    if not isinstance(purchases, list):
        purchases = []
    bought, later = Counter(), set()
    for event in purchases:
        if not isinstance(event, dict) or event.get("itemId") not in items:
            continue
        ev_time = event.get("time")
        if type(ev_time) not in (int, float) or not math.isfinite(ev_time):
            continue
        if ev_time <= 0:
            bought[event["itemId"]] += 1
        elif ev_time <= LATER_WINDOW:
            later.add(event["itemId"])
    reports = stats.get("inventoryReport")
    if not bought or not isinstance(reports, list) or not reports or not isinstance(reports[0], dict):
        return []  # cannot distinguish sold/refunded items without the opening snapshot
    result, required, total_cost = [], Counter(), 0
    for slot in SLOTS:
        cell = reports[0].get(slot)
        item = cell.get("itemId") if isinstance(cell, dict) else None
        if item is None or item in EXCLUDED_ITEMS:
            continue
        if item not in items:
            return []
        name, _, cost, parts, *_ = items[item]
        if not cost or name.startswith("item_recipe_"):
            continue
        total_cost += cost
        if total_cost > STARTING_GOLD:
            return []
        if item in bought:
            required[item] += 1
        elif parts and item not in later and all(part in items and part in bought for part in parts):
            part_counts = Counter(parts)
            parts_cost = sum(items[part][2] * count for part, count in part_counts.items())
            if cost > parts_cost:
                recipe_name = "item_recipe_" + name.removeprefix("item_")
                recipe_id = next((iid for iid, info in items.items() if info[0] == recipe_name), None)
                if recipe_id is None or recipe_id not in bought:
                    return []
                required[recipe_id] += 1
            required.update(part_counts)
        else:
            return []  # e.g. inventory sampled after a later purchase
        result.append(item)
    # Repeated pregame events can be incomplete. Reject ambiguous extras when an early buy is known.
    if any(required[item] > bought[item] for item in required.keys() & later):
        return []
    return sorted(result)


def observations(match, catalog, trees):
    """Extract anonymous samples once per match. Positions are STRATZ's actual roles."""
    players = match.get("players")
    if not isinstance(players, list):
        return
    for player in players:
        if not isinstance(player, dict):
            continue
        hero = player.get("heroId")
        pos = stratz.POSITIONS.get(player.get("position"))
        variant, win = player.get("variant"), player.get("isVictory")
        if hero not in trees or not pos or type(variant) is not int or type(win) is not bool:
            continue
        order, talents = ability_picks(player.get("abilities"), trees[hero], catalog["abilities"])
        start = starting_items(player, catalog["items"])
        if order or start or talents:
            yield hero, pos, variant, int(win), order, start, talents


def _rate(wins, games):
    return round(wins / games, 6) if games else None


def summarize(rows, tree, abilities, now, items=None, min_games=1, *, days=None):
    """Use a single dominant facet for all three tables, including their denominators."""
    if not rows:
        return None
    variants = Counter(row[0] for row in rows)
    variant = min(variants, key=lambda v: (-variants[v], v))
    rows = [row for row in rows if row[0] == variant]
    orders, starts, picks = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    for _, win, order, start, talents, _, _ in rows:
        if order:
            orders[tuple(order)][win] += 1
        if start:
            starts[tuple(start)][win] += 1
        for aid in talents:
            picks[aid][win] += 1

    def cost_of(seq):
        if not items:
            return 0
        return sum((items.get(i) or (None, None, 0))[2] or 0 for i in seq)

    def top(table, count, *, by_cost=False):
        candidates = list(table.items())
        if min_games >= 2:
            candidates = [(k, v) for k, v in candidates if v.total() >= 2] or candidates
        return sorted(
            candidates,
            key=lambda pair: (-pair[1].total(), -pair[1][1], -(cost_of(pair[0]) if by_cost else 0), pair[0]),
        )[:count]

    skill_games = sum(stats.total() for stats in orders.values())
    start_games = sum(stats.total() for stats in starts.values())
    skills = ([{"order": list(order), "games": stats.total(), "wins": stats[1],
                "win_rate": _rate(stats[1], stats.total()), "share": _rate(stats.total(), skill_games)}
               for order, stats in top(orders, protracker.TOP_ORDERS)]
              if skill_games >= min_games else [])
    start = ([{"items": list(seq), "games": stats.total(), "win_rate": _rate(stats[1], stats.total())}
              for seq, stats in top(starts, protracker.TOP_STARTS, by_cost=True)]
             if start_games >= min_games else [])
    talents = []
    if len(rows) >= min_games and any(picks[aid] for aid in tree):
        for index, level in enumerate((10, 15, 20, 25)):
            pair = tree[2 * index:2 * index + 2]
            count = sum(picks[aid].total() for aid in pair)
            options = [{"ability": aid, "name": abilities[aid][1], "games": picks[aid].total(),
                        "win_rate": _rate(picks[aid][1], picks[aid].total()),
                        "share": _rate(picks[aid].total(), count) or 0} for aid in pair]
            talents.append({"level": level, "options": options})
    patch = max((r[5] for r in rows if type(r[5]) is int), default=None)
    latest = max((r[6] for r in rows if type(r[6]) in (int, float) and math.isfinite(r[6])), default=None)
    return {"games": len(rows), "win_rate": _rate(sum(r[1] for r in rows), len(rows)),
            "skill_games": skill_games, "start_games": start_games,
            "variant": variant, "skills": skills, "start": start, "talents": talents, "items": [],
            "days": WINDOW // DAY if days is None else days, "patch": patch, "latest_match_at": latest,
            "fetched_at": now, "v": protracker.ITEM_VERSION}


class BudgetExceeded(Exception):
    pass


class RunBudgetExceeded(BudgetExceeded):
    pass


class ExplorerDailyLimit(Exception):
    def __init__(self, partial=()):
        super().__init__("OpenDota Explorer daily limit reached")
        self.partial = list(partial)


def init_db(db, now):
    db.execute("PRAGMA cache_size = -4000")
    db.execute("PRAGMA temp_store = FILE")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS requests(day INTEGER PRIMARY KEY, used INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS games(
            id INTEGER PRIMARY KEY, started INTEGER, checked INTEGER NOT NULL, source TEXT NOT NULL,
            final INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS samples(
            game INTEGER, hero INTEGER, pos INTEGER, variant INTEGER, win INTEGER,
            skills TEXT, items TEXT, talents TEXT, patch INTEGER, PRIMARY KEY(game, hero));
        CREATE INDEX IF NOT EXISTS role ON samples(hero, pos);
        CREATE INDEX IF NOT EXISTS games_started ON games(started);
    """)
    cols = {row[1] for row in db.execute("PRAGMA table_info(games)")}
    if "final" not in cols:
        db.execute("ALTER TABLE games ADD COLUMN final INTEGER NOT NULL DEFAULT 0")
    with db:
        db.execute("DELETE FROM games WHERE coalesce(started, checked) < ?", (now - WINDOW,))
        db.execute("DELETE FROM samples WHERE game NOT IN (SELECT id FROM games)")
        db.execute("DELETE FROM requests WHERE day < ?", (now // DAY - 7,))


class Client:
    def __init__(self, db, limit=DAILY_LIMIT, run_limit=None):
        self.db = db
        self.limit = limit
        self.run_limit = run_limit
        self.calls = 0

    def used(self):
        row = self.db.execute("SELECT used FROM requests WHERE day=?", (int(time.time()) // DAY,)).fetchone()
        return row[0] if row else 0

    def remaining(self):
        daily_left = max(0, self.limit - self.used())
        if self.run_limit is None:
            return daily_left
        return min(daily_left, max(0, self.run_limit - self.calls))

    def reserve(self):
        # Commit the reservation before the network call. Interrupted runs cannot reset the budget.
        if self.run_limit is not None and self.calls >= self.run_limit:
            raise RunBudgetExceeded
        if self.calls:
            time.sleep(stratz.REQUEST_PAUSE)
        day = int(time.time()) // DAY
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO requests VALUES (?,0)", (day,))
            if not self.db.execute("UPDATE requests SET used=used+1 WHERE day=? AND used<?",
                                   (day, self.limit)).rowcount:
                raise BudgetExceeded
        self.calls += 1

    def query(self, query):
        for attempt in range(3):
            answer = stratz._post(query, retries=3, before_request=self.reserve)
            if not stratz._busy(answer):
                break
            if attempt < 2:
                time.sleep(stratz.BUSY_PAUSE)
        result = answer.get("data") if isinstance(answer, dict) else None
        if not isinstance(result, dict) or not result or (answer.get("errors") and not any(result.values())):
            raise stratz.StratzError("no usable GraphQL response")
        return result


def batches(values, size):
    iterator = iter(values)
    while batch := list(islice(iterator, size)):
        yield batch


def _parse_int(value):
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text.startswith("-") else text
        if digits and digits.isascii() and digits.isdigit():
            return int(text)
    return None


def guide_ids(client, jobs, now):
    matches = {}
    for batch in batches(jobs, 10):
        fields = [f"h{h}p{p}: guide(heroId: {h}, positionId: POSITION_{p}, take: 50) "
                  "{ guides { matchId match { rank startDateTime } } }" for h, p in batch]
        answers = client.query("{ heroStats { " + " ".join(fields) + " } }").get("heroStats") or {}
        for groups in answers.values():
            for group in groups or []:
                for row in (group or {}).get("guides") or []:
                    if not isinstance(row, dict):
                        continue
                    meta = row.get("match") if isinstance(row.get("match"), dict) else {}
                    mid, rank, started = row.get("matchId"), meta.get("rank"), meta.get("startDateTime")
                    if (type(mid) is int and mid > 0 and type(rank) is int and 73 <= rank <= 80
                            and type(started) in (int, float) and math.isfinite(started)
                            and now - WINDOW <= started <= now):
                        matches[mid] = rank
    return sorted(matches, key=lambda mid: (matches[mid], mid), reverse=True)


def valve_ids(path, now):
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            rows = db.execute(
                "SELECT match_id FROM matches WHERE mmr BETWEEN 7000 AND 8499 AND seen_at BETWEEN ? AND ? "
                "AND (started_at IS NULL OR started_at>=?) "
                "ORDER BY mmr DESC, seen_at DESC",
                (now - WINDOW, now - 90 * 60, now - WINDOW),
            )
            return [mid for (mid,) in rows]
    except sqlite3.Error:
        return []


def _valve_stale_ids(path, now):
    if not path.is_file():
        return set()
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            rows = db.execute(
                "SELECT match_id FROM matches WHERE mmr BETWEEN 7000 AND 8499 AND seen_at BETWEEN ? AND ? "
                "AND (started_at IS NULL OR started_at>=?) AND coalesce(started_at, seen_at)<=?",
                (now - WINDOW, now - 90 * 60, now - WINDOW, now - NEGATIVE_RECHECK),
            )
            return {mid for (mid,) in rows}
    except sqlite3.Error:
        return set()


def priority_candidates(live, seen, remaining, guides=()):
    """Reserve half the requests for thin roles and prioritize unbiased Valve games."""
    limit = max(0, remaining // 2) * BATCH
    live = list(dict.fromkeys(mid for mid in live if mid not in seen))
    selected = [(mid, "valve") for mid in live[:limit]]
    if len(selected) < limit and guides:
        known = seen.union(mid for mid, _ in selected)
        extra = list(dict.fromkeys(mid for mid in guides if mid not in known))
        selected.extend((mid, "guide") for mid in extra[:limit - len(selected)])
    return selected


def _explorer_query(sql):
    request = urllib.request.Request(EXPLORER + "?" + urllib.parse.urlencode({"sql": sql}),
                                     headers={"User-Agent": "dota-draft-helper"})
    delay = EXPLORER_PAUSE
    for attempt in range(3):
        time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=35) as resp:
                payload = json.load(resp)
            if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
                raise ValueError("unexpected OpenDota Explorer payload")
            return payload["rows"]
        except urllib.error.HTTPError as exc:
            # Explorer reports a database read timeout as 400, even for a valid query.
            if exc.code == 400:
                try:
                    error = json.loads(exc.read(1024))
                except (OSError, http.client.HTTPException, ValueError):
                    error = None
                if not isinstance(error, dict) or error.get("err") not in (
                        "Error: Query read timeout", "error: canceling statement due to statement timeout"):
                    raise
            elif exc.code != 429 and not 500 <= exc.code < 600:
                raise
            if exc.code == 429:
                remaining = (exc.headers or {}).get("X-Rate-Limit-Remaining-Day", "").strip()
                if remaining.removeprefix("-").isdigit() and int(remaining) < 10:
                    raise ExplorerDailyLimit from exc
            if attempt == 2:
                raise
            delay = max(EXPLORER_PAUSE, stratz._retry_pause(exc, default=61 if exc.code == 429 else 10))
        except (OSError, http.client.HTTPException, ValueError):
            if attempt == 2:
                raise
            delay = EXPLORER_PAUSE


def opendota_bulk_ids(now, needed, seen=(), *, max_calls=MAX_BULK_EXPLORER_CALLS,
                      day_limit=BULK_DAY_LIMIT, deadline=None, min_start=None):
    """Fetch unbiased Divine 1+ (match_id, start_time) pairs day-by-day backward, over-fetching 2x to prefer higher ranks."""
    if needed <= 0 or max_calls <= 0 or day_limit <= 0:
        return []
    window_start = int(now - WINDOW)
    if type(min_start) in (int, float) and math.isfinite(min_start):
        window_start = max(window_start, int(min_start))
    window_end = int(now - BULK_LAG)
    if window_end < window_start:
        return []
    seen_set = seen if isinstance(seen, (set, frozenset)) else set(seen)
    unseen = {}
    calls = 0
    day_end = window_end
    while day_end >= window_start and calls < max_calls and len(unseen) < needed * 2:
        if deadline is not None and time.monotonic() >= deadline:
            break
        day_start = max(window_start, day_end - DAY + 1)
        sql = ("SELECT match_id, start_time, avg_rank_tier FROM public_matches "
               "WHERE lobby_type = 7 AND game_mode = 22 AND duration >= 900 AND avg_rank_tier >= 70 "
               f"AND start_time BETWEEN {day_start} AND {day_end} "
               f"ORDER BY start_time DESC LIMIT {int(day_limit)}")
        try:
            rows = _explorer_query(sql)
        except ExplorerDailyLimit as exc:
            ordered = [(mid, started) for _, started, mid in sorted(unseen.values(), reverse=True)][:needed]
            raise ExplorerDailyLimit(ordered) from exc
        calls += 1
        for row in rows:
            if not isinstance(row, dict):
                continue
            started = _parse_int(row.get("start_time"))
            rank = _parse_int(row.get("avg_rank_tier"))
            mid = _parse_int(row.get("match_id"))
            if started is None or rank is None or mid is None or mid <= 0:
                continue
            if window_start <= started <= window_end and rank >= 70 and mid not in seen_set and mid not in unseen:
                unseen[mid] = (rank, started, mid)
        day_end = day_start - 1
    return [(mid, started) for _, started, mid in sorted(unseen.values(), reverse=True)][:needed]


def _opendota_hero_sql(hero, chunk_days, end, per_day):
    return " UNION ALL ".join(
        "(SELECT match_id, start_time, avg_rank_tier FROM public_matches "
        "WHERE lobby_type = 7 AND game_mode = 22 AND duration >= 900 AND avg_rank_tier >= 70 "
        f"AND start_time BETWEEN {day} AND {min(day + DAY - 1, end)} "
        f"AND ({int(hero)} = ANY(radiant_team) OR {int(hero)} = ANY(dire_team)) "
        f"ORDER BY start_time DESC LIMIT {per_day})" for day in chunk_days)


def opendota_ids(hero, now, limit=800, *, min_start=None):
    # A full-window sort times out on popular heroes. Bound each daily scan in <=7-day Explorer chunks.
    if limit <= 0:
        return []
    start, end = int(now - WINDOW), int(now - 3 * 3600)
    has_min_start = type(min_start) in (int, float) and math.isfinite(min_start)
    if has_min_start:
        start = max(start, int(min_start))
    if end < start:
        return []
    days = list(range(start, end + 1, DAY))
    if not days:
        return []
    chunks = [days[max(0, i - OPENDOTA_CHUNK_DAYS):i] for i in range(len(days), 0, -OPENDOTA_CHUNK_DAYS)]
    groups = [[] for _ in days]
    recent = []
    valid_count = 0

    def ingest(rows):
        nonlocal valid_count
        for row in rows:
            if not isinstance(row, dict):
                continue
            started = _parse_int(row.get("start_time"))
            rank = _parse_int(row.get("avg_rank_tier"))
            mid = _parse_int(row.get("match_id"))
            if started is None or rank is None or mid is None or mid <= 0:
                continue
            if start <= started <= end and rank >= 70:
                group = recent if started > now - 12 * 3600 else groups[(started - start) // DAY]
                group.append((rank, started, mid))
                valid_count += 1

    def finalize():
        daily = [sorted(group, reverse=True) for group in reversed(groups)]
        ordered = [row for batch in zip_longest(*daily) for row in batch if row]
        if has_min_start:
            ordered = sorted(recent, reverse=True) + ordered
        else:
            ordered.extend(sorted(recent, reverse=True))
        return list(dict.fromkeys(mid for _, _, mid in ordered))[:limit]

    for idx, chunk in enumerate(chunks):
        if idx > 0 and valid_count >= limit // 2:
            break
        per_day = (limit + len(chunk) - 1) // len(chunk)
        sql = _opendota_hero_sql(hero, chunk, end, per_day)
        try:
            rows = _explorer_query(sql)
        except ExplorerDailyLimit as exc:
            if valid_count:
                raise ExplorerDailyLimit(finalize()) from exc
            raise
        except (OSError, http.client.HTTPException, ValueError):
            if idx > 0 and valid_count:
                break
            raise
        ingest(rows)
    return finalize()


def _rank_ok(source, rank):
    if source == "guide":
        return type(rank) is int and 73 <= rank <= 80
    if source == "valve":
        return rank is None or (type(rank) is int and 70 <= rank <= 80)
    return type(rank) is int and 70 <= rank <= 80


def cache_game(db, mid, match, source, catalog, trees, now, *, stale=False):
    match = match if isinstance(match, dict) else None
    started = match.get("startDateTime") if match else None
    duration = match.get("durationSeconds") if match else None
    patch = match.get("gameVersionId") if match else None
    if (match and match.get("id") == mid
            and type(started) in (int, float) and math.isfinite(started)
            and now - WINDOW <= started <= now
            and type(match.get("didRadiantWin")) is bool
            and type(duration) in (int, float) and math.isfinite(duration) and duration >= 900
            and match.get("lobbyType") == "RANKED"
            and match.get("gameMode") == "ALL_PICK_RANKED"
            and _rank_ok(source, match.get("rank"))):
        samples = list(observations(match, catalog, trees))
    else:
        samples = []
    if not samples:
        prev = db.execute("SELECT checked, final FROM games WHERE id=? AND started IS NULL", (mid,)).fetchone()
        permanent = bool(stale or (prev and (prev[1] or now - prev[0] >= NEGATIVE_RECHECK)))
        if not permanent and match and match.get("id") == mid:
            if ((type(started) in (int, float) and math.isfinite(started) and started <= now - NEGATIVE_RECHECK)
                    or (match.get("lobbyType") is not None and match.get("lobbyType") != "RANKED")
                    or (match.get("gameMode") is not None and match.get("gameMode") != "ALL_PICK_RANKED")
                    or (type(duration) in (int, float) and math.isfinite(duration) and duration < 900)
                    or (match.get("rank") is not None and not _rank_ok(source, match.get("rank")))):
                permanent = True
        checked_at = prev[0] if (prev and permanent) else now
        db.execute("INSERT OR REPLACE INTO games (id, started, checked, source, final) VALUES (?,NULL,?,?,?)",
                   (mid, checked_at, source, int(permanent)))
        return 0
    patch_val = patch if type(patch) is int else None
    db.execute("INSERT OR REPLACE INTO games (id, started, checked, source, final) VALUES (?,?,?,?,0)",
               (mid, started, now, source))
    db.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?)", [
        (mid, h, p, variant, win, json.dumps(order), json.dumps(start), json.dumps(talents), patch_val)
        for h, p, variant, win, order, start, talents in samples])
    return 1


def download(client, candidates, seen, catalog, trees, now, *, stale=(), deadline=None, max_requests=None):
    """Each match is looked up once even when several sources or heroes point to it."""
    def unique():
        for mid, source in candidates:
            if mid not in seen:
                seen.add(mid)
                yield mid, source

    received = tried = 0
    start_calls = client.calls
    iterator = unique()
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if max_requests is not None and client.calls - start_calls >= max_requests:
            break
        batch = list(islice(iterator, BATCH))
        if not batch:
            break
        fields = [f"m{mid}: match(id: {mid}) {{ {MATCH_FIELDS} }}" for mid, _ in batch]
        data = client.query("{ " + " ".join(fields) + " }")
        with client.db:
            for mid, source in batch:
                received += cache_game(client.db, mid, data.get(f"m{mid}"), source, catalog, trees, now,
                                       stale=mid in stale)
        tried += len(batch)
        if tried % 200 == 0:
            print(f"Received {received}/{tried} games, STRATZ requests today: {client.used()}", flush=True)
    return received, tried


def detect_active_patch(db, now, *, min_games=None):
    """Return (active_patch, earliest_started) when >=2 confirmed patches exist in WINDOW, else (None, None)."""
    threshold = PATCH_MIN_GAMES if min_games is None else min_games
    rows = db.execute(
        "SELECT s.patch, COUNT(DISTINCT s.game), MIN(g.started) "
        "FROM samples s JOIN games g ON s.game=g.id "
        "WHERE g.started BETWEEN ? AND ? AND s.patch IS NOT NULL "
        "GROUP BY s.patch",
        (now - WINDOW, now),
    ).fetchall()
    confirmed = [(patch, earliest) for patch, count, earliest in rows
                 if type(patch) is int and count >= threshold]
    if len(confirmed) < 2:
        return None, None
    return max(confirmed, key=lambda pair: pair[0])


def active_match_count(db, now, *, patch_min=None):
    if patch_min is None:
        return db.execute(
            "SELECT COUNT(*) FROM games WHERE started BETWEEN ? AND ? AND source != 'guide'",
            (now - WINDOW, now),
        ).fetchone()[0]
    return db.execute(
        "SELECT COUNT(DISTINCT s.game) FROM samples s JOIN games g ON s.game=g.id "
        "WHERE g.started BETWEEN ? AND ? AND g.source != 'guide' AND s.patch >= ?",
        (now - WINDOW, now, patch_min),
    ).fetchone()[0]


def role_counts(db, catalog, now, *, patch_min=None):
    """Fast SQL count of usable unbiased skill/start games per (hero, pos) on the dominant facet."""
    sql = ("SELECT s.hero, s.pos, s.variant, s.skills != '[]', s.items != '[]' "
           "FROM samples s CROSS JOIN games g ON s.game=g.id "
           "WHERE g.started BETWEEN ? AND ? AND g.source != 'guide'")
    params = [now - WINDOW, now]
    if patch_min is not None:
        sql += " AND s.patch >= ?"
        params.append(patch_min)
    sql += " ORDER BY s.hero, s.pos"
    heroes = {}
    cursor = db.execute(sql, params)
    for (hero, pos), rows in groupby(cursor, key=lambda r: r[:2]):
        if pos not in catalog["heroes"].get(hero, {}):
            continue
        by_variant = {}
        for _, _, variant, has_skill, has_start in rows:
            cell = by_variant.get(variant)
            if cell is None:
                by_variant[variant] = [1, int(bool(has_skill)), int(bool(has_start))]
            else:
                cell[0] += 1
                if has_skill:
                    cell[1] += 1
                if has_start:
                    cell[2] += 1
        best = min(by_variant, key=lambda v: (-by_variant[v][0], v))
        _, skill_g, start_g = by_variant[best]
        heroes.setdefault(hero, {})[pos] = {"skill_games": skill_g, "start_games": start_g}
    return heroes


def aggregate(db, catalog, trees, now, contributions=None, *, min_games=1, include_guide=False,
              patch_min=None, window_days=None):
    """Read one role at a time using INDEX role to bound memory without temp sorting."""
    heroes = {}
    sql = ("SELECT s.hero, s.pos, s.variant, s.win, s.skills, s.items, s.talents, s.patch, "
           "g.started, g.id, g.source "
           "FROM samples s CROSS JOIN games g ON s.game=g.id WHERE g.started BETWEEN ? AND ?")
    params = [now - WINDOW, now]
    if patch_min is not None:
        sql += " AND s.patch >= ?"
        params.append(patch_min)
    sql += " ORDER BY s.hero, s.pos"
    cursor = db.execute(sql, params)
    for (hero, pos), samples in groupby(cursor, key=lambda row: row[:2]):
        if pos not in catalog["heroes"].get(hero, {}):
            continue
        unbiased_rows, unbiased_sources = [], []
        guide_rows, guide_sources = [], []
        for _, _, variant, win, skills, items, talents, patch, started, mid, source in samples:
            order, start, picks = map(json.loads, (skills, items, talents))
            if not all(a in catalog["abilities"] for a in order) or any(a not in trees[hero] for a in picks):
                continue
            if order and not _valid_order(order, trees[hero]):
                order = []
            if not all(i in catalog["items"] for i in start):
                start = []
            if not (order or start or picks):
                continue
            row = (variant, win, order, start, picks, patch, started)
            if source == "guide":
                guide_rows.append(row)
                if contributions is not None:
                    guide_sources.append((variant, mid, source))
            else:
                unbiased_rows.append(row)
                if contributions is not None:
                    unbiased_sources.append((variant, mid, source))
        chosen_entry, chosen_sources = None, None
        if unbiased_rows:
            entry = summarize(unbiased_rows, trees[hero], catalog["abilities"], now,
                              catalog["items"], min_games=min_games, days=window_days)
            if entry and (entry["skills"] or entry["start"] or entry["talents"]):
                chosen_entry, chosen_sources = entry, unbiased_sources
        if include_guide and guide_rows and (
                chosen_entry is None or chosen_entry["skill_games"] < min_games
                or chosen_entry["start_games"] < min_games):
            entry = summarize(unbiased_rows + guide_rows, trees[hero], catalog["abilities"], now,
                              catalog["items"], min_games=min_games, days=window_days)
            if entry and (entry["skills"] or entry["start"] or entry["talents"]):
                chosen_entry, chosen_sources = entry, unbiased_sources + guide_sources
        if chosen_entry is not None:
            heroes.setdefault(hero, {})[pos] = chosen_entry
            if contributions is not None:
                contributions.update(
                    (mid, source) for facet, mid, source in chosen_sources if facet == chosen_entry["variant"])
    return heroes


def thin_roles(jobs, heroes, minimum=1):
    result = {}
    for h, p in jobs:
        row = heroes.get(h, {}).get(p, {})
        count = min(row.get("skill_games", 0), row.get("start_games", 0))
        if count < minimum:
            result[h, p] = count
    return result


def _sufficient_coverage(jobs, catalog, heroes):
    if not jobs or not heroes:
        return False
    covered = sum(1 for roles in heroes.values() for entry in roles.values()
                  if entry["skills"] and entry["start"])
    if len(jobs) < 10:
        return covered == len(jobs)
    covered_heroes = sum(1 for roles in heroes.values()
                         if any(entry["skills"] and entry["start"] for entry in roles.values()))
    return (covered >= math.ceil(len(jobs) * 0.9)
            and covered_heroes >= math.ceil(len(catalog["heroes"]) * 0.95))


def _budget_error(client):
    if getattr(client, "run_limit", None) is not None and client.calls >= client.run_limit and client.used() < client.limit:
        return RunBudgetExceeded()
    return BudgetExceeded()


def supplement(client, jobs, seen, catalog, trees, now, *, deadline=None, hero_batch=OPENDOTA_HERO_BATCH,
               patch_min=None, min_start=None, explorer_exhausted=False):
    candidates = {}
    exhausted = explorer_exhausted
    for target, extra in ((COLLECTION_TARGET, 40), (TARGET_GAMES, 60), (5, 100), (2, 160), (1, 300)):
        if deadline is not None and time.monotonic() >= deadline:
            print("OpenDota: soft deadline reached, proceeding to publish", flush=True)
            return
        remaining = client.remaining()
        if remaining <= 0:
            raise _budget_error(client)
        thin = thin_roles(jobs, role_counts(client.db, catalog, now, patch_min=patch_min), target)
        if not thin:
            break
        heroes = list(dict.fromkeys(h for h, p in sorted(thin, key=thin.get)))[:remaining * BATCH]
        print(f"OpenDota: {len(thin)} roles below {target} usable games for {len(heroes)} heroes", flush=True)
        # Give the least represented heroes priority and share the budget across the rest.
        transient = False
        round_received = round_tried = 0
        for hero_group in batches(heroes, max(1, hero_batch)):
            if deadline is not None and time.monotonic() >= deadline:
                print("OpenDota: soft deadline reached, proceeding to publish", flush=True)
                return
            if client.remaining() <= 0:
                raise _budget_error(client)
            for hero in hero_group:
                if deadline is not None and time.monotonic() >= deadline:
                    print("OpenDota: soft deadline reached, proceeding to publish", flush=True)
                    return
                if hero not in candidates and not exhausted:
                    try:
                        candidates[hero] = (opendota_ids(hero, now, min_start=min_start)
                                            if min_start is not None else opendota_ids(hero, now))
                    except ExplorerDailyLimit as exc:
                        print("OpenDota daily limit reached, using already collected candidates", flush=True)
                        if exc.partial:
                            candidates[hero] = exc.partial
                        exhausted = True
                    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError) as exc:
                        print(f"OpenDota hero {hero}: {type(exc).__name__}, HTTP {getattr(exc, 'code', '-')}")
                        transient = True
            groups = [list(islice((mid for mid in candidates.get(h, ()) if mid not in seen), extra)) for h in hero_group]
            ordered = ((mid, "opendota") for group in zip_longest(*groups) for mid in group if mid)
            received, tried = download(client, ordered, seen, catalog, trees, now, deadline=deadline)
            round_received += received
            round_tried += tried
            if deadline is not None and time.monotonic() >= deadline:
                print("OpenDota: soft deadline reached, proceeding to publish", flush=True)
                return
        print(f"OpenDota: {round_received}/{round_tried} matches received", flush=True)
        if not round_tried and (exhausted or not transient):
            break


def _patch_window_days(now, earliest):
    if type(earliest) not in (int, float) or not math.isfinite(earliest):
        return WINDOW // DAY
    return max(1, min(WINDOW // DAY, math.ceil(max(0, now - earliest) / DAY)))


def publish(db, catalog, trees, out, now, previous=None, *, min_games=TARGET_GAMES):
    jobs = [(h, p) for h, roles in catalog["heroes"].items() for p in roles]
    active_patch, earliest_patch = detect_active_patch(db, now)
    patch_days = _patch_window_days(now, earliest_patch) if active_patch is not None else WINDOW // DAY
    contributions = {}
    heroes = aggregate(db, catalog, trees, now, contributions, min_games=min_games, include_guide=False,
                       patch_min=active_patch, window_days=patch_days)
    if active_patch is not None and not _sufficient_coverage(jobs, catalog, heroes):
        print(f"Patch {active_patch} below coverage threshold, falling back to full {WINDOW // DAY}-day window",
              flush=True)
        active_patch = None
        patch_days = WINDOW // DAY
        contributions = {}
        heroes = aggregate(db, catalog, trees, now, contributions, min_games=min_games, include_guide=False,
                           patch_min=None, window_days=patch_days)
    if not _sufficient_coverage(jobs, catalog, heroes):
        contributions = {}
        heroes = aggregate(db, catalog, trees, now, contributions, min_games=min_games, include_guide=True,
                           patch_min=active_patch, window_days=patch_days)
    if not _sufficient_coverage(jobs, catalog, heroes):
        missing = [(h, p) for h, p in jobs
                   if not (heroes.get(h, {}).get(p, {}).get("skills")
                           and heroes.get(h, {}).get(p, {}).get("start"))]
        print(f"Missing skill orders or starting items for {len(missing)} roles: {missing[:40]}")
        return False
    if previous is not None and Path(out).is_file() and not contributions.keys() - previous:
        print("No new contributing matches, keeping the existing file")
        return False
    counts = dict(Counter(contributions.values()))
    sources = ["STRATZ"]
    credits = ["STRATZ (https://stratz.com/) — match data"]
    for name, url in (("Valve", "https://www.dota2.com/"), ("OpenDota", "https://www.opendota.com/")):
        if counts.get(name.lower()):
            sources.append(name)
            credits.append(f"{name} ({url}) — match selection")
    raw = {"format": protracker.FORMAT, "fetched_at": now, "source": " + ".join(sources),
           "source_url": "https://stratz.com/", "attribution": ", ".join(credits),
           "matches_by_source": counts, "heroes": heroes, "pending": [], "refused": [], "incomplete": False}
    if not protracker.valid_builds(raw, now=now):
        raise ValueError("invalid aggregated builds")
    protracker.save(raw, out)
    print(f"Published {len(heroes)} heroes, {sum(len(r) for r in heroes.values())}/{len(jobs)} roles, matches: {counts}")
    return True


def collect(catalog, out, db_path=DB_FILE, mmr_path=MMR_FILE, *, min_games=TARGET_GAMES,
            max_seconds=RUN_DEADLINE, run_limit=RUN_REQUEST_LIMIT):
    if not stratz.token():
        raise ValueError("STRATZ_TOKEN missing")
    now = int(time.time())
    deadline = None if max_seconds is None else time.monotonic() + max_seconds
    trees = talent_trees(catalog)
    jobs = [(h, p) for h, roles in catalog["heroes"].items() for p in roles]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        init_db(db, now)
        client = Client(db, run_limit=run_limit)
        previous = {mid for (mid,) in db.execute("SELECT id FROM games WHERE started IS NOT NULL")}
        seen = previous.union(
            mid for (mid,) in db.execute(
                "SELECT id FROM games WHERE started IS NULL AND (final=1 OR checked>=?)",
                (now - NEGATIVE_RECHECK,),
            )
        )
        explorer_exhausted = False
        try:
            live = valve_ids(mmr_path, now)
            stale = _valve_stale_ids(mmr_path, now)
            print(f"Candidates: {len(live)} Valve games, {len(seen)} cached", flush=True)
            high = priority_candidates(live, seen, client.remaining())
            received, tried = download(client, high, seen, catalog, trees, now, stale=stale, deadline=deadline)
            print(f"Priority Valve games: {received}/{tried} received", flush=True)

            active_patch, earliest_patch = detect_active_patch(db, now)
            rem = client.remaining()
            if rem >= 2 and (deadline is None or time.monotonic() < deadline):
                active_count = active_match_count(db, now, patch_min=active_patch)
                max_bulk_reqs = max(1, int(rem * 0.70))
                bulk_reqs = min(STEADY_RUN_BUDGET, max_bulk_reqs) if active_count >= TARGET_WINDOW_MATCHES else max_bulk_reqs
                bulk_ids = []
                try:
                    bulk_ids = opendota_bulk_ids(now, bulk_reqs * BATCH, seen, deadline=deadline,
                                                 min_start=earliest_patch)
                except ExplorerDailyLimit as exc:
                    print("OpenDota daily limit reached during bulk scan, using collected candidates", flush=True)
                    bulk_ids = exc.partial
                    explorer_exhausted = True
                except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError) as exc:
                    print(f"OpenDota bulk scan failed: {type(exc).__name__}, HTTP {getattr(exc, 'code', '-')}")
                if bulk_ids:
                    bulk_candidates, bulk_stale = [], set()
                    for item in bulk_ids:
                        if isinstance(item, tuple):
                            mid, started = item
                            if type(started) in (int, float) and math.isfinite(started) and started <= now - BULK_STALE_AGE:
                                bulk_stale.add(mid)
                        else:
                            mid = item
                        bulk_candidates.append((mid, "opendota"))
                    brec, btr = download(client, bulk_candidates, seen, catalog, trees, now,
                                         stale=bulk_stale, deadline=deadline, max_requests=bulk_reqs)
                    print(f"Bulk Divine+ games: {brec}/{btr} received (window={active_count})", flush=True)
                    active_patch, earliest_patch = detect_active_patch(db, now)

            supplement(client, jobs, seen, catalog, trees, now, deadline=deadline,
                       patch_min=active_patch, min_start=earliest_patch, explorer_exhausted=explorer_exhausted)
            active_patch, _ = detect_active_patch(db, now)
            unbiased = aggregate(db, catalog, trees, now, min_games=min_games, include_guide=False,
                                 patch_min=active_patch)
            if active_patch is not None and not _sufficient_coverage(jobs, catalog, unbiased):
                unbiased = aggregate(db, catalog, trees, now, min_games=min_games, include_guide=False,
                                     patch_min=None)
            if not _sufficient_coverage(jobs, catalog, unbiased):
                missing = sorted(
                    [(h, p) for h, p in jobs
                     if not (unbiased.get(h, {}).get(p, {}).get("skills")
                             and unbiased.get(h, {}).get(p, {}).get("start"))],
                    key=lambda pair: min(unbiased.get(pair[0], {}).get(pair[1], {}).get("skill_games", 0),
                                         unbiased.get(pair[0], {}).get(pair[1], {}).get("start_games", 0)),
                )
                if missing and client.remaining() > 0 and (deadline is None or time.monotonic() < deadline):
                    guides = guide_ids(client, missing, now)
                    extra = [(mid, "guide") for mid in guides if mid not in seen]
                    rec, tr = download(client, extra, seen, catalog, trees, now, deadline=deadline)
                    print(f"Fallback guide games: {rec}/{tr} received for {len(missing)} thin roles", flush=True)
        except RunBudgetExceeded:
            print("Per-run STRATZ request limit reached")
        except BudgetExceeded:
            print("Daily STRATZ request limit reached")
        except stratz.StratzError as exc:
            print(f"STRATZ request failed: {type(exc).__name__}")
            print(f"STRATZ requests: {client.calls} this run, {client.used()} today", flush=True)
            current = {mid for (mid,) in db.execute("SELECT id FROM games WHERE started IS NOT NULL")}
            if not (current - previous) and Path(out).is_file():
                return False
            return publish(db, catalog, trees, out, int(time.time()), previous, min_games=min_games)
        print(f"STRATZ requests: {client.calls} this run, {client.used()} today", flush=True)
        return publish(db, catalog, trees, out, int(time.time()), previous, min_games=min_games)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--builds", type=Path, default=builds.BUILDS_FILE)
    parser.add_argument("--out", type=Path, default=protracker.FILE)
    args = parser.parse_args()
    catalog = builds.load(args.builds)
    if not catalog or len(catalog["heroes"]) < 128 or 150 not in catalog["heroes"] or not all(catalog["heroes"].values()):
        raise SystemExit("Missing or incomplete hero catalog")
    try:
        success = collect(catalog, args.out)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, stratz.StratzError) as exc:
        print(f"Collection failed: {type(exc).__name__}")
        success = False
    if not success:
        raise SystemExit("Incomplete run. Public file unchanged.")


if __name__ == "__main__":
    main()
