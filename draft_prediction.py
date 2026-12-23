"""Draft-only win estimate and recommendations from weekly Valve pair results."""
import json
import math
from datetime import datetime, timezone
from itertools import combinations, product
from pathlib import Path

import data
import paths
FILENAME = "draft_prediction.json"
BACKUP_URL = "https://drafthelper.ru/" + FILENAME
FORMAT = 1
MODEL_FILE = paths.CACHE / FILENAME
BUNDLED_FILE = paths.BUNDLED / "data" / FILENAME
PAIR_PRIOR = 30
WEEK = 7 * 86400
DEFAULT_SIZE_EXPONENT = 0.93


def probability(log_odds):
    return 1 / (1 + math.exp(-max(-60, min(60, log_odds))))


def pair_score(row):
    games, wins = row
    return (wins - games / 2) / (games + PAIR_PRIOR)


def size_scale(radiant_count, dire_count, exponent=DEFAULT_SIZE_EXPONENT):
    """Scale partial-draft pair sums to the 5v5 hero-weight baseline (14 occurrences/hero)."""
    total_heroes = radiant_count + dire_count
    total_occ = (radiant_count * (radiant_count - 1)
                 + dire_count * (dire_count - 1)
                 + 4 * radiant_count * dire_count)
    if total_heroes == 0 or total_occ == 0:
        return 1.0
    return (14.0 * total_heroes / total_occ) ** exponent


def _clean_teams(radiant, dire):
    """Deduplicate each team and reject impossible drafts where a hero is on both sides."""
    r = list(dict.fromkeys(radiant))
    d = list(dict.fromkeys(dire))
    if set(r) & set(d):
        return None, None
    return r, d


class DraftPrediction:
    def __init__(self, matchups, synergy, intercept, strength, end_date, *,
                 base=None, period=None, games=None, size_exponent=DEFAULT_SIZE_EXPONENT):
        self.matchups = matchups
        self.synergy = synergy
        self.intercept = intercept
        self.strength = strength
        self.end_date = end_date
        self.base = base or {}
        self.period = period
        self.fetched_at = period[1] if period else 0
        self.games = games
        self.size_exponent = size_exponent
        self.winrates = {hero: wins / count for hero, (count, wins) in self.base.items() if count}

    def draft_strength(self, radiant, dire):
        """Difference between the two teams' synergy plus matchup scores."""
        radiant, dire = _clean_teams(radiant, dire)
        if radiant is None:
            return None
        radiant_synergy = [self.synergy[pair] for pair in combinations(radiant, 2) if pair in self.synergy]
        dire_synergy = [self.synergy[pair] for pair in combinations(dire, 2) if pair in self.synergy]
        matchups = [self.matchups[pair] for pair in product(radiant, dire) if pair in self.matchups]
        if not (radiant_synergy or dire_synergy or matchups):
            return None
        return (sum(map(pair_score, radiant_synergy)) - sum(map(pair_score, dire_synergy))
                + 2 * sum(map(pair_score, matchups)))

    def predict(self, radiant, dire):
        radiant, dire = _clean_teams(radiant, dire)
        if radiant is None:
            return None
        advantage = self.draft_strength(radiant, dire)
        if advantage is None:
            return None
        scale = size_scale(len(radiant), len(dire), self.size_exponent)
        return probability(self.intercept + self.strength * advantage * scale)

    def recommend(self, data, allies, enemies, allowed, unavailable, top, *, position=None, partner=None):
        from scoring import LANE_PARTNER, MIN_GAMES, Recommendation, lane_synergy

        allies = set(allies)
        enemies = set(enemies)
        picks = []
        for hero in allowed - unavailable:
            if not (allies or enemies or partner):
                games, wins = 0, 0
                if position in LANE_PARTNER and data.lanes:
                    rows = data.lanes.get(hero, {}).get(position, {}).values()
                    games = sum(r[0] for r in rows)
                    wins = sum(r[1] for r in rows)
                if games < MIN_GAMES:
                    games, wins = self.base.get(hero, (0, 0))
                if games >= MIN_GAMES:
                    picks.append(Recommendation(hero, data.name(hero), wins / games, games))
                continue
            counters = self._reasons(self.matchups, hero, enemies, data, adjusted=bool(self.base))
            if self.base and len(counters) != len(enemies):
                continue
            lane = lane_synergy(data, hero, position, partner) if partner else None
            if partner and lane is None:
                continue
            synergies = self._reasons(self.synergy, hero, allies, data, adjusted=bool(self.base), ally=True)
            if self.base and len(synergies) != len(allies):
                continue
            if counters or synergies or lane:
                counter = sum(row[0] for row in counters) / len(counters) if counters else None
                synergy_score = sum(row[0] for row in synergies) / len(synergies) if synergies else 0
                lane_reason = (lane[0], data.name(partner), lane[1], lane[2]) if lane else None
                score = (counter or 0) + synergy_score + (lane[0] if lane else 0)
                games = sum(row[2] for row in counters + synergies) + (lane[1] if lane else 0)
                picks.append(Recommendation(hero, data.name(hero), score, games, counters,
                                            counter, lane_reason, synergies=synergies))
        return sorted(picks, key=lambda pick: (-pick.score, -pick.games, pick.hero_id))[:top]

    def _reasons(self, table, hero, others, data, *, adjusted=False, ally=False):
        from scoring import MIN_PAIR_GAMES, counter_advantage

        reasons = []
        for other in sorted(others):
            row = table.get((hero, other))
            if row and (not adjusted or (row[0] >= MIN_PAIR_GAMES and hero in self.winrates and other in self.winrates)):
                games, wins = row
                winrate = wins / games
                if adjusted:
                    expected_other = 1 - self.winrates[other] if ally else self.winrates[other]
                    score = counter_advantage(winrate, self.winrates[hero], expected_other)
                else:
                    score = pair_score(row) * 100
                reasons.append((score, data.name(other), games, winrate))
        return sorted(reasons, reverse=True)


def _counts(rows, pair=False):
    result = {}
    size = 4 if pair else 3
    for row in rows:
        if len(row) != size or any(type(value) is not int for value in row):
            raise ValueError("Invalid draft counts")
        *heroes, games, wins = row
        key = tuple(heroes) if pair else heroes[0]
        if min(heroes) <= 0 or len(set(heroes)) != len(heroes) or not 0 <= wins <= games or games == 0 or key in result:
            raise ValueError("Invalid draft counts")
        result[key] = (games, wins)
    return result


def parse(raw, *, weekly=False, now=None):
    """Read a model. Published files must describe a complete seven-day All Pick window."""
    try:
        if raw["format"] != FORMAT:
            return None
        matchups = _counts(raw["matchups"], pair=True)
        synergy = _counts(raw["synergy"], pair=True)
        intercept, strength = map(float, raw["coefficients"])
        size_exponent = float(raw.get("size_exponent", DEFAULT_SIZE_EXPONENT))
        if (not all(map(math.isfinite, (intercept, strength, size_exponent)))
                or strength <= 0 or not 0 <= size_exponent <= 2 or not matchups or not synergy):
            return None
        base = _counts(raw.get("base", []))
        period = raw.get("period")
        games = raw.get("games")
        end_date = raw["end_date"]
        if period is not None:
            start, end = period
            if (type(start) is not int or type(end) is not int or start < 0 or end - start != WEEK
                    or not data.valid_stamp(end, now)
                    or type(games) is not int or games <= 0 or sum(n for n, _ in base.values()) != games * 10
                    or end_date != datetime.fromtimestamp(end - 1, timezone.utc).date().isoformat()):
                return None
        if weekly and (period is None or raw.get("ranked_only") is not False
                       or type(raw.get("fetched_at")) is not int or raw["fetched_at"] != period[1]):
            return None
        if base and any(h not in base or other not in base for h, other in matchups):
            return None
        return DraftPrediction(matchups, synergy, intercept, strength, end_date,
                               base=base, period=period, games=games, size_exponent=size_exponent)
    except (ValueError, KeyError, TypeError, OSError, OverflowError):
        return None


def _load(path, *, weekly=False, now=None):
    try:
        return parse(json.loads(Path(path).read_text(encoding="utf-8")), weekly=weekly, now=now)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_weekly(path, now=None):
    """Validate the specific file supplied by the downloader; never use a fallback here."""
    return _load(path, weekly=True, now=now)


def load(path=None):
    if path is not None:
        return _load(path)
    if not paths.FROZEN:
        return _load(MODEL_FILE) or load_weekly(BUNDLED_FILE)
    local, bundled = load_weekly(MODEL_FILE), load_weekly(BUNDLED_FILE)
    return max(filter(None, (local, bundled)), key=lambda model: model.fetched_at, default=None)
