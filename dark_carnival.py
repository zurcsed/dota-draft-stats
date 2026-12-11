"""Offline guide & reference engine for Dota 2's Dark Carnival («Балаган безумия»).

All data is parsed from battlepass.ru by carnival_scrape.py into assets/dark_carnival.json
(bundled inside the EXE) with zero runtime network requests.
"""
import json
import re
from functools import lru_cache
from pathlib import Path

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
SHOP_ALIASES = {
    "вг": "vanguard",
    "вангуард": "vanguard",
    "фейзы": "phase boots",
    "пт": "power treads",
    "тревела": "boots of travel",
    "арканы": "arcane boots",
    "армлет": "armlet",
    "линза": "aether lens",
    "мека": "mekansm",
    "кая": "kaya",
    "саша": "sange",
    "яша": "yasha",
    "фалькон": "falcon blade",
    "драгон": "dragon lance",
    "пика": "hurricane pike",
    "маел": "maelstrom",
    "молнии": "maelstrom",
    "блинк": "blink",
    "дагер": "blink",
    "бкб": "black king bar",
    "хекс": "scythe of vyse",
    "диффуз": "diffusal",
    "аганим": "aghanim",
    "тараска": "heart",
    "шива": "shiva",
    "кримсон": "crimson",
    "октарин": "octarine",
    "пайп": "pipe",
    "владмир": "vladmir",
    "вамбрейс": "vambrace",
    "брасер": "bracer",
    "нуль": "null talisman",
    "врейс": "wraith band",
    "призма": "spell prism",
    "баллиста": "ballista",
    "телескоп": "telescope",
    "паладин": "paladin sword",
}
DIFFICULTY_HP_MULT = {0: 1.0, 1: 1.35, 2: 1.75}


_cached_key = None
_cached_bundle = None


def valid_catalog(raw):
    """Validate a format-4 @KSGDOTA_bot catalog before trusting or replacing the saved copy."""
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        return False
    stamp = raw.get("fetched_at")
    if stamp is not None and (type(stamp) not in (int, float) or not 0 < stamp <= 253402300799):
        return False
    hero_rows = raw.get("heroes")
    if not isinstance(hero_rows, list) or len(hero_rows) < 20:
        return False
    if not all(isinstance(h, dict) and isinstance(h.get("id"), int) and h.get("name") for h in hero_rows):
        return False
    up = raw.get("upgrades")
    branches = up.get("branches") if isinstance(up, dict) else None
    if not isinstance(branches, list) or len(branches) != 8:
        return False
    return all(isinstance(b, dict) and len(b.get("nodes") or ()) == 8 for b in branches)


def _read_one(path):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not valid_catalog(raw):
        return None
    raw.setdefault("fetched_at", 0)
    return raw


def _mtime(path):
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return 0


def load(path=None):
    """Load one validated file, or the newest valid copy between cache/dark_carnival.json and bundled assets."""
    global _cached_key, _cached_bundle
    if path is not None:
        return _read_one(path)
    key = (_mtime(CACHE_FILE), _mtime(CATALOG_FILE))
    if _cached_bundle is not None and key == _cached_key:
        return _cached_bundle
    candidates = [raw for raw in (_read_one(CACHE_FILE), _read_one(CATALOG_FILE)) if raw]
    best = max(candidates, key=lambda raw: raw.get("fetched_at", 0), default=None)
    if best is None:
        # Fallback to raw bundled file if present without strict checks
        best = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    _cached_key = key
    _cached_bundle = best
    return best


def _clear_load_cache():
    global _cached_key, _cached_bundle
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
    return re.sub(r"[^a-z0-9а-яё]+", " ", str(text or "").lower()).strip()


def expand_alias(query):
    raw = (query or "").strip().lower()
    if not raw:
        return ""
    if raw in SHOP_ALIASES:
        return SHOP_ALIASES[raw]
    for alias, target in SHOP_ALIASES.items():
        if raw == alias or (len(raw) >= 3 and alias.startswith(raw)):
            return target
    return raw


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
    q = (query or "").strip().lower()
    if q:
        matched = []
        for h in items:
            en = (h.get("name") or "").lower()
            role = (h.get("role") or "").lower()
            ru, nicks = names_ru.RU.get(h["id"], ("", ()))
            aliases = " ".join(nicks).lower()
            if q in en or q in ru.lower() or q in aliases or q in (h.get("slug") or "") or q in role:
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
    taken, added = {}, {}
    for bid, nodes in cur_plan.items():
        cur_set = set(int(x) for x in (nodes or ()))
        prev_set = set(int(x) for x in (prev_plan.get(bid) or ()))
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


def item_info(item_key, item_name="", bundle=None):
    """(display_name, recipe_text, note_text, is_antique) for an item key or display name."""
    data = bundle or load()
    recipes = data.get("recipes") or {}
    entry = None
    if item_key:
        entry = recipes.get(item_key)
    if not entry and item_name:
        entry = recipes.get(item_name.lower())
    if not entry and item_key:
        stripped = item_key.removeprefix("item_dc_").removeprefix("item_").replace("_", " ").lower()
        entry = recipes.get(stripped)
    if entry:
        return (
            entry.get("name") or item_name or item_key,
            entry.get("recipe", ""),
            entry.get("note", ""),
            bool(entry.get("antique")),
        )
    fallback = item_name or (item_key or "").removeprefix("item_dc_").removeprefix("item_").replace("_", " ").title()
    return fallback, "", "", False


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


def shop_relics_for(hero_id, query="", owned_raw=(), bundle=None):
    """Hero-pool relics matching a shop component query, ranked by GSI craft readiness."""
    data = bundle or load()
    entry = hero_guide(hero_id, data)
    slugs = set(entry.get("relics") or ()) if entry else None
    q = expand_alias(query)
    qn = _norm(q)

    results = []
    for rel in data.get("relics") or ():
        if slugs is not None and rel["slug"] not in slugs:
            continue
        options = rel.get("options") or [[]]
        if qn:
            hay = [_norm(rel["name"]), _norm(rel.get("desc", ""))]
            for opt in options:
                hay.extend(_norm(p) for p in opt)
            if not any(qn in h for h in hay):
                continue
        best_opt = options[0] if options else []
        best_have = []
        for opt in options:
            have = [p for p in opt if item_is_owned("", p, owned_raw)]
            if len(have) > len(best_have):
                best_opt, best_have = opt, have
        results.append({
            "slug": rel["slug"],
            "name": rel["name"],
            "cost": rel.get("cost") or 0,
            "recipe_cost": rel.get("recipe_cost") or 0,
            "parts": best_opt,
            "all_options": options,
            "have_parts": set(best_have),
            "have_count": len(best_have),
            "total_parts": len(best_opt),
            "desc": rel.get("desc", ""),
            "stats": rel.get("stats") or [],
            "in_ach": bool(rel.get("in_ach")),
        })

    results.sort(key=lambda r: (
        -(r["have_count"] / max(1, r["total_parts"])),
        -r["have_count"],
        r["cost"],
        r["name"],
    ))
    return results


def gear_depths(hero_entry, budget_bucket="15-19", bundle=None):
    """Return {branch_id: recommended_depth (0..8)} for a hero and gear-point budget bucket."""
    if isinstance(hero_entry, dict):
        tree = hero_entry.get("tree") or {}
        for bk in tree.get("budgets") or ():
            if bk.get("bucket") == budget_bucket and isinstance(bk.get("depth"), dict):
                return bk["depth"]
    # Fallback heuristic for locked heroes or missing budget bucket
    data = bundle or load()
    verdict = (hero_entry or {}).get("gear_verdict") or ""
    scale = {"0-9": 1, "10-14": 2, "15-19": 3, "20-29": 4, "30+": 6}.get(budget_bucket, 3)
    depths = {
        "moshch": min(8, scale),
        "vezenie": min(8, scale),
        "resursy": min(8, max(1, scale - 1)),
        "lavka": min(8, max(0, scale - 1)),
        "skidki": min(8, max(0, scale - 2)),
        "vyzhivanie": min(8, max(0, scale - 2)),
        "ataka": min(8, scale if verdict == "ataka" else max(0, scale - 2)),
        "zaklinaniya": min(8, scale if verdict == "zaklinaniya" else max(0, scale - 2)),
    }
    return depths


def bosses_for_round(round_index, bundle=None):
    data = bundle or load()
    bosses = data.get("bosses") or []
    if round_index in (14, 15):
        return [b for b in bosses if b.get("round") in (14, 15)]
    return [b for b in bosses if b.get("round") == round_index]


def round_info(round_index, bundle=None):
    data = bundle or load()
    for r in data.get("rounds") or ():
        if r.get("index") == round_index:
            return r
    return None


def _fmt_vals(vals):
    out = []
    for x in vals or ():
        if isinstance(x, list) and len(x) >= 2:
            out.append(f"ур.{x[0]} {x[1]}")
        else:
            out.append(str(x))
    return " / ".join(out)


def search_database(category="all", query="", hero_id=None, bundle=None, limit=80):
    """Unified offline search across affixes, souvenirs, relics, achievements, duos, eldritch."""
    data = bundle or load()
    entry = hero_guide(hero_id, data) if hero_id else None
    hero_slug = entry.get("slug") if entry else None
    q = expand_alias(query)
    qn = _norm(q)
    raw_q = (query or "").strip().lower()
    rows = []

    def matches(*fields):
        if not raw_q:
            return True
        for f in fields:
            fl = str(f or "").lower()
            if raw_q in fl or (qn and qn in _norm(fl)):
                return True
        return False

    if category in ("all", "affix"):
        for aff in data.get("affixes") or ():
            if hero_id and aff.get("hero") != hero_id:
                continue
            vals = _fmt_vals(aff.get("vals"))
            if matches(aff.get("ability"), aff.get("label"), aff.get("slug"), vals):
                rows.append({
                    "cat": "affix",
                    "title": f"{aff['ability']} · {aff['label']}",
                    "meta": f"{vals}" if vals else aff.get("kind", ""),
                    "desc": f"Герой: {aff.get('slug', '')}",
                })

    if category in ("all", "souvenir"):
        for s in data.get("souvenirs") or ():
            if hero_slug and hero_slug not in (s.get("heroes") or ()) and hero_slug not in (s.get("flex") or ()):
                continue
            augs = "; ".join(f"{a['l']}: {_fmt_vals(a.get('c'))}" for a in (s.get("augs") or [])[:2])
            if matches(s.get("name"), s.get("desc"), augs, s.get("attack")):
                atk = {"melee": "ближн.", "ranged": "дальн."}.get(s.get("attack"), "общий")
                rows.append({
                    "cat": "souvenir",
                    "title": s["name"],
                    "meta": f"{s.get('cost', 0)}g · {atk}",
                    "desc": s.get("desc", "") + (f" | Примочки: {augs}" if augs else ""),
                })

    if category in ("all", "relic"):
        for r in data.get("relics") or ():
            if hero_slug and hero_slug not in (r.get("heroes") or ()):
                continue
            rec = " / ".join(" + ".join(opt) for opt in (r.get("options") or ()))
            if matches(r.get("name"), r.get("desc"), rec, " ".join(r.get("stats") or ())):
                rows.append({
                    "cat": "relic",
                    "title": r["name"],
                    "meta": f"{r.get('cost', 0)}g" + (" · достиж." if r.get("in_ach") else ""),
                    "desc": f"Рецепт: {rec} (+{r.get('recipe_cost', 0)}g). {r.get('desc', '')}",
                    "check_id": f"relic:{r['slug']}" if r.get("in_ach") else None,
                })

    if category in ("all", "ach"):
        for a in data.get("achievements") or ():
            if matches(a.get("desc"), a.get("group"), a.get("reward")):
                meta = a.get("group", "")
                if a.get("ch2"):
                    meta += " · Финал"
                rows.append({
                    "cat": "ach",
                    "title": a["desc"],
                    "meta": meta,
                    "desc": f"Награда: {a['reward']}" if a.get("reward") else "",
                    "check_id": f"ach:{a['id']}",
                })

    if category in ("all", "duo"):
        for d in data.get("duos") or ():
            if hero_slug and hero_slug not in (d.get("slug_a"), d.get("slug_b")):
                continue
            if matches(d.get("name_a"), d.get("name_b"), d.get("slug_a"), d.get("slug_b")):
                delta = d.get("delta")
                sign = f"+{delta} п.п." if isinstance(delta, (int, float)) and delta > 0 else f"{delta} п.п."
                rows.append({
                    "cat": "duo",
                    "title": f"{d['name_a']} + {d['name_b']}",
                    "meta": f"{sign} · {d.get('n', 0)} игр",
                    "desc": "Синергия пары по данным battlepass.ru на сложности «Шут».",
                })

    if category in ("all", "eldritch"):
        eld = data.get("eldritch") or {}
        for kind_key, label in (("augments", "Жуткая примочка"), ("souvenirs", "Жуткий сувенир")):
            for item in eld.get(kind_key) or ():
                if matches(item.get("name"), item.get("desc"), label):
                    rows.append({
                        "cat": "eldritch",
                        "title": f"{label}: {item['name']}",
                        "meta": item.get("desc", ""),
                        "desc": "Появляется начиная со сложности «Шут» (уровень 2+).",
                    })

    total = len(rows)
    return rows[:limit], total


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
