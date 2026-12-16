"""Builds the shared statistics file (the "feed") that the helper downloads when it has no token.

Run by GitHub Actions every 6 hours (.github/workflows/feed.yml) with the STRATZ_TOKEN secret:
    python build_feed.py site/stats.json
The file is the helper's own cache format without the "with allies" table (not used) and without
lane pairs too rare to be used, ~350 KB + lanes.
    python build_feed.py --check-valve site/stats.json
fails when the file has no fresh Valve numbers from our server (the collector or the export stopped).
Next to stats.json it puts the files of the build page, which every helper downloads too:
- builds.json: items, skill order, talents and net worth of strong players (builds.py, STRATZ), rebuilt
  once a day, else the published copy is kept;
- protracker.json: daily STRATZ builds from our server (hybrid_builds.py); when the server
  has none, the published copy is kept.
"""
import http.client
import json
import os
import sys
import urllib.error
import urllib.request
import time
from pathlib import Path

import builds
import dark_carnival
import data
import draft_prediction
import protracker
import stratz

MIN_LANE_GAMES = 100  # scoring.MIN_PAIR_GAMES: rarer lane pairs are never used (scoring.py is not in feed-repo)
PROTRACKER_URL = "https://drafthelper.ru/protracker.json"  # our server (server/setup.sh); PROTRACKER_URL overrides
CARNIVAL_URL = "https://drafthelper.ru/dark_carnival.json"  # hourly mirror of the catalog from GitHub Actions
BUILDS_URL = "https://drafthelper.ru/builds.json"  # hourly mirror of builds.json from GitHub Actions
PAGES_BASE = data.FEED_URL.rsplit("/", 1)[0] + "/"
# the server exports once a day, so its newest match is up to ~a day old; older means it stopped
VALVE_FRESH_HOURS = 36
RUN_EVERY = 6 * 3600  # .github/workflows/feed.yml
GET_RETRIES = 3
GET_RETRY_PAUSE = 5


def valve_problem(raw, now=None):
    """Why the feed's Valve numbers are missing or old, or None when they are fine."""
    now = time.time() if now is None else now
    valve = raw.get("valve") if isinstance(raw, dict) else None
    if not isinstance(valve, dict) or not valve:
        return "no Valve numbers in the feed: the server's file is missing, too small or older than 3 days"
    to = valve.get("to")
    if not data.valid_stamp(to, now):
        return "invalid Valve match timestamp in the feed"
    hours = (now - to) / 3600
    if hours > VALVE_FRESH_HOURS:
        return f"the newest Valve match is {hours:.0f} hours old: is the export on the server running?"
    return None


def _get_json(url, retries=GET_RETRIES, pause=GET_RETRY_PAUSE):
    """The JSON at `url`, or None when it can't be had."""
    headers = {"User-Agent": "dota-draft-helper", "Cache-Control": "no-cache", "Pragma": "no-cache"}
    bust = url.startswith(PAGES_BASE)
    for attempt in range(retries):
        last = attempt == retries - 1
        target = f"{url}{'&' if '?' in url else '?'}_={int(time.time())}_{attempt}" if bust else url
        try:
            with urllib.request.urlopen(urllib.request.Request(target, headers=headers), timeout=120) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in data.RETRY_CODES and not last:
                time.sleep(data.retry_pause(e, pause))
                continue
            print(f"{url}: {e}", file=sys.stderr)
            return None
        except (OSError, ValueError, http.client.HTTPException) as e:
            if not last:
                time.sleep(pause)
                continue
            print(f"{url}: {e}", file=sys.stderr)
            return None
    return None


def _write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {path} ({path.stat().st_size // 1024} KB)", file=sys.stderr)


def publish_draft_prediction(folder, get, now=None):
    filename = draft_prediction.FILENAME
    best, newest = None, 0
    for url in (draft_prediction.BACKUP_URL, data.feed_file_url(filename)):
        raw = get(url)
        model = draft_prediction.parse(raw, weekly=True, now=now)
        if model and model.fetched_at > newest:
            best, newest = raw, model.fetched_at
    if best:
        _write(folder / filename, best)


def build_files(statistics, folder, now=None, get=None):
    """builds.json and protracker.json into `folder`: fresh ones when due and possible, else the published
    copies, so a failure here never takes the build page away from the helpers."""
    fixed_now = now
    now = time.time() if fixed_now is None else fixed_now
    get = get or _get_json
    build_copies = (get(data.feed_file_url("builds.json")), get(os.environ.get("BUILDS_URL") or BUILDS_URL))
    published = max(
        (raw for raw in build_copies
         if isinstance(raw, dict) and raw.get("format") == builds.FORMAT and builds.valid_builds(raw, now)),
        key=lambda raw: raw["fetched_at"], default=None,
    )
    # the job runs every RUN_EVERY: waiting for a full day missed the run after it, so builds were ~30 hours old
    if published and 0 <= now - published["fetched_at"] < builds.REFRESH - RUN_EVERY:
        fresh = published  # rebuilt less than a day ago
    else:
        try:
            fresh = builds.fetch(statistics.positions)
            if not builds.valid_builds(fresh, fixed_now):
                raise ValueError("the fetched builds contain no usable data")
        except Exception as e:  # STRATZ down and so on
            print(f"builds: {e}", file=sys.stderr)
            fresh = published
    if fresh:
        _write(folder / "builds.json", fresh)
    copies = (get(os.environ.get("PROTRACKER_URL") or PROTRACKER_URL), get(data.feed_file_url("protracker.json")))
    pro = max((raw for raw in copies if protracker.parse(raw, now=fixed_now)),
              key=lambda raw: (not bool(raw.get("incomplete")), raw["fetched_at"]), default=None)
    if pro:
        _write(folder / "protracker.json", dict(pro, attribution=pro.get("attribution") or protracker.ATTRIBUTION))
    publish_dark_carnival(folder, get, now=fixed_now)
    publish_draft_prediction(folder, get, now=fixed_now)


def publish_dark_carnival(folder, get, now=None):
    """Publish the newest valid @KSGDOTA_bot dark_carnival.json from server, Pages, or a fresh bundled seed."""
    now = time.time() if now is None else now
    best, newest = None, 0
    for url in (os.environ.get("CARNIVAL_URL") or CARNIVAL_URL, data.feed_file_url("dark_carnival.json")):
        raw = get(url)
        if dark_carnival.valid_catalog(raw, now):
            stamp = raw.get("fetched_at")
            if data.valid_stamp(stamp, now) and stamp >= newest:
                best, newest = raw, stamp
    seed = dark_carnival.load_published(dark_carnival.CATALOG_FILE, now)
    if seed and 0 <= now - seed["fetched_at"] <= data.DAILY_MAX_AGE and seed["fetched_at"] > newest:
        best = seed
    if best:
        _write(folder / "dark_carnival.json", best)
    return bool(best)


def read_stats(path, now=None):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if (raw.get("format") != data.CACHE_FORMAT or not data.valid_stamp(raw.get("fetched_at"), now)
                or not raw.get("heroes") or not raw.get("matchups")):
            return None
        return data.HeroData(raw)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def check_files(folder, now=None):
    """Reject a broken or missing file before a Pages deployment replaces the entire feed."""
    for name, loader in (("stats.json", lambda p: read_stats(p, now)),
                         ("builds.json", lambda p: builds.load(p, now)),
                         ("protracker.json", lambda p: protracker.load(p, now=now)),
                         (draft_prediction.FILENAME, lambda p: draft_prediction.load_weekly(p, now)),
                         ("dark_carnival.json", lambda p: dark_carnival.load_published(p, now))):
        value = loader(folder / name)
        if not value or (isinstance(value, dict) and not data.valid_stamp(value.get("fetched_at"), now)):
            return f"Missing or invalid feed file: {name}"
    return None


FRESHNESS_LIMITS = (
    ("stats.json", lambda p, n: read_stats(p, n), 36 * 3600),
    ("builds.json", lambda p, n: builds.load(p, n), 48 * 3600),
    ("protracker.json", lambda p, n: protracker.load(p, now=n), 48 * 3600),
    (draft_prediction.FILENAME, lambda p, n: draft_prediction.load_weekly(p, n), 36 * 3600),
    ("dark_carnival.json", lambda p, n: dark_carnival.load_published(p, n), 36 * 3600),
)


def check_freshness(folder, now=None):
    """Flag any stale or incomplete published file after the artifact is uploaded."""
    now = time.time() if now is None else now
    problems = []
    for name, loader, max_age in FRESHNESS_LIMITS:
        value = loader(folder / name, now)
        if not value:
            problems.append(f"{name}: missing or invalid")
            continue
        stamp = value["fetched_at"] if isinstance(value, dict) else value.fetched_at
        if not data.valid_stamp(stamp, now):
            problems.append(f"{name}: invalid timestamp")
            continue
        age = now - stamp
        if age > max_age:
            problems.append(f"{name}: {age / 3600:.1f}h old (limit {max_age // 3600}h)")
        if name == "protracker.json" and value.get("incomplete"):
            problems.append("protracker.json: incomplete build run")
    return "; ".join(problems) if problems else None


def compact_stats(raw):
    """Use the same reduced table on Pages and on the standalone mirror."""
    raw = raw.copy()
    raw.pop("synergy", None)
    raw["lanes"] = {hero: {position: {partner: cell for partner, cell in partners.items() if cell[0] >= MIN_LANE_GAMES}
                           for position, partners in by_position.items()}
                    for hero, by_position in raw.get("lanes", {}).items()}
    return raw


def main(target):
    if not stratz.token():
        sys.exit("STRATZ_TOKEN is not set")
    raw = data.collect(lambda n, total: print(f"{n}/{total}", end="\r", file=sys.stderr))
    if raw["source"] != "stratz":
        sys.exit("STRATZ data was not collected")
    build_files(data.HeroData(raw), Path(target).parent)
    # collect() already put our server's Valve numbers in (VALVE_STATS_URL or data.VALVE_URL); say if it did not
    print("Valve numbers: " + (f"{raw['valve']['matches']} matches" if raw.get("valve") else "none, STRATZ's stay"),
          file=sys.stderr)
    raw = compact_stats(raw)
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"\nwrote {path} ({path.stat().st_size // 1024} KB), weeks {raw['weeks']}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--check-files"]:
        sys.exit(check_files(Path(sys.argv[2])))
    if sys.argv[1:2] == ["--check-freshness"]:
        sys.exit(check_freshness(Path(sys.argv[2])))
    if sys.argv[1:2] == ["--check-valve"]:
        problem = valve_problem(json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")))
        sys.exit(problem)  # None = success
    main(sys.argv[1] if len(sys.argv) > 1 else "site/stats.json")
