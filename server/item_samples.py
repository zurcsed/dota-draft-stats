"""Private, rolling final-inventory sample from the existing Valve feed. No network calls."""
import json
import sqlite3
import struct
from contextlib import closing


WEEK = 7 * 86400
SAMPLE_EVERY = 8
PLAYER = struct.Struct("<7H")  # Hero and six final inventory slots, in Valve player-slot order.
SLOTS = (0, 1, 2, 3, 4, 128, 129, 130, 131, 132)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS item_samples (
            match_id INTEGER PRIMARY KEY, started INTEGER NOT NULL, radiant_win INTEGER NOT NULL,
            inventory BLOB NOT NULL, role_order BLOB, role_source TEXT, game_version INTEGER
        );
        CREATE INDEX IF NOT EXISTS item_samples_time ON item_samples(started);
        CREATE VIEW IF NOT EXISTS item_role_matches AS
            SELECT * FROM item_samples WHERE role_order IS NOT NULL;
    """)


def sample(match, now, *, known=False):
    mid, started = match.get("match_id"), match.get("start_time")
    if (type(mid) is not int or mid <= 0 or (not known and mid % SAMPLE_EVERY)
            or type(started) is not int or not now - WEEK <= started <= now
            or match.get("game_mode") != 22 or match.get("lobby_type") != 7
            or match.get("human_players") != 10 or (match.get("duration") or 0) < 600
            or type(match.get("radiant_win")) is not bool):
        return None
    players = match.get("players") or []
    by_slot = {p.get("player_slot"): p for p in players}
    if len(players) != 10 or set(by_slot) != set(SLOTS):
        return None
    packed, seen = bytearray(), set()
    for slot in SLOTS:
        p = by_slot[slot]
        hero = p.get("hero_id")
        items = [p.get(f"item_{i}") for i in range(6)]
        if (type(hero) is not int or not 0 < hero < 65536 or hero in seen
                or any(type(i) is not int or not 0 <= i < 65536 for i in items)):
            return None
        seen.add(hero)
        packed.extend(PLAYER.pack(hero, *items))
    return mid, started, int(match["radiant_win"]), bytes(packed)


def store(db, matches, now):
    rows = (sample(m, now) for m in matches)
    db.executemany("INSERT OR IGNORE INTO item_samples(match_id, started, radiant_win, inventory) "
                   "VALUES (?, ?, ?, ?)", (row for row in rows if row is not None))
    # Bounded work per batch even after downtime.
    db.execute("DELETE FROM item_samples WHERE match_id IN (SELECT match_id FROM item_samples "
               "WHERE started < ? ORDER BY started LIMIT 100)", (now - WEEK,))


def assign_roles(db, mid, started, win, teams, version, source):
    row = db.execute("SELECT inventory FROM item_samples WHERE match_id=? AND started=? AND radiant_win=?",
                     (mid, started, win)).fetchone()
    if not row or len(teams) != 2 or any(len(team) != 5 for team in teams):
        return False
    heroes = [p[0] for p in PLAYER.iter_unpack(row[0])]
    if any(set(known) != set(actual) for known, actual in zip(teams, (heroes[:5], heroes[5:]))):
        return False
    roles = bytes(teams[i // 5].index(h) + 1 for i, h in enumerate(heroes))
    db.execute("UPDATE item_samples SET role_order=?, game_version=?, role_source=? WHERE match_id=?",
               (roles, version, source, mid))
    return True


def import_pilot(db, path, now):
    if not path.exists():
        return 0
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as pilot:
        matches = pilot.execute("SELECT match_id, started_at, radiant_win, roles, patch FROM role_matches "
                                "WHERE started_at >= ?", (now - WEEK,))
        return sum(assign_roles(db, mid, started, win, json.loads(roles), patch, "stratz-7000")
                   for mid, started, win, roles, patch in matches)
