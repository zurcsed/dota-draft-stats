"""Offline guide & reference engine for Dota 2's Dark Carnival («Балаган безумия»).

The shared feed supplies the validated @KSGDOTA_bot catalog. A bundled copy of
assets/dark_carnival.json keeps the guide available offline.
"""
import json
import re
import threading
from pathlib import Path

import data
import names_ru
import paths

FORMAT = 4
REFRESH = 24 * 3600  # daily refresh from @KSGDOTA_bot via shared feed
CACHE_FILE = paths.CACHE / "dark_carnival.json"
CATALOG_FILE = paths.BUNDLED / "assets" / "dark_carnival.json"
PROGRESS_FILE = paths.CACHE / "carnival_progress.json"
TIER_ORDER = {"S": 0, "A": 1, "B": 2, "C": 3, "N": 4}
ITEM_SLOTS = (
    "slot0", "slot1", "slot2", "slot3", "slot4", "slot5",
    "backpack0", "backpack1", "backpack2", "neutral0",
    "stash0", "stash1", "stash2", "stash3", "stash4", "stash5",
)


_cache_lock = threading.Lock()
_cached_key = None
_cached_bundle = None


def valid_catalog(raw, now=None):
    """Validate a format-4 @KSGDOTA_bot catalog before trusting or replacing the saved copy."""
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        return False
    stamp = raw.get("fetched_at")
    if stamp is not None and not data.valid_stamp(stamp, now):
        return False
    hero_rows = raw.get("heroes")
    if not isinstance(hero_rows, list) or len(hero_rows) < 20:
        return False
    if not all(isinstance(h, dict) and type(h.get("id")) is int and h.get("name") for h in hero_rows):
        return False
    up = raw.get("upgrades")
    branches = up.get("branches") if isinstance(up, dict) else None
    if not isinstance(branches, list) or len(branches) != 8:
        return False
    for branch in branches:
        nodes = branch.get("nodes") if isinstance(branch, dict) else None
        if not isinstance(nodes, list) or len(nodes) != 8 or not all(isinstance(n, dict) for n in nodes):
            return False
    return True


def _read_one(path, now=None):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not valid_catalog(raw, now):
        return None
    raw["fetched_at"] = raw.get("fetched_at") or 0
    return raw


def load_published(path, now=None):
    """Reject invalid dates before a remote catalog can replace a working copy."""
    raw = _read_one(path, now)
    return raw if raw and data.valid_stamp(raw["fetched_at"], now) else None


def _mtime(path):
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return 0


def _empty_bundle():
    return {
        "format": FORMAT,
        "fetched_at": 0,
        "tiers": [],
        "heroes": [],
        "upgrades": {"branches": [], "budgets": [6, 12, 18, 24, 30, 80]},
    }


def load(path=None, now=None):
    """Load one validated file, or the newest valid copy between cache/dark_carnival.json and bundled assets."""
    global _cached_key, _cached_bundle
    if path is not None:
        return _read_one(path, now)
    if now is not None:
        candidates = [raw for raw in (_read_one(CACHE_FILE, now), _read_one(CATALOG_FILE, now)) if raw]
        return max(candidates, key=lambda raw: raw.get("fetched_at", 0), default=None) or _empty_bundle()
    with _cache_lock:
        key = (_mtime(CACHE_FILE), _mtime(CATALOG_FILE))
        if _cached_bundle is not None and key == _cached_key:
            return _cached_bundle
        candidates = [raw for raw in (_read_one(CACHE_FILE), _read_one(CATALOG_FILE)) if raw]
        best = max(candidates, key=lambda raw: raw.get("fetched_at", 0), default=None) or _empty_bundle()
        _cached_key = key
        _cached_bundle = best
        return best


def _clear_load_cache():
    global _cached_key, _cached_bundle
    with _cache_lock:
        _cached_key = None
        _cached_bundle = None


load.cache_clear = _clear_load_cache


def is_dark_carnival(gsi_packet):
    """True when GSI reports the Dark Carnival («Балаган безумия») map or custom game."""
    if not isinstance(gsi_packet, dict):
        return False
    map_name = (gsi_packet.get("map_name") or "").strip().lower()
    custom_game = (gsi_packet.get("custom_game") or "").strip().lower()
    return (
        map_name == "camp"
        or "dark_carnival" in map_name
        or "dark_carnival" in custom_game
        or "midway" in custom_game
    )


def _norm(text):
    return re.sub(r"[^a-z0-9а-я]+", " ", str(text or "").lower().replace("ё", "е")).strip()


def heroes(filter_key="all", query="", bundle=None):
    """Hero guides in canonical @KSGDOTA_bot tier order (S -> A -> B -> C -> N), filtered and searched."""
    data = bundle or load()
    items = list(data.get("heroes", ()))
    if filter_key in ("S", "A", "B", "C", "N"):
        items = [h for h in items if h.get("tier") == filter_key]
    elif filter_key == "free":
        items = [h for h in items if h.get("free")]
    elif filter_key == "locked":
        items = [h for h in items if h.get("locked")]
    elif filter_key == "new":
        items = [h for h in items if h.get("is_new") or h.get("tier") == "N"]
    raw_q = (query or "").strip().lower().replace("ё", "е")
    if raw_q:
        q = _norm(raw_q)
        q_compact = q.replace(" ", "")
        matched = []
        for h in items:
            ru, nicks = names_ru.RU.get(h["id"], ("", ()))
            fields = (h.get("name") or "", ru, *nicks, h.get("slug") or "", h.get("role") or "")
            if q:
                if any(q in (fn := _norm(f)) or q_compact in fn.replace(" ", "") for f in fields):
                    matched.append(h)
            elif any(raw_q in str(f).lower().replace("ё", "е") for f in fields):
                matched.append(h)
        items = matched
    return items


def tiers(bundle=None):
    """Return tier descriptors [{key, desc}, ...] in display order."""
    data = bundle or load()
    return list(data.get("tiers") or ())


def relic_info(slug, bundle=None):
    """Return {name, cost, recipe, role, icon} for a relic slug."""
    data = bundle or load()
    cat = data.get("relics_catalog") or {}
    entry = cat.get(slug)
    if entry:
        return entry
    return {
        "name": " ".join(w.capitalize() for w in str(slug or "").split("_")),
        "cost": "",
        "recipe": "",
        "role": "",
        "icon": f"ksg_relics/{slug}.png",
    }


def souvenir_info(slug, bundle=None):
    """Return {name, icon} for a souvenir slug."""
    data = bundle or load()
    cat = data.get("souvenirs_catalog") or {}
    entry = cat.get(slug)
    if entry:
        return entry
    return {
        "name": " ".join(w.capitalize() for w in str(slug or "").split("_")),
        "icon": f"ksg_souv/{slug}.png",
    }


def hero_upgrade_sets(hero_id, budget, bundle=None):
    """Return (taken_by_branch, added_by_branch) dicts of node index sets (1..8) for hero_id & budget.

    'taken_by_branch' holds nodes already selected at the previous budget step, while
    'added_by_branch' holds nodes newly added at the current budget step.
    """
    data = bundle or load()
    up = data.get("upgrades") or {}
    budgets = list(up.get("budgets") or (6, 12, 18, 24, 30, 80))
    entry = hero_guide(hero_id, data)
    if not entry:
        return {}, {}
    plans = entry.get("upgrades") or {}
    cur_plan = plans.get(str(budget)) or {}
    prev_plan = {}
    if budget in budgets:
        pos = budgets.index(budget)
        if pos > 0:
            prev_plan = plans.get(str(budgets[pos - 1])) or {}
    def _node_set(nodes):
        if not isinstance(nodes, (list, tuple, set)):
            return set()
        out = set()
        for x in nodes:
            if type(x) is bool or isinstance(x, float):
                continue
            try:
                out.add(int(x))
            except (TypeError, ValueError):
                continue
        return out

    taken, added = {}, {}
    if not isinstance(cur_plan, dict):
        return taken, added
    if not isinstance(prev_plan, dict):
        prev_plan = {}
    for bid, nodes in cur_plan.items():
        cur_set = _node_set(nodes)
        prev_set = _node_set(prev_plan.get(bid))
        t_set = cur_set & prev_set
        a_set = cur_set - prev_set
        if t_set:
            taken[bid] = t_set
        if a_set:
            added[bid] = a_set
    return taken, added


def hero_guide(hero_id, bundle=None):
    if not hero_id:
        return None
    data = bundle or load()
    for entry in data.get("heroes", ()):
        if entry["id"] == hero_id:
            return entry
    return None


def hero_by_slug(slug, bundle=None):
    if not slug:
        return None
    data = bundle or load()
    for entry in data.get("heroes", ()):
        if entry.get("slug") == slug:
            return entry
    return None


def owned_items(gsi_items):
    """Set of raw GSI item names (e.g. 'item_power_treads', 'item_dc_spell_prism')."""
    if not isinstance(gsi_items, dict):
        return set()
    found = set()
    for slot in ITEM_SLOTS:
        entry = gsi_items.get(slot)
        if isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and name and name != "empty":
                found.add(name)
    return found


def item_is_owned(item_id, item_name, owned_raw):
    """True when a recipe component or build item matches any raw GSI item string."""
    if not owned_raw:
        return False
    if item_id and item_id in owned_raw:
        return True
    target = _norm(item_name)
    if not target:
        return False
    for raw in owned_raw:
        cleaned = _norm(raw.removeprefix("item_dc_").removeprefix("item_").replace("_", " "))
        if cleaned and (cleaned == target or cleaned in target or target in cleaned):
            return True
    return False


def upgrades(bundle=None):
    """Return the Dark Carnival «Прокачка» 8x8 upgrade tree from dark_carnival.json."""
    data = bundle or load()
    return data.get("upgrades") or {}


def load_progress(path=None):
    target = Path(path) if path else PROGRESS_FILE
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except (OSError, ValueError):
        pass
    return {"checked": {}, "budget": "15-19", "diff": 2}


def save_progress(progress, path=None):
    target = Path(path) if path else PROGRESS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
