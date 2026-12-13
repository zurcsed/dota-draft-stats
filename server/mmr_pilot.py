"""Sample public ranked matches with a Valve-reported average MMR of 7000+."""
import argparse
import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timezone

import paths
import stratz
import valve_collect

DB_FILE = paths.CACHE / "mmr_pilot.sqlite"
DAY = 86400
MIN_MMR = 7000
WAIT_FOR_RESULT = 90 * 60
STRATZ_INTERVAL = 30 * 60
RECHECK_AFTER = 6 * 3600
MAX_STRATZ_MATCHES = 12


def steam_live():
    key = valve_collect.key()
    if not key:
        raise ValueError("Steam API key missing")
    params = urllib.parse.urlencode({"key": key, "partner": 0})
    request = urllib.request.Request(f"{valve_collect.API}GetTopLiveGame/v1/?{params}",
                                     headers={"User-Agent": "dota-draft-helper"})
    with urllib.request.urlopen(request, timeout=15) as response:
        result = json.load(response)
    return result.get("result", result)["game_list"]


def record_live(db, games, now):
    rows = []
    for game in games:
        if (game.get("lobby_type") != 7 or game.get("game_mode") != 22
                or not isinstance(game.get("average_mmr"), int) or game["average_mmr"] < MIN_MMR):
            continue
        match_id = str(game.get("match_id", ""))
        if match_id.isascii() and match_id.isdigit() and 0 < int(match_id) < 2**63:
            rows.append((int(match_id), game["average_mmr"], now))
    before = db.total_changes
    db.executemany("INSERT OR IGNORE INTO matches(match_id, mmr, seen_at) VALUES (?, ?, ?)", rows)
    return len(rows), db.total_changes - before


def fill_results(db, cutoff):
    pending = db.execute("SELECT match_id FROM matches WHERE radiant_win IS NULL AND seen_at <= ?",
                         (cutoff,)).fetchall()
    if not pending:
        return 0
    count = 0
    uri = valve_collect.DB_FILE.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as public:
        for (match_id,) in pending:
            result = public.execute(
                "SELECT radiant_win, radiant, dire, start_time FROM matches "
                "WHERE match_id = ? AND lobby = 7 AND mode = 22 AND duration >= 600", (match_id,)).fetchone()
            if result:
                db.execute("UPDATE matches SET radiant_win=?, radiant=?, dire=?, started_at=? WHERE match_id=?",
                           (*result, match_id))
                count += 1
    return count


def stratified_picks(players):
    teams = {True: [], False: []}
    for player in players:
        side, hero = player.get("isRadiant"), player.get("heroId")
        position = player.get("position") or ""
        if (not isinstance(side, bool) or not isinstance(hero, int) or hero <= 0
                or position not in {f"POSITION_{n}" for n in range(1, 6)}):
            return None
        teams[side].append((int(position[-1]), hero))
    if any(sorted(role for role, _ in picks) != [1, 2, 3, 4, 5] for picks in teams.values()):
        return None
    if len({hero for picks in teams.values() for _, hero in picks}) != 10:
        return None
    return [[hero for _, hero in sorted(teams[side])] for side in (True, False)]


def fill_roles(db, now, ends_at):
    if not stratz.token() or now >= ends_at + DAY:
        return
    last_attempt = db.execute("SELECT last_stratz FROM pilot").fetchone()[0]
    if now < last_attempt + STRATZ_INTERVAL:
        return
    matches = db.execute(
        "SELECT match_id FROM matches WHERE roles IS NULL AND seen_at <= ? AND last_check <= ? "
        "ORDER BY last_check, seen_at, match_id LIMIT ?",
        (now - WAIT_FOR_RESULT, now - RECHECK_AFTER, MAX_STRATZ_MATCHES)).fetchall()
    if not matches:
        return
    db.execute("UPDATE pilot SET last_stratz=?", (now,))
    db.executemany("UPDATE matches SET last_check=? WHERE match_id=?", [(now, mid) for (mid,) in matches])
    db.commit()
    fields = "id didRadiantWin startDateTime durationSeconds gameVersionId players { heroId isRadiant position }"
    query = "{ " + " ".join(f"m{mid}: match(id: {mid}) {{ {fields} }}" for (mid,) in matches) + " }"
    answer = stratz._post(query, retries=1)
    if answer.get("errors"):
        print(f"STRATZ reported {len(answer['errors'])} errors in this batch")
    received = 0
    for (match_id,) in matches:
        match = (answer.get("data") or {}).get(f"m{match_id}")
        if (not match or str(match.get("id")) != str(match_id)
                or not isinstance(match.get("didRadiantWin"), bool) or (match.get("durationSeconds") or 0) < 600):
            continue
        roles = stratified_picks(match.get("players") or [])
        if roles:
            radiant, dire = (",".join(map(str, team)) for team in roles)
            db.execute("UPDATE matches SET roles=?, patch=?, radiant_win=?, radiant=?, dire=?, started_at=? "
                       "WHERE match_id=?", (json.dumps(roles, separators=(",", ":")), match["gameVersionId"],
                                           int(match["didRadiantWin"]), radiant, dire,
                                           match["startDateTime"], match_id))
            received += 1
    db.commit()
    print(f"STRATZ roles: {received}/{len(matches)}")


def summary(db, continuous=False):
    started = db.execute("SELECT started_at FROM pilot").fetchone()[0]
    count, completed, low, high = db.execute(
        "SELECT count(*), count(radiant_win), min(mmr), max(mmr) FROM matches").fetchone()
    roles = db.execute("SELECT count(*) FROM role_matches").fetchone()[0]
    ends = "continuous" if continuous else datetime.fromtimestamp(started + 7 * DAY, timezone.utc).isoformat()
    print(f"Unique: {count}; results: {completed}; roles: {roles}; MMR: {low}..{high}; sampling until: {ends}")


def run(db, now, continuous=False):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS pilot (started_at INTEGER NOT NULL, last_stratz INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS matches (
            match_id INTEGER PRIMARY KEY, mmr INTEGER NOT NULL, seen_at INTEGER NOT NULL,
            started_at INTEGER, radiant_win INTEGER, radiant TEXT, dire TEXT, roles TEXT,
            patch INTEGER, last_check INTEGER NOT NULL DEFAULT 0
        );
        CREATE VIEW IF NOT EXISTS role_matches AS
            SELECT match_id, mmr, started_at, patch, radiant_win, roles
            FROM matches WHERE mmr >= 7000 AND radiant_win IS NOT NULL AND roles IS NOT NULL;
    """)
    db.execute("INSERT INTO pilot(started_at) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM pilot)", (now,))
    db.commit()
    ends_at = db.execute("SELECT started_at FROM pilot").fetchone()[0] + 7 * DAY
    if continuous or now < ends_at:
        try:
            eligible, added = record_live(db, steam_live(), now)
            db.commit()
            print(f"Valve 7000+: {eligible} in live list, {added} new")
        except urllib.error.HTTPError as exc:
            print(f"Valve returned HTTP {exc.code}")
        except (OSError, KeyError, ValueError) as exc:
            print(f"Valve live list unavailable: {type(exc).__name__}")
    if continuous:
        # The hybrid collector reads recent match IDs and obtains live positions in batches.
        summary(db, continuous=True)
        return
    if now < ends_at + DAY:
        try:
            count = fill_results(db, now - WAIT_FOR_RESULT)
            db.commit()
            if count:
                print(f"New completed matches from Valve history: {count}")
        except sqlite3.Error as exc:
            print(f"Valve history unavailable: {type(exc).__name__}")
        try:
            fill_roles(db, now, ends_at)
        except (OSError, stratz.StratzError) as exc:
            print(f"STRATZ roles unavailable: {exc}")
    summary(db)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="print sample counts without using either API")
    parser.add_argument("--continuous", action="store_true", help="keep sampling IDs for the daily build collector")
    args = parser.parse_args()
    uri = DB_FILE.as_uri() + ("?mode=ro" if args.status else "?mode=rwc")
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        if args.status:
            summary(db, args.continuous)
        else:
            run(db, int(time.time()), args.continuous)


if __name__ == "__main__":
    main()
