"""Daily updater for Dark Carnival («Балаган безумия») statistics from @KSGDOTA_bot.

Fetches the authenticated Telegram Mini App payloads (`GET /api/bootstrap` + `GET /api/event` at
https://62-83-121-66.sslip.io/) once per day, merges updated tier rankings, winrates, relics,
souvenirs, winner items, best partners, tips, and per-hero 6..80 upgrade trees with the official
Valve VPK upgrade descriptions in assets/dark_carnival.json, validates the format-4 catalog, and
writes it atomically for the shared feed (`build_feed.py` -> GitHub Pages + HTTPS backup mirror).

GitHub Actions setup:
    Store TG_API_ID, TG_API_HASH and a dedicated TG_SESSION as repository secrets.
    Only the refresh step uses them. Keep the PC task and server fetch timer disabled.
    The server mirrors the validated GitHub Pages catalog without Telegram access.

Manual / offline usage:
    python carnival_sync.py --to cache/dark_carnival.json --daily
    python carnival_sync.py --init-data "<tgWebAppData>" --to assets/dark_carnival.json
    python carnival_sync.py --bootstrap-json boot.json --event-json event.json --to out.json
"""
import argparse
import asyncio
import http.client
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import dark_carnival
import paths

API_BASE = "https://62-83-121-66.sslip.io"
BOT_USERNAME = "KSGDOTA_bot"
WEB_PROFILE_DIR = paths.CACHE / "tg_web_profile"
DAILY = 22 * 3600  # skip if target file is already fresh (< 22 hours old)
MIN_WIN_RATE_COVERAGE = 0.9  # Allow occasional gaps in the event stats.
BRANCH_IDS = ("power", "res", "atk", "spell", "surv", "shop", "disc", "luck")
DEFAULT_TIER_DESC = {
    "S": "Лучшие — чаще всех побеждают на всех сложностях",
    "A": "Сильные",
    "B": "Ситуативные",
    "C": "Слабее остальных",
    "N": "Новые — пока мало побед, чтобы дать тир",
}


class TelegramLoginRequired(RuntimeError):
    """The scheduled collector needs an authorized Telegram account."""


def _finite_num(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _int_id(val):
    if type(val) is int:
        return val
    if isinstance(val, str):
        text = val.strip()
        if text and text.isascii() and text.isdigit():
            return int(text)
    return None


def _fmt_int_spaced(val):
    num = _finite_num(val)
    if num is None:
        return None
    return f"{int(round(num)):,}".replace(",", " ")


def _fmt_pct(val):
    num = _finite_num(val)
    if num is None:
        return None
    if num == 0:
        num = 0.0
    return f"{num:.1f}%"


def _fmt_str_delta(val):
    num = _finite_num(val)
    if num is None:
        return None
    sign = "+" if num > 0 else ("−" if num < 0 else "")
    return f"{sign}{abs(num):.1f}"


def _clean_text(text):
    if not text:
        return ""
    s = re.sub(r"<[^>]+>", "", str(text))
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _nice_name(slug):
    return " ".join(w.capitalize() for w in str(slug or "").split("_") if w)


def _load_hero_manifest():
    manifest_path = paths.BUNDLED / "assets" / "heroes.json"
    if not manifest_path.is_file():
        return {}
    rows = json.loads(manifest_path.read_text(encoding="utf-8"))
    return {int(h["id"]): h for h in rows}


def _convert_hero_upgrades(upg_obj, previous=None):
    """Convert KSGDota {steps: [{pts, n}], order: [[row, col], ...]} into {budget_str: {branch_id: [1..8]}}."""
    out = dict(previous or {})
    if not isinstance(upg_obj, dict):
        return out
    steps = upg_obj.get("steps")
    steps = steps if isinstance(steps, (list, tuple)) else ()
    order = upg_obj.get("order")
    order = order if isinstance(order, (list, tuple)) else ()
    for st in steps:
        if not isinstance(st, dict):
            continue
        pts = _int_id(st.get("pts"))
        count_num = _finite_num(st.get("n"))
        count = max(0, int(count_num)) if count_num is not None else 0
        if pts is None:
            continue
        by_branch = {}
        for pair in order[:count]:
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                continue
            r_idx, n_idx = _int_id(pair[0]), _int_id(pair[1])
            if r_idx is not None and n_idx is not None and 0 <= r_idx < len(BRANCH_IDS) and 0 <= n_idx < 8:
                bid = BRANCH_IDS[r_idx]
                by_branch.setdefault(bid, set()).add(n_idx + 1)
        budget = str(pts)
        if by_branch or budget not in out:
            out[budget] = {bid: sorted(nodes) for bid, nodes in by_branch.items()}
    # Ensure budget "6" falls back to power 1..4 if empty while budget "12" starts with power 1..4
    if "6" in out and not out["6"]:
        b12 = out.get("12") or {}
        if all(x in (b12.get("power") or ()) for x in (1, 2, 3, 4)):
            out["6"] = {"power": [1, 2, 3, 4]}
    return out


def _convert_relics_catalog(ev_relics, existing_catalog):
    catalog = {k: dict(v) for k, v in (existing_catalog or {}).items()}
    rows = ev_relics.values() if isinstance(ev_relics, dict) else (ev_relics or ())
    for r in rows:
        if not isinstance(r, dict):
            continue
        key = r.get("key") or r.get("slug")
        if not key:
            continue
        prev = catalog.get(key) or {}
        parts = r.get("parts") or r.get("recipe_parts")
        if isinstance(parts, list) and parts:
            recipe = " + ".join(str(p.get("name", p) if isinstance(p, dict) else p) for p in parts)
        else:
            recipe = r.get("recipe") or prev.get("recipe") or ""
        cost_raw = r.get("cost")
        if type(cost_raw) in (int, float):
            cost_str = _fmt_int_spaced(cost_raw) or prev.get("cost") or ""
        else:
            cost_str = cost_raw if isinstance(cost_raw, str) and cost_raw else (prev.get("cost") or "")
        catalog[key] = {
            "name": r.get("name") or prev.get("name") or _nice_name(key),
            "cost": cost_str,
            "recipe": recipe,
            "role": r.get("cat") or r.get("role") or prev.get("role") or "",
            "icon": f"ksg_relics/{key}.png",
        }
    return catalog


def convert_ksg_payload(boot, ev, base_catalog=None, now=None):
    """Transform raw /api/bootstrap + /api/event JSON into Draft Helper's validated format-4 catalog."""
    now = int(time.time() if now is None else now)
    base = base_catalog or dark_carnival.load() or {}
    manifest = _load_hero_manifest()

    boot_by_id = {}
    for h in (boot or {}).get("heroes") or ():
        if isinstance(h, dict):
            hid = _int_id(h.get("id"))
            if hid is not None:
                boot_by_id[hid] = h
    if not boot_by_id:
        raise ValueError("Empty bootstrap hero list")

    hg_heroes = ((ev or {}).get("hg") or {}).get("heroes") or {}
    if isinstance(hg_heroes, list):
        hg_heroes = {str(hid): h for h in hg_heroes
                     if isinstance(h, dict) and (hid := _int_id(h.get("id"))) is not None}

    old_heroes_by_id = {hid: h for h in base.get("heroes") or ()
                        if isinstance(h, dict) and (hid := _int_id(h.get("id"))) is not None}
    souv_catalog = {k: dict(v) for k, v in (base.get("souvenirs_catalog") or {}).items()}
    relics_catalog = _convert_relics_catalog((ev or {}).get("relics"), base.get("relics_catalog"))

    tiers_out = []
    heroes_out = []
    seen_ids = set()
    fresh_win_rates = 0

    for tblock in (ev or {}).get("tiers") or ():
        if not isinstance(tblock, dict):
            continue
        tkey = str(tblock.get("tier") or "N")
        tdesc = tblock.get("title") or tblock.get("desc") or tblock.get("sub") or DEFAULT_TIER_DESC.get(tkey, "")
        tiers_out.append({"key": tkey, "desc": tdesc})
        for row in tblock.get("heroes") or ():
            if not isinstance(row, dict):
                continue
            hid = _int_id(row.get("id"))
            if hid is None or hid in seen_ids:
                continue
            seen_ids.add(hid)
            bh = boot_by_id.get(hid) or {}
            mh = manifest.get(hid) or {}
            old_h = old_heroes_by_id.get(hid) or {}
            g = hg_heroes.get(str(hid)) or hg_heroes.get(hid) or {}

            name = mh.get("name") or bh.get("en") or bh.get("ru") or old_h.get("name") or f"Hero #{hid}"
            slug = mh.get("short") or bh.get("key") or old_h.get("slug") or name.lower().replace(" ", "_")
            is_free = bool(row.get("free")) if "free" in row else bool(old_h.get("free"))
            cost = 0 if is_free else 100
            is_new = bool(row.get("new", old_h.get("is_new")))
            role = row.get("note") or old_h.get("role") or ""

            wr_raw = g.get("wr")
            if type(wr_raw) in (int, float) and math.isfinite(wr_raw) and 0 <= wr_raw <= 100:
                fresh_win_rates += 1
                wr_num = round(float(wr_raw), 1)
                wr_str = _fmt_pct(wr_num)
            else:
                wr_num = old_h.get("wr_num")
                wr_str = old_h.get("wr")
            str_str = _fmt_str_delta(g.get("str")) or old_h.get("str")
            rank_v, of_v = _int_id(g.get("rank")), _int_id(g.get("of"))
            rank_str = f"#{rank_v}/{of_v}" if rank_v and of_v and rank_v > 0 and of_v > 0 else old_h.get("rank")
            pick_str = _fmt_pct(g.get("pick")) or old_h.get("pick")
            runs_str = _fmt_int_spaced(g.get("runs")) or old_h.get("runs")

            relics = []
            for r in (g.get("relics") or ())[:6]:
                rkey = r.get("key") if isinstance(r, dict) else str(r)
                if rkey:
                    relics.append(rkey)
                    if rkey not in relics_catalog:
                        relics_catalog[rkey] = {
                            "name": (r.get("name") if isinstance(r, dict) else "") or _nice_name(rkey),
                            "cost": "",
                            "recipe": "",
                            "role": "",
                            "icon": f"ksg_relics/{rkey}.png",
                        }

            souv_map = {}
            stiers = g.get("stiers") if isinstance(g.get("stiers"), dict) else {}
            for stl in ("S", "A", "B", "C"):
                slugs = []
                tier_items = stiers.get(stl)
                for s in (tier_items if isinstance(tier_items, (list, tuple)) else ()):
                    skey = s.get("key") if isinstance(s, dict) else str(s)
                    if skey:
                        slugs.append(skey)
                        if skey not in souv_catalog:
                            sname = (s.get("en") or s.get("name") or "") if isinstance(s, dict) else ""
                            souv_catalog[skey] = {
                                "name": sname or _nice_name(skey),
                                "icon": f"ksg_souv/{skey}.png",
                            }
                if slugs:
                    souv_map[stl] = slugs

            items_clean = []
            build_title = ""
            for it in (g.get("items") or ())[:8]:
                if not isinstance(it, dict) or not it.get("key"):
                    continue
                ikey = str(it["key"])
                share_num = _finite_num(it.get("share"))
                items_clean.append({
                    "name": it.get("name") or _nice_name(ikey),
                    "id": f"item_{ikey}",
                    "slug": ikey,
                    "icon": f"ksg_items/{ikey}.png",
                    "pick": round(share_num) if share_num is not None else 0,
                    "wr": _fmt_pct(it.get("wr")) or "",
                })
            if not items_clean:
                bld = g.get("bld") if isinstance(g.get("bld"), dict) else {}
                norm = bld.get("normal") if isinstance(bld.get("normal"), dict) else {}
                imba = bld.get("imba") if isinstance(bld.get("imba"), dict) else {}
                build_title = str(norm.get("title") or imba.get("title") or "").strip()
                seen_keys = set()
                for src_bld in (norm, imba):
                    for it in (src_bld.get("items") or ()):
                        if not isinstance(it, dict) or not it.get("key") or it.get("relic"):
                            continue
                        ikey = str(it["key"])
                        if ikey in seen_keys:
                            continue
                        seen_keys.add(ikey)
                        cost_num = _finite_num(it.get("cost"))
                        items_clean.append({
                            "name": it.get("name") or _nice_name(ikey),
                            "id": f"item_{ikey}",
                            "slug": ikey,
                            "icon": f"ksg_items/{ikey}.png",
                            "pick": 0,
                            "wr": "",
                            "cost": _fmt_int_spaced(cost_num) if cost_num is not None and cost_num > 0 else "",
                            "from_build": True,
                        })
                        if len(items_clean) >= 8:
                            break
                    if len(items_clean) >= 8:
                        break

            partners_clean = []
            for pt in (g.get("partners") or ())[:3]:
                if not isinstance(pt, dict):
                    continue
                pid = _int_id(pt.get("id"))
                if pid is None:
                    continue
                pm = manifest.get(pid) or boot_by_id.get(pid) or {}
                pslug = pm.get("short") or pm.get("key") or ""
                pname = pm.get("name") or pm.get("en") or pm.get("ru") or f"#{pid}"
                partners_clean.append({
                    "id": pid,
                    "name": pname,
                    "slug": pslug,
                    "icon": f"ksg_heroes_sm/{pslug}.png" if pslug else "",
                    "wr": _fmt_pct(pt.get("wr")) or "",
                    "runs": _fmt_int_spaced(pt.get("runs")) or "",
                })

            tips = [t for t in (_clean_text(g.get("play")), _clean_text(g.get("pos"))) if t]
            if not tips:
                tips = list(old_h.get("tips") or ())

            up_plans = _convert_hero_upgrades(g.get("upg"), old_h.get("upgrades"))

            heroes_out.append({
                "id": hid,
                "name": name,
                "slug": slug,
                "tier": tkey,
                "cost": cost,
                "free": is_free,
                "is_new": is_new,
                "role": role,
                "icon": f"ksg_heroes/{slug}.png",
                "icon_sm": f"ksg_heroes_sm/{slug}.png",
                "wr": wr_str,
                "wr_num": wr_num,
                "str": str_str,
                "rank": rank_str,
                "pick": pick_str,
                "runs": runs_str,
                "relics": relics or list(old_h.get("relics") or ()),
                "souv": souv_map or dict(old_h.get("souv") or {}),
                "items": items_clean or list(old_h.get("items") or ()),
                "build_title": build_title or old_h.get("build_title") or "",
                "partners": partners_clean or list(old_h.get("partners") or ()),
                "tips": tips,
                "upgrades": up_plans,
            })

    upgrades_block = dict(base.get("upgrades") or {})
    upgrades_block.setdefault("budgets", [6, 12, 18, 24, 30, 80])
    upgrades_block.setdefault("default_budget", 18)

    result = {
        "format": dark_carnival.FORMAT,
        "fetched_at": now,
        "source": "@KSGDOTA_bot",
        "tiers": tiers_out or list(base.get("tiers") or ()),
        "heroes": heroes_out,
        "relics_catalog": relics_catalog,
        "souvenirs_catalog": souv_catalog,
        "upgrades": upgrades_block,
    }
    expected = max(len(heroes_out), len(old_heroes_by_id))
    if fresh_win_rates < expected * MIN_WIN_RATE_COVERAGE:
        raise ValueError(f"Incomplete event win rates: {fresh_win_rates}/{expected}")
    if not dark_carnival.valid_catalog(result, now):
        raise ValueError("Converted @KSGDOTA_bot payload failed format-4 catalog validation")
    return result


def _api_get(endpoint, init_data, base_url=API_BASE):
    url = base_url.rstrip("/") + "/api/" + endpoint.lstrip("/")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/126.0 Mobile Safari/537.36",
            "Accept": "application/json",
        },
    )
    req.add_unredirected_header("X-Init-Data", init_data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


async def _request_init_data_telethon(api_id, api_hash, session_str, bot_username=BOT_USERNAME, app_url=API_BASE + "/"):
    """Use official Telegram MTProto RequestWebViewRequest to get a fresh signed tgWebAppData."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.functions.messages import RequestWebViewRequest

    # The context manager can start interactive login, which a timer cannot complete.
    client = TelegramClient(StringSession(session_str), int(api_id), str(api_hash))
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise TelegramLoginRequired
        peer = await client.get_input_entity(bot_username)
        res = await client(RequestWebViewRequest(
            peer=peer,
            bot=peer,
            platform="android",
            url=app_url,
        ))
        parsed = urllib.parse.urlparse(res.url)
        frag = urllib.parse.parse_qs(parsed.fragment)
        init_list = frag.get("tgWebAppData")
        if not init_list:
            raise RuntimeError("Telegram RequestWebView returned URL without tgWebAppData fragment")
        return init_list[0]
    finally:
        await client.disconnect()


def fetch_init_data_from_env():
    direct = (os.environ.get("KSG_INIT_DATA") or "").strip()
    if direct:
        return direct
    api_id = (os.environ.get("TG_API_ID") or "").strip()
    api_hash = (os.environ.get("TG_API_HASH") or "").strip()
    session_str = (os.environ.get("TG_SESSION") or "").strip()
    if not (api_id and api_hash and session_str):
        raise TelegramLoginRequired(
            "Telegram credentials missing: set TG_API_ID, TG_API_HASH, and TG_SESSION "
            "(run `python carnival_sync.py --login` once) or pass --init-data / KSG_INIT_DATA."
        )
    return asyncio.run(_request_init_data_telethon(api_id, api_hash, session_str))


def save_catalog(catalog, target, now=None):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        tmp.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if dark_carnival.load(tmp, now) is None:
            raise ValueError(f"Refusing to write invalid dark_carnival catalog to {target}")
        tmp.chmod(0o644)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def due(path, now=None):
    now = time.time() if now is None else now
    existing = dark_carnival.load_published(path, now) if Path(path).is_file() else None
    if not existing:
        return True
    return not 0 <= now - existing["fetched_at"] < DAILY


def _detect_browser_channel():
    for channel, exe in (
        ("chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ("msedge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("msedge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ):
        if Path(exe).is_file():
            return channel
    return None


def fetch_via_telegram_web(*, profile_dir=WEB_PROFILE_DIR, headless=True, timeout_sec=90):
    """Fetch /api/bootstrap + /api/event via the user's saved Telegram Web profile (no my.telegram.org needed)."""
    from playwright.sync_api import sync_playwright

    profile_dir = Path(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    captured = {"boot": None, "ev": None}

    def _on_response(resp):
        url = resp.url
        if not url.startswith(API_BASE + "/api/"):
            return
        if resp.status != 200:
            return
        try:
            if "/api/bootstrap" in url and captured["boot"] is None:
                captured["boot"] = resp.json()
            elif "/api/event" in url and captured["ev"] is None:
                captured["ev"] = resp.json()
        except Exception:
            pass

    channel = _detect_browser_channel()
    launch_kwargs = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "viewport": {"width": 1200, "height": 820},
    }
    if channel:
        launch_kwargs["channel"] = channel

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(**launch_kwargs)
        ctx.on("response", _on_response)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.on("response", _on_response)
        page.goto(f"https://web.telegram.org/k/#@{BOT_USERNAME}", wait_until="domcontentloaded", timeout=45000)

        deadline = time.time() + timeout_sec
        clicked_launch = False
        clicked_event = False
        while time.time() < deadline:
            if captured["boot"] and captured["ev"]:
                break
            if not clicked_launch and captured["boot"] is None:
                for sel in (
                    "button.new-message-bot-commands",
                    "button:has-text('Открыть')",
                    "button:has-text('Open')",
                    "button:has-text('Запустить')",
                    "button:has-text('Start')",
                    ".reply-markup-button",
                ):
                    try:
                        loc = page.locator(sel).first
                        if loc.is_visible(timeout=200):
                            loc.click(timeout=1500)
                            clicked_launch = True
                            break
                    except Exception:
                        pass
                try:
                    confirm = page.locator(".popup-button:has-text('Launch'), .popup-button:has-text('Запустить'), .popup-button:has-text('OK')").first
                    if confirm.is_visible(timeout=200):
                        confirm.click(timeout=1500)
                except Exception:
                    pass
            if captured["boot"] and not captured["ev"] and not clicked_event:
                for frame in page.frames:
                    if API_BASE in (frame.url or ""):
                        for sel in ("button:has-text('Балаган')", "[data-tab='event']", "button:has-text('Ивент')"):
                            try:
                                btn = frame.locator(sel).first
                                if btn.is_visible(timeout=250):
                                    btn.click(timeout=1500)
                                    clicked_event = True
                                    break
                            except Exception:
                                pass
            page.wait_for_timeout(500)
        ctx.close()

    if not (captured["boot"] and captured["ev"]):
        raise RuntimeError(
            "Не удалось получить данные из @KSGDOTA_bot через Telegram Web. "
            "Проверь вход в профиле Telegram Web или используй обновление через GitHub Actions."
        )
    return captured["boot"], captured["ev"]


def publish_to_feed_repo(catalog_path):
    """Build one catalog-only commit on the remote tip, independent of the working index."""
    project = Path(__file__).parent
    repo = project / "feed-repo"
    asset = "assets/dark_carnival.json"
    catalog = dark_carnival.load(catalog_path)
    fields = {"format", "fetched_at", "source", "tiers", "heroes", "relics_catalog", "souvenirs_catalog", "upgrades"}
    if (not catalog or set(catalog) != fields or catalog["source"] != "@KSGDOTA_bot"
            or not 0 < catalog["fetched_at"] <= time.time()):
        raise ValueError("Invalid public Dark Carnival catalog")
    if not (repo / ".git").exists():
        raise RuntimeError("Missing feed checkout")

    def git(*args, payload=None, index=None):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        return subprocess.run(["git", "-C", str(repo), *args], input=payload, capture_output=True,
                              check=True, timeout=90, env=env).stdout.strip().decode("utf-8")

    git("fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    tip = git("rev-parse", "refs/remotes/origin/main")
    remote = json.loads(git("show", f"{tip}:{asset}"))
    if not dark_carnival.valid_catalog(remote):
        raise ValueError("Invalid published catalog")
    newer = catalog["fetched_at"] > (remote.get("fetched_at") or 0)
    if newer:
        payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode()
        with tempfile.TemporaryDirectory() as folder:
            index = Path(folder) / "index"
            git("read-tree", tip, index=index)
            blob = git("hash-object", "-w", "--stdin", payload=payload)
            git("update-index", "--cacheinfo", f"100644,{blob},{asset}", index=index)
            tree = git("write-tree", index=index)
        tip = git("commit-tree", tree, "-p", tip, "-m", "Daily @KSGDOTA_bot dark_carnival.json update")
        # An intervening update rejects the push. The next run checks the remote date again.
        git("push", "--no-follow-tags", "origin", f"{tip}:refs/heads/main")
    if (git("branch", "--show-current") == "main" and not git("status", "--porcelain")
            and not git("rev-list", "-1", f"{tip}..HEAD")):
        git("merge", "--ff-only", tip)
    bundled = project / asset
    best = catalog if newer else remote
    if (dark_carnival.load(bundled) or {}).get("fetched_at", 0) < best["fetched_at"]:
        save_catalog(best, bundled)
    print("Published Dark Carnival." if newer else "Dark Carnival is already published.", file=sys.stderr)
    return newer


def server_fallback(target):
    """Use a verified PC publication during a Telegram outage, retaining the real timestamp."""
    import data

    stamp = (dark_carnival.load_published(target) or {}).get("fetched_at", 0)
    try:
        url = data.FEED_URL.rsplit("/", 1)[0] + "/dark_carnival.json"
        data.download_newer(url, target, dark_carnival.FORMAT, stamp, dark_carnival.load_published,
                            strict=True, https_only=True, public=True)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"Catalog mirror unavailable ({type(exc).__name__})", file=sys.stderr)
    saved = dark_carnival.load(target)
    if not saved or not 0 <= time.time() - saved["fetched_at"] <= data.DAILY_MAX_AGE:
        raise RuntimeError("No recent fallback catalog")
    print(f"Telegram unavailable, using fallback catalog from {saved['fetched_at']}", file=sys.stderr)
    return False


def sync(target, *, init_data=None, daily=False, force=False, boot_json=None, event_json=None,
         use_web=False, headless=True, web_timeout=90, publish_feed=False, fallback_feed=False, now=None):
    target = Path(target)
    if daily and not force and not due(target, now=now):
        if publish_feed:
            return publish_to_feed_repo(target)
        print(f"{target}: already fresh (<22h old), skipping", file=sys.stderr)
        return False
    if boot_json and event_json:
        boot = json.loads(Path(boot_json).read_text(encoding="utf-8"))
        ev = json.loads(Path(event_json).read_text(encoding="utf-8"))
    elif use_web:
        boot, ev = fetch_via_telegram_web(headless=headless, timeout_sec=web_timeout)
    else:
        try:
            token = init_data or fetch_init_data_from_env()
            boot = _api_get("bootstrap", token)
            ev = _api_get("event", token)
        except (OSError, http.client.HTTPException) as exc:
            if not fallback_feed or (isinstance(exc, urllib.error.HTTPError) and exc.code < 500):
                raise
            return server_fallback(target)
    base = dark_carnival.load(target, now) or dark_carnival.load()
    catalog = convert_ksg_payload(boot, ev, base_catalog=base, now=now)
    save_catalog(catalog, target, now=now)
    print(f"wrote {target} ({target.stat().st_size // 1024} KB, {len(catalog['heroes'])} heroes)", file=sys.stderr)
    if publish_feed:
        publish_to_feed_repo(target)
    return True


def interactive_login():
    """One-time interactive Telegram login to generate a dedicated TG_SESSION for GitHub Actions."""
    try:
        from telethon.sync import TelegramClient
        from telethon.sessions import StringSession
    except ImportError:
        sys.exit("Install telethon first: pip install telethon")
    api_id = int(input("Telegram API ID (from https://my.telegram.org): ").strip())
    api_hash = input("Telegram API Hash: ").strip()
    with TelegramClient(StringSession(), api_id, api_hash) as client:
        session_str = client.session.save()
    print("\nSave these values separately as GitHub Actions secrets. Never share them or commit them.\n")
    print(f"TG_API_ID={api_id}")
    print(f"TG_API_HASH={api_hash}")
    print(f"TG_SESSION={session_str}\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Daily @KSGDOTA_bot Dark Carnival statistics updater")
    parser.add_argument("--to", type=Path, default=dark_carnival.CACHE_FILE, help="Output dark_carnival.json path")
    parser.add_argument("--daily", action="store_true", help="Only fetch when target is missing or >= 22h old")
    parser.add_argument("--force", action="store_true", help="Ignore --daily freshness check")
    parser.add_argument("--web", action="store_true", help="Use saved Telegram Web browser profile (no my.telegram.org)")
    parser.add_argument("--visible", action="store_true", help="Show browser window in --web mode (for QR login)")
    parser.add_argument("--publish-feed", action="store_true", help="Push updated dark_carnival.json to feed-repo")
    parser.add_argument("--fallback-feed", action="store_true", help="Use recent Pages or cached data on network errors")
    parser.add_argument("--init-data", help="Explicit Telegram WebApp initData string (or KSG_INIT_DATA env)")
    parser.add_argument("--bootstrap-json", type=Path, help="Offline /api/bootstrap JSON file")
    parser.add_argument("--event-json", type=Path, help="Offline /api/event JSON file")
    parser.add_argument("--login", action="store_true", help="Interactive 1-time Telegram login to print TG_SESSION")
    args = parser.parse_args(argv)
    if args.login:
        interactive_login()
        return 0
    try:
        sync(
            args.to,
            init_data=args.init_data,
            daily=args.daily,
            force=args.force,
            boot_json=args.bootstrap_json,
            event_json=args.event_json,
            use_web=args.web,
            headless=not args.visible,
            web_timeout=240 if args.visible else 90,
            publish_feed=args.publish_feed,
            fallback_feed=args.fallback_feed,
        )
    except TelegramLoginRequired:
        print("Telegram authorization missing or expired. Check credentials and run --login manually.", file=sys.stderr)
        return 1
    except urllib.error.HTTPError as exc:
        print(f"Carnival update failed (HTTP {exc.code})", file=sys.stderr)
        return 1
    except Exception as exc:
        # Upstream errors may include private request headers or session data.
        print(f"Carnival update failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
