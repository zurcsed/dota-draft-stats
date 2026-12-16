"""Hero statistics, cached on disk. Where they come from:
- STRATZ with your own token (STRATZ_TOKEN) - the developer's PC and the feed builder;
- the shared feed (FEED_URL): one JSON file built from STRATZ every 6 hours by GitHub Actions
  (build_feed.py), so friends need no token and no setup;
- OpenDota as the last resort (small sample, see CLAUDE.md).
On top of STRATZ's numbers our own Valve statistics (valve_export.py) replace the winrates and counters
when a fresh valve_stats.json exists; positions and lane partners stay with STRATZ."""
import http.client
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import paths
import stratz

API = "https://api.opendota.com/api"
CACHE_FILE = paths.CACHE / "opendota.json"
BUNDLED_FILE = paths.BUNDLED / "data" / "stats.json"
CACHE_TTL = 7 * 24 * 3600  # OpenDota matchup stats move slowly, a week is fine
CACHE_FORMAT = 4  # 4: weeks include the running one; older caches are downloaded again
# (lane partners were added later without a new number, so older programs still read the feed;
# a STRATZ cache without them is simply downloaded again)
RUNNING_WEEK_TTL = 6 * 3600  # the running week keeps filling up
# the shared feed (GitHub Pages); DRAFT_HELPER_FEED overrides it (e.g. a file:// URL for tests)
FEED_URL = "https://zurcsed.github.io/dota-draft-stats/stats.json"  # feed-repo/ on GitHub
FEED_TTL = 2 * 3600  # the feed is rebuilt every 6 hours; checking every 2 is cheap (one ~350 KB file)
BACKUP_FEED = "https://drafthelper.ru/stats.json"
BACKUP_LAG = 7 * 3600  # one 6-hour publication interval plus the hourly mirror check
STATS_MAX_AGE = 12 * 3600
DAILY_MAX_AGE = 36 * 3600
REQUEST_PAUSE = 1.1  # free tier allows 60 requests per minute
VALVE_FILE = paths.CACHE / "valve_stats.json"  # written by valve_export.py
VALVE_MAX_AGE = 3 * 24 * 3600  # the newest match in it may be this old, else STRATZ's numbers stay
VALVE_MIN_MATCHES = 500_000  # a smaller sample is worse than STRATZ's
VALVE_URL = "http://62.109.7.63:8080/valve_stats.json"  # our server (server/setup.sh); VALVE_STATS_URL overrides it


RETRY_CODES = (429, 500, 502, 503, 504, 520, 521, 522, 524)  # rate limit and the server's (or Cloudflare's) trouble
MAX_RETRY_PAUSE = 120


def retry_pause(error, default):
    """Seconds to wait before asking again: the answer's Retry-After (whole seconds) if it has one."""
    value = (error.headers or {}).get("Retry-After")
    if value and str(value).strip().isdigit():
        return min(int(value), MAX_RETRY_PAUSE)
    return default


def _get(path, retries=3):
    req = urllib.request.Request(API + path, headers={"User-Agent": "dota-draft-helper"})
    for attempt in range(retries):
        last = attempt == retries - 1
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in RETRY_CODES and not last:  # OpenDota's 500/521/522 stopped whole downloads (logs/errors.log)
                time.sleep(retry_pause(e, 10))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, json.JSONDecodeError):
            if last:
                raise
            time.sleep(3)


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _int_keys(table):
    return {int(h): {int(o): tuple(v) for o, v in row.items()} for h, row in table.items()}


class HeroData:
    """Heroes with their overall winrate, winrate against and together with every other hero
    and (STRATZ only) games per position and with every lane partner per position."""

    def __init__(self, raw):
        self.fetched_at = raw["fetched_at"]
        self.source = raw.get("source", "opendota")
        self.stratz_error = raw.get("stratz_error")
        self.week = raw.get("week")  # STRATZ: start of the newest week the numbers are from
        self.weeks = raw.get("weeks") or ([self.week] if self.week else [])
        self.bracket = raw.get("bracket")
        self.valve = raw.get("valve")  # period of our own Valve numbers, if they replaced STRATZ's
        self.format = raw.get("format", 1)
        downloaded = raw.get("downloaded_at")
        self.via_feed = downloaded is not None
        self.bundled = bool(raw.get("bundled"))
        self.feed_location = raw.get("feed_location", "")
        if downloaded is not None:
            self.downloaded_at = downloaded if valid_stamp(downloaded) else 0
        else:
            self.downloaded_at = self.fetched_at
        self.heroes = {int(i): h for i, h in raw["heroes"].items()}
        self.matchups = _int_keys(raw["matchups"])
        self.synergy = _int_keys(raw.get("synergy", {}))
        self.positions = _int_keys(raw.get("positions", {}))
        self.lanes = {int(h): _int_keys(by_position) for h, by_position in raw.get("lanes", {}).items()}
        # zeros since 2026-10-28 (stratz.py); old exes read the field, and an empty one asks for a download
        self.site_offsets = {int(h): v for h, v in raw.get("site_offsets", {}).items()}
        for h in self.heroes.values():
            h["base_wr"] = h["pub_win"] / h["pub_pick"] if h["pub_pick"] else 0.5

    @property
    def age_days(self):
        return (time.time() - self.fetched_at) / 86400

    @property
    def is_stale(self):
        return time.time() - self.fetched_at > CACHE_TTL

    @property
    def needs_refresh(self):
        """STRATZ: a newer week has ended, the running week data is 6+ hours old, or the rank /
        weeks / cache format changed.
        Feed: downloaded 2+ hours ago, or a token has appeared (then STRATZ is used directly).
        OpenDota: older than a week, or a STRATZ token or a feed has appeared."""
        if self.bundled:
            return True
        if self.via_feed:
            return bool(stratz.token()) or time.time() - self.downloaded_at > FEED_TTL
        if self.source == "stratz":
            return (self.format != CACHE_FORMAT or self.bracket != stratz.BRACKET or not self.lanes
                    or not self.site_offsets or valve_file_changed(self.fetched_at)
                    or self.weeks != stratz.weeks_to_use(self.week) or not self.week
                    or self.week < stratz.last_complete_week()
                    or (stratz.INCLUDE_RUNNING_WEEK and time.time() - self.fetched_at > RUNNING_WEEK_TTL))
        return self.is_stale or bool(stratz.token()) or bool(feed_url())

    def name(self, hero_id):
        hero = self.heroes.get(hero_id)
        return hero["name"] if hero else f"#{hero_id}"

    def find(self, text):
        """Hero id by typed name: exact match first, then prefix, then substring."""
        text = _norm(text)
        if not text:
            return None
        for test in (lambda n: n == text, lambda n: n.startswith(text), lambda n: text in n):
            for hero_id, hero in self.heroes.items():
                if test(_norm(hero["name"])):
                    return hero_id
        return None


def valve_file_changed(since):
    """A Valve statistics file written after `since` (the numbers should be made again). Two seconds of slack:
    Windows dates a file by a coarser clock, which can be a little ahead of time.time()."""
    try:
        return VALVE_FILE.stat().st_mtime > since + 2
    except OSError:
        return False


def _usable_valve(stats, now=None):
    """The statistics if they are big, complete and fresh enough, else None."""
    try:
        now = time.time() if now is None else now
        if (not isinstance(stats, dict) or type(stats.get("matches")) is not int
                or stats["matches"] < VALVE_MIN_MATCHES or not isinstance(stats.get("base"), dict)
                or len(stats["base"]) < 100 or not isinstance(stats.get("matchups"), dict)
                or not stats["matchups"] or not valid_stamp(stats.get("to"), now)
                or now - stats["to"] > VALVE_MAX_AGE
                or not valid_stamp(stats.get("from"), now) or stats["from"] > stats["to"]
                or type(stats.get("days")) is not int or stats["days"] <= 0
                or not valid_stamp(stats.get("built_at"), now)):
            return None
    except (KeyError, TypeError):
        return None
    return stats


def load_valve(path=None, now=None):
    """Our own Valve statistics (valve_export.py), or None if missing, too small or too old."""
    try:
        return _usable_valve(json.loads(Path(path or VALVE_FILE).read_text(encoding="utf-8")), now)
    except (OSError, ValueError):
        return None


def download_valve(url):
    """The same file from a URL (our own server), or None."""
    request = urllib.request.Request(url, headers={"User-Agent": "dota-draft-helper", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            return _usable_valve(json.load(resp))
    except (OSError, ValueError, http.client.HTTPException):  # no answer, a cut-off answer, or not JSON
        return None


def current_valve():
    """The Valve numbers to use: the server's file (kept in the cache for the next time), else the file
    already in the cache if it is still usable, else None (STRATZ's numbers stay)."""
    stats = download_valve(os.environ.get("VALVE_STATS_URL") or VALVE_URL)
    if stats:
        try:
            VALVE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = VALVE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(stats, separators=(",", ":")), encoding="utf-8")
            tmp.replace(VALVE_FILE)
        except OSError:
            pass  # the numbers are still used this time
        return stats
    return load_valve()


def apply_valve(raw, valve):
    """Winrates and counters from our own Valve numbers instead of STRATZ's (they match Dotabuff better).
    Positions and lane partners stay as they were. The site offsets stay zeros (not empty: that
    would ask for a new download every time)."""
    heroes = raw["heroes"]
    keys = {int(k): k for k in heroes}
    base = {int(h): cell for h, cell in valve["base"].items() if int(h) in keys}
    for hero_id, (games, wins) in base.items():
        heroes[keys[hero_id]]["pub_pick"], heroes[keys[hero_id]]["pub_win"] = games, wins
    raw["matchups"] = {int(h): {int(o): cell for o, cell in row.items()}
                       for h, row in valve["matchups"].items() if int(h) in keys}
    raw["site_offsets"] = {h: 0.0 for h in base}
    raw["valve"] = {k: valve[k] for k in ("matches", "from", "to", "days", "built_at")}


MAX_CLOCK_SKEW = 300


def valid_stamp(stamp, now=None):
    now = time.time() if now is None else now
    return type(stamp) in (int, float) and math.isfinite(stamp) and 0 < stamp <= now + MAX_CLOCK_SKEW


def load_cache():
    candidates = []
    for path, bundled in ((CACHE_FILE, False), (BUNDLED_FILE, True)):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("format") != CACHE_FORMAT:
                continue
            if not valid_stamp(raw.get("fetched_at")):
                continue
            if not raw.get("heroes") or not raw.get("matchups"):
                continue
            if bundled:
                raw["bundled"] = True
            candidates.append(HeroData(raw))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return max(candidates, key=lambda d: d.fetched_at, default=None)


def _fetch_opendota_matchups(heroes, progress):
    """OpenDota fallback: small sample (~100-150 games per pair), about 2.5 minutes."""
    matchups = {}
    for n, hero_id in enumerate(heroes, 1):
        time.sleep(REQUEST_PAUSE)
        rows = _get(f"/heroes/{hero_id}/matchups")
        matchups[hero_id] = {r["hero_id"]: [r["games_played"], r["wins"]] for r in rows}
        if progress:
            progress(n, len(heroes))
    return matchups


def feed_url():
    return os.environ.get("DRAFT_HELPER_FEED", FEED_URL)


def feed_file_url(name):
    """Another file of the shared feed, next to stats.json (builds.json, protracker.json)."""
    return feed_url().rsplit("/", 1)[0] + "/" + name


def feed_candidates(url):
    """Explicit custom feeds stay isolated; the default Pages feed has our server as backup."""
    yield url
    if url.rsplit("/", 1)[0] == FEED_URL.rsplit("/", 1)[0]:
        yield BACKUP_FEED.rsplit("/", 1)[0] + "/" + url.rsplit("/", 1)[1]


class StaleFeed(ValueError):
    def __init__(self, stamp, saved):
        super().__init__("stale feed publication")
        self.stamp = stamp
        self.saved = saved


def download_shared(name, path, file_format, have_at=0, check=None, *, https_only=False):
    error = None
    primary = feed_file_url(name + ".json")
    stale = None
    for url in feed_candidates(primary):
        try:
            check_age = url == primary and feed_url() == FEED_URL
            saved = download_newer(url, path, file_format, have_at, check, strict=True,
                                   https_only=url.startswith("https://") or (https_only and not url.startswith("file:")),
                                   min_stamp=time.time() - DAILY_MAX_AGE if check_age else None)
            return saved or (stale is not None and stale.saved)
        except StaleFeed as e:
            stale = e
            have_at = max(have_at, e.stamp)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as e:
            error = e
    if stale is not None:
        return stale.saved
    raise error


def download_newer(url, path, file_format, have_at=0, check=None, strict=False, *, https_only=False, public=False,
                   min_stamp=None, now=None):
    """Save the JSON file at `url` to `path` when it has `file_format` and is newer ("fetched_at") than
    `have_at`; True if it did. A file of another format (a newer program's) is left alone. `check(path)`
    reads the downloaded copy back: a file it can't read (None or an error) replaces nothing.
    In strict mode the caller can distinguish a valid unchanged file from a failed source.
    min_stamp reports a stale upstream after saving any usable improvement to the local copy."""
    if https_only and not url.startswith("https://"):
        raise ValueError("the draft model requires HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "dota-draft-helper", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=120) as resp:
        if https_only and not resp.geturl().startswith("https://"):
            raise ValueError("the draft model requires HTTPS after redirects")
        raw = json.load(resp)
    if not isinstance(raw, dict) or raw.get("format") != file_format:
        if strict:
            raise ValueError("файл данных другой версии — обнови программу")
        return False
    saved = save_newer(raw, path, have_at, check, strict, public=public, now=now)
    if min_stamp is not None and raw["fetched_at"] < min_stamp:
        raise StaleFeed(raw["fetched_at"], saved)
    return saved


def save_newer(raw, path, have_at, check, strict=False, *, public=False, now=None):
    """Validate and atomically publish a download or a locally built replacement."""
    if public and check is None:
        raise ValueError("public files require a validator")
    stamp = raw.get("fetched_at")
    if not valid_stamp(stamp, now):
        raise ValueError("invalid publication date")
    if stamp <= have_at and not (strict and check):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        tmp.write_text(json.dumps(raw, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if check and check(tmp) is None:
            raise ValueError("the file can't be read, the old copy stays")
        if stamp <= have_at:
            return False
        if public:
            # A server timer may have published a newer file while we were fetching or building.
            tmp.chmod(0o644)
            current = check(path)
            current_stamp = current.get("fetched_at") if isinstance(current, dict) else getattr(current, "fetched_at", 0)
            if stamp <= (current_stamp or 0):
                return False
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _save(raw):
    """Write the cache only if it reads back (a broken feed file used to replace a good cache)."""
    text = json.dumps(raw)
    hero_data = HeroData(json.loads(text))
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(CACHE_FILE)
    return hero_data


def _download_feed(url):
    request = urllib.request.Request(url, headers={"User-Agent": "dota-draft-helper", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=60) as resp:
        if url.startswith("https://") and not resp.geturl().startswith("https://"):
            raise ValueError("the statistics feed requires HTTPS after redirects")
        raw = json.load(resp)
    if raw.get("format") != CACHE_FORMAT:
        raise ValueError("файл статистики другой версии — обнови программу")
    raw["downloaded_at"] = time.time()
    raw["feed_location"] = url
    raw.pop("bundled", None)
    return raw


def fetch(progress=None):
    """Your own STRATZ token first, then the shared feed, then OpenDota. A STRATZ or feed failure
    raises, so the previous data stays in use. Saves the cache and returns it."""
    primary = feed_url()
    if not stratz.token() and primary:
        error = None
        fallback = None
        have = load_cache()
        for url in feed_candidates(primary):
            try:
                raw = _download_feed(url)
                HeroData(raw)  # validate the complete shape before touching the saved copy
                if not raw.get("heroes") or not raw.get("matchups"):
                    raise ValueError("пустая статистика")
                if not valid_stamp(raw["fetched_at"]):
                    raise ValueError("неверная дата статистики")
                if fallback and raw["fetched_at"] <= fallback["fetched_at"]:
                    break
                if have and raw["fetched_at"] < have.fetched_at:
                    if (primary == FEED_URL and url == BACKUP_FEED
                            and have.fetched_at - raw["fetched_at"] <= BACKUP_LAG
                            and time.time() - have.fetched_at <= 36 * 3600):
                        return have
                    raise ValueError("сервер вернул данные старее сохранённых")
                if url == FEED_URL and time.time() - raw["fetched_at"] > STATS_MAX_AGE:
                    fallback = raw
                    continue
                return _save(raw)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as e:
                error = e
        if fallback:
            return _save(fallback)
        raise error
    return _save(collect(progress))


def _hero_stats(use_stratz):
    try:
        stats = _get("/heroStats")
        if not isinstance(stats, list) or not stats:
            raise ValueError("OpenDota returned no heroes")
        heroes = {}
        for h in stats:
            if (type(h["id"]) is not int or h["id"] <= 0 or h["id"] in heroes
                    or not isinstance(h["localized_name"], str) or not h["localized_name"].strip()
                    or not isinstance(h["roles"], list) or type(h["pub_pick"]) is not int
                    or type(h["pub_win"]) is not int or not 0 <= h["pub_win"] <= h["pub_pick"]):
                raise ValueError("invalid OpenDota hero")
            heroes[h["id"]] = {"name": h["localized_name"], "roles": h["roles"],
                               "pub_pick": h["pub_pick"], "pub_win": h["pub_win"]}
        return heroes
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
        if not use_stratz:
            raise  # The local list has names only. OpenDota mode needs its actual win counts.
        catalog = json.loads((paths.BUNDLED / "assets" / "heroes.json").read_text(encoding="utf-8"))
        if not catalog:
            raise ValueError("empty hero catalog")
        return {h["id"]: {"name": h["name"], "roles": [], "pub_pick": 0, "pub_win": 0} for h in catalog}


def collect(progress=None, *, local_valve=None):
    """Collect STRATZ or OpenDota numbers. The server passes its validated Valve export directly."""
    use_stratz = bool(stratz.token())
    heroes = _hero_stats(use_stratz)
    raw = {"fetched_at": time.time(), "heroes": heroes, "source": "opendota", "format": CACHE_FORMAT}
    if use_stratz:
        # strictly STRATZ: if it fails, the error goes up and the previous STRATZ data stays in use
        numbers = stratz.fetch(list(heroes), progress)
        for hero_id, (games, wins) in numbers["base"].items():
            if hero_id in heroes:
                heroes[hero_id]["pub_pick"], heroes[hero_id]["pub_win"] = games, wins
        raw.update(source="stratz", week=numbers["week"], weeks=numbers["weeks"], bracket=numbers["bracket"],
                   matchups=numbers["matchups"], synergy=numbers["synergy"], positions=numbers["positions"],
                   lanes=numbers["lanes"], site_offsets=numbers["site_offsets"], site_weeks=numbers["site_weeks"])
        valve = local_valve if local_valve is not None else current_valve()
        if valve:
            apply_valve(raw, valve)
    if raw["source"] == "opendota":
        raw["matchups"] = _fetch_opendota_matchups(heroes, progress)
    # the end of the download, after current_valve() wrote its file: valve_file_changed() compares the two, and
    # with the start of the download every check asked for a new one (all of STRATZ every ~12 minutes)
    raw["fetched_at"] = time.time()
    return raw


if __name__ == "__main__":
    # `python data.py` refreshes the cache by hand
    data = fetch(lambda n, total: print(f"\r{n}/{total}", end="", file=sys.stderr))
    print(f"\nSaved {len(data.heroes)} heroes to {CACHE_FILE}")
