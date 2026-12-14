"""Daily role builds from seven days of STRATZ guides, high-MMR Valve games and OpenDota.

Only anonymized observations are cached. A failed or incomplete run leaves the public file intact.
"""
import argparse
import http.client
import json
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
WINDOW = 7 * DAY
BATCH = 20
DAILY_LIMIT = 480  # includes all retries and restarts on the same UTC day
TARGET_GAMES = 15
DB_FILE = paths.CACHE / "hybrid_builds.sqlite"
MMR_FILE = paths.CACHE / "mmr_pilot.sqlite"
LAYOUT = paths.BUNDLED / "assets" / "talent_layout.json"
EXPLORER = "https://api.opendota.com/api/explorer"
EXPLORER_PAUSE = 10.1  # Explorer costs 10 of the 60 free units per minute (odota/core, svc/web.ts).
EXCLUDED_ITEMS = {42, 43, 45, 46, 84, 218, 241, 286}  # wards, courier, free teleport, shared tango
ATTRIBUTES = {730, 5002, 5690}
SLOTS = [f"item{i}" for i in range(6)] + [f"backPack{i}" for i in range(3)]
# itemPurchases contains the same purchase events without the one-replay-per-query restriction.
MATCH_FIELDS = ("id rank didRadiantWin gameVersionId startDateTime durationSeconds players { "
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


def ability_picks(events, tree, abilities):
    """Retain the first ten points and only the first choice on each talent tier."""
    points, choices = [], {}
    for event in sorted(events or [], key=lambda e: (e or {}).get("time") or 0):
        aid = (event or {}).get("abilityId")
        if aid in tree:
            choices.setdefault(tree.index(aid) // 2, aid)
        elif (aid in ATTRIBUTES or aid not in abilities or event.get("isTalent")
              or abilities[aid][2]):
            # Unknown picks and stat bonuses have no skill icon. Never shift point 11 to level 10.
            aid = None
        points.append(aid)
    order = points[:10]
    return (order if len(order) == 10 and all(order) else []), list(choices.values())


def starting_items(player, items):
    """Reconcile purchases at/before the horn with the first inventory (including duplicates)."""
    stats = player.get("stats") or {}
    purchases = stats.get("itemPurchases") or (player.get("playbackData") or {}).get("purchaseEvents") or []
    bought, later = Counter(), set()
    for event in purchases:
        if not event or type(event.get("time")) not in (int, float) or event.get("itemId") not in items:
            continue
        if event["time"] <= 0:
            bought[event["itemId"]] += 1
        else:
            later.add(event["itemId"])
    reports = stats.get("inventoryReport") or []
    if not bought or not reports or not reports[0]:
        return []  # cannot distinguish sold/refunded items without the opening snapshot
    result, required = [], Counter()
    for slot in SLOTS:
        item = (reports[0].get(slot) or {}).get("itemId")
        if item is None or item in EXCLUDED_ITEMS:
            continue
        if item not in items:
            return []
        name, _, cost, parts, *_ = items[item]
        if not cost or name.startswith("item_recipe_"):
            continue
        if item in bought:
            required[item] += 1
        elif parts and all(part in bought for part in parts):
            required.update(parts)
        else:
            return []  # e.g. inventory sampled after a later purchase
        result.append(item)
    # Repeated pregame events can be incomplete. Reject ambiguous extras when a later buy is known.
    if any(required[item] > bought[item] for item in required.keys() & later):
        return []
    return sorted(result)


def observations(match, catalog, trees):
    """Extract anonymous samples once per match. Positions are STRATZ's actual roles."""
    for player in match.get("players") or []:
        if not player:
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


def summarize(rows, tree, abilities, now):
    """Use a single dominant facet for all three tables, including their denominators."""
    variants = Counter(row[0] for row in rows)
    variant = variants.most_common(1)[0][0]
    rows = [row for row in rows if row[0] == variant]
    orders, starts, picks = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    for _, win, order, start, talents, _, _ in rows:
        if order:
            orders[tuple(order)][win] += 1
        if start:
            starts[tuple(start)][win] += 1
        for aid in talents:
            picks[aid][win] += 1

    def top(table, count):
        return sorted(table.items(), key=lambda pair: (-pair[1].total(), pair[0]))[:count]

    skill_games = sum(stats.total() for stats in orders.values())
    start_games = sum(stats.total() for stats in starts.values())
    skills = [{"order": list(order), "games": stats.total(), "wins": stats[1],
               "win_rate": _rate(stats[1], stats.total()), "share": _rate(stats.total(), skill_games)}
              for order, stats in top(orders, protracker.TOP_ORDERS)]
    start = [{"items": list(items), "games": stats.total(), "win_rate": _rate(stats[1], stats.total())}
             for items, stats in top(starts, protracker.TOP_STARTS)]
    talents = []
    for index, level in enumerate((10, 15, 20, 25)):
        pair = tree[2 * index:2 * index + 2]
        count = sum(picks[aid].total() for aid in pair)
        options = [{"ability": aid, "name": abilities[aid][1], "games": picks[aid].total(),
                    "win_rate": _rate(picks[aid][1], picks[aid].total()),
                    "share": _rate(picks[aid].total(), count) or 0} for aid in pair]
        talents.append({"level": level, "options": options})
    return {"games": len(rows), "win_rate": _rate(sum(r[1] for r in rows), len(rows)),
            "skill_games": skill_games, "start_games": start_games,
            "variant": variant, "skills": skills, "start": start, "talents": talents, "items": [],
            "days": WINDOW // DAY, "patch": rows[0][5], "latest_match_at": rows[0][6],
            "fetched_at": now, "v": protracker.ITEM_VERSION}


class BudgetExceeded(Exception):
    pass


class ExplorerDailyLimit(Exception):
    pass


def init_db(db, now):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS requests(day INTEGER PRIMARY KEY, used INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS games(
            id INTEGER PRIMARY KEY, started INTEGER, checked INTEGER NOT NULL, source TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS samples(
            game INTEGER, hero INTEGER, pos INTEGER, variant INTEGER, win INTEGER,
            skills TEXT, items TEXT, talents TEXT, patch INTEGER, PRIMARY KEY(game, hero));
        CREATE INDEX IF NOT EXISTS role ON samples(hero, pos);
    """)
    with db:
        db.execute("DELETE FROM games WHERE coalesce(started, checked) < ?", (now - WINDOW,))
        db.execute("DELETE FROM samples WHERE game NOT IN (SELECT id FROM games)")
        db.execute("DELETE FROM requests WHERE day < ?", (now // DAY - 7,))


class Client:
    def __init__(self, db, limit=DAILY_LIMIT):
        self.db = db
        self.limit = limit
        self.calls = 0

    def used(self):
        row = self.db.execute("SELECT used FROM requests WHERE day=?", (int(time.time()) // DAY,)).fetchone()
        return row[0] if row else 0

    def reserve(self):
        # Commit the reservation before the network call. Interrupted runs cannot reset the budget.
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
        result = answer.get("data")
        if not isinstance(result, dict) or not result or (answer.get("errors") and not any(result.values())):
            raise stratz.StratzError("no usable GraphQL response")
        return result


def batches(values, size):
    iterator = iter(values)
    while batch := list(islice(iterator, size)):
        yield batch


def guide_ids(client, jobs, now):
    matches = {}
    for batch in batches(jobs, 10):
        fields = [f"h{h}p{p}: guide(heroId: {h}, positionId: POSITION_{p}, take: 50) "
                  "{ guides { matchId match { rank startDateTime } } }" for h, p in batch]
        answers = client.query("{ heroStats { " + " ".join(fields) + " } }").get("heroStats") or {}
        for groups in answers.values():
            for group in groups or []:
                for row in (group or {}).get("guides") or []:
                    if not row:
                        continue
                    meta, mid = row.get("match") or {}, row.get("matchId")
                    if (type(mid) is int and 73 <= (meta.get("rank") or 0) <= 80
                            and now - WINDOW <= (meta.get("startDateTime") or 0) <= now):
                        matches[mid] = meta["rank"]
    return sorted(matches, key=lambda mid: (matches[mid], mid), reverse=True)


def valve_ids(path, now):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute("SELECT match_id FROM matches WHERE mmr>=7000 AND seen_at BETWEEN ? AND ? "
                          "AND (started_at IS NULL OR started_at>=?) ORDER BY mmr DESC, seen_at DESC",
                          (now - WINDOW, now - 90 * 60, now - WINDOW))
        return [mid for (mid,) in rows]


def priority_candidates(guides, live, seen, remaining):
    """Reserve half the requests for thin roles and share the rest between priority sources."""
    limit = max(0, remaining // 2) * BATCH
    guides = list(dict.fromkeys(mid for mid in guides if mid not in seen))
    known = seen.union(guides)
    live = list(dict.fromkeys(mid for mid in live if mid not in known))
    guide_count = min(len(guides), limit - min(len(live), limit // 2))
    return ([(mid, "guide") for mid in guides[:guide_count]]
            + [(mid, "valve") for mid in live[:limit - guide_count]])


def opendota_ids(hero, now, limit=800):
    # A full-week sort times out on popular heroes. Bound each index scan in one Explorer request.
    if limit <= 0:
        return []
    start, end = int(now - WINDOW), int(now - 3 * 3600)
    days = range(start, end + 1, DAY)
    per_day = (limit + len(days) - 1) // len(days)
    sql = " UNION ALL ".join(
        "(SELECT match_id, start_time, avg_rank_tier FROM public_matches "
        "WHERE lobby_type = 7 AND game_mode = 22 AND duration >= 900 AND avg_rank_tier >= 70 "
        f"AND start_time BETWEEN {day} AND {min(day + DAY - 1, end)} "
        f"AND ({int(hero)} = ANY(radiant_team) OR {int(hero)} = ANY(dire_team)) "
        f"ORDER BY start_time DESC LIMIT {per_day})" for day in days)
    request = urllib.request.Request(EXPLORER + "?" + urllib.parse.urlencode({"sql": sql}),
                                     headers={"User-Agent": "dota-draft-helper"})
    delay = EXPLORER_PAUSE
    for attempt in range(3):
        time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=35) as resp:
                rows = json.load(resp)["rows"]
            # Even a short first batch should span the week. STRATZ may still be processing recent games.
            groups = [[] for _ in days]
            recent = []
            for row in rows:
                started, rank = int(row["start_time"]), int(row["avg_rank_tier"])
                if start <= started <= end and rank >= 70:
                    group = recent if started > now - 12 * 3600 else groups[(started - start) // DAY]
                    group.append((rank, started, int(row["match_id"])))
            daily = [sorted(group, reverse=True) for group in reversed(groups)]
            ordered = [row for batch in zip_longest(*daily) for row in batch if row]
            ordered.extend(sorted(recent, reverse=True))
            return list(dict.fromkeys(mid for _, _, mid in ordered))[:limit]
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
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            if attempt == 2:
                raise
            delay = EXPLORER_PAUSE


def cache_game(db, mid, match, source, catalog, trees, now):
    started = (match or {}).get("startDateTime") or 0
    if (match and match.get("id") == mid and now - WINDOW <= started <= now
            and type(match.get("didRadiantWin")) is bool and (match.get("durationSeconds") or 0) >= 900
            and (source != "guide" or 73 <= (match.get("rank") or 0) <= 80)):
        samples = list(observations(match, catalog, trees))
    else:
        samples = []
    if not samples:
        db.execute("INSERT OR REPLACE INTO games VALUES (?,NULL,?,?)", (mid, now, source))
        return 0
    db.execute("INSERT OR REPLACE INTO games VALUES (?,?,?,?)", (mid, started, now, source))
    db.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?)", [
        (mid, h, p, variant, win, json.dumps(order), json.dumps(start), json.dumps(talents), match["gameVersionId"])
        for h, p, variant, win, order, start, talents in samples])
    return 1


def download(client, candidates, seen, catalog, trees, now):
    """Each match is looked up once even when several sources or heroes point to it."""
    def unique():
        for mid, source in candidates:
            if mid not in seen:
                seen.add(mid)
                yield mid, source

    received = tried = 0
    for batch in batches(unique(), BATCH):
        fields = [f"m{mid}: match(id: {mid}) {{ {MATCH_FIELDS} }}" for mid, _ in batch]
        data = client.query("{ " + " ".join(fields) + " }")
        with client.db:
            for mid, source in batch:
                received += cache_game(client.db, mid, data.get(f"m{mid}"), source, catalog, trees, now)
        tried += len(batch)
        if tried % 200 == 0:
            print(f"Received {received}/{tried} games, STRATZ requests today: {client.used()}", flush=True)
    return received, tried


def aggregate(db, catalog, trees, now, contributions=None):
    """Read one role at a time to bound memory even on a full week of matches."""
    heroes = {}
    cursor = db.execute("SELECT s.hero, s.pos, s.variant, s.win, s.skills, s.items, s.talents, s.patch, "
                        "g.started, g.id, g.source "
                        "FROM samples s JOIN games g ON s.game=g.id WHERE g.started BETWEEN ? AND ? "
                        "ORDER BY s.hero, s.pos, g.started DESC, s.game DESC", (now - WINDOW, now))
    for (hero, pos), samples in groupby(cursor, key=lambda row: row[:2]):
        if pos not in catalog["heroes"].get(hero, {}):
            continue
        rows, sources = [], []
        for _, _, variant, win, skills, items, talents, patch, started, mid, source in samples:
            order, start, picks = map(json.loads, (skills, items, talents))
            if not all(a in catalog["abilities"] for a in order) or any(a not in trees[hero] for a in picks):
                continue
            if not all(i in catalog["items"] for i in start):
                start = []
            if not (order or start or picks):
                continue
            rows.append((variant, win, order, start, picks, patch, started))
            if contributions is not None:
                sources.append((variant, mid, source))
        if rows:
            entry = summarize(rows, trees[hero], catalog["abilities"], now)
            heroes.setdefault(hero, {})[pos] = entry
            if contributions is not None:
                contributions.update((mid, source) for facet, mid, source in sources if facet == entry["variant"])
    return heroes


def thin_roles(jobs, heroes, minimum=1):
    result = {}
    for h, p in jobs:
        row = heroes.get(h, {}).get(p, {})
        count = min(row.get("skill_games", 0), row.get("start_games", 0))
        if count < minimum:
            result[h, p] = count
    return result


def supplement(client, jobs, seen, catalog, trees, now):
    candidates = {}
    exhausted = False
    for target, extra in ((TARGET_GAMES, 40), (5, 100), (2, 160), (1, 300)):
        remaining = client.limit - client.used()
        if remaining <= 0:
            raise BudgetExceeded
        thin = thin_roles(jobs, aggregate(client.db, catalog, trees, now), target)
        if not thin:
            break
        heroes = list(dict.fromkeys(h for h, p in sorted(thin, key=thin.get)))[:remaining * BATCH]
        print(f"OpenDota: {len(thin)} roles below {target} usable games for {len(heroes)} heroes", flush=True)
        # Give the least represented heroes priority and share the budget across the rest.
        for hero in heroes:
            if hero not in candidates and not exhausted:
                try:
                    candidates[hero] = opendota_ids(hero, now)
                except ExplorerDailyLimit:
                    print("OpenDota daily limit reached, using already collected candidates", flush=True)
                    exhausted = True
                except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError) as exc:
                    print(f"OpenDota hero {hero}: {type(exc).__name__}, HTTP {getattr(exc, 'code', '-')}")
                    candidates[hero] = []
        groups = [list(islice((mid for mid in candidates.get(h, ()) if mid not in seen), extra)) for h in heroes]
        ordered = ((mid, "opendota") for group in zip_longest(*groups) for mid in group if mid)
        received, tried = download(client, ordered, seen, catalog, trees, now)
        print(f"OpenDota: {received}/{tried} matches received", flush=True)
        if not tried:
            break


def publish(db, catalog, trees, out, now, previous=None):
    contributions = {}
    heroes = aggregate(db, catalog, trees, now, contributions)
    jobs = [(h, p) for h, roles in catalog["heroes"].items() for p in roles]
    missing = thin_roles(jobs, heroes)
    if missing:
        print(f"Missing skill orders or starting items for {len(missing)} roles: {list(missing)[:40]}")
        return False
    if previous is not None and not contributions.keys() - previous:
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
    if not protracker.valid_builds(raw):
        raise ValueError("invalid aggregated builds")
    protracker.save(raw, out)
    print(f"Published {len(heroes)} heroes, {len(jobs)} roles, matches: {counts}")
    return True


def collect(catalog, out, db_path=DB_FILE, mmr_path=MMR_FILE):
    if not stratz.token():
        raise ValueError("STRATZ_TOKEN missing")
    now = int(time.time())
    trees = talent_trees(catalog)
    jobs = [(h, p) for h, roles in catalog["heroes"].items() for p in roles]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        init_db(db, now)
        client = Client(db)
        previous = {mid for (mid,) in db.execute("SELECT id FROM games WHERE started IS NOT NULL")}
        seen = previous.union(mid for (mid,) in db.execute("SELECT id FROM games WHERE started IS NULL AND checked>=?",
                                                          (now - 6 * 3600,)))
        try:
            guides = guide_ids(client, jobs, now)
            live = valve_ids(mmr_path, now)
            print(f"Candidates: {len(guides)} STRATZ guides, {len(live)} Valve games, {len(seen)} cached", flush=True)
            high = priority_candidates(guides, live, seen, client.limit - client.used())
            received, tried = download(client, high, seen, catalog, trees, now)
            print(f"Priority games: {received}/{tried} received", flush=True)
            supplement(client, jobs, seen, catalog, trees, now)
        except BudgetExceeded:
            print("Daily STRATZ request limit reached")
        print(f"STRATZ requests: {client.calls} this run, {client.used()} today", flush=True)
        return publish(db, catalog, trees, out, int(time.time()), previous)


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
