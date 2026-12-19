"""
price_engine.py
----------------
Given a Steam appid, fetch the current Steam store price and find the matching
game on Instant-Gaming, then compare them.

Pure standard library (no pip installs required).

Sources
  * Steam : the public store API
            - appdetails  -> name, type, current price (region = config.COUNTRY)
  * IG    : Instant-Gaming's own search page (we read the results JSON it
            embeds). We match the Steam game's exact name against it and
            only keep "Steam" key listings so the comparison is apples-to-apples.
"""

import json
import re
import time
import difflib
import urllib.parse
import urllib.request

import config
from applog import log

IG_CURRENCY = "EUR"      # IG's listing prices are in EUR (price_eur)

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


# --------------------------------------------------------------------------- #
#  small HTTP helper                                                          #
# --------------------------------------------------------------------------- #
def _get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": _UA,
                                               "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


# --------------------------------------------------------------------------- #
#  Steam                                                                      #
# --------------------------------------------------------------------------- #
def steam_appdetails(appid):
    """Return dict(name, type, is_free, price[final/initial/discount]) or None."""
    appid = int(appid)   # never interpolate anything but a plain integer
    url = ("https://store.steampowered.com/api/appdetails"
           f"?appids={appid}&cc={config.COUNTRY}&l=en"
           "&filters=price_overview,basic")
    try:
        j = _get_json(url)
    except Exception as e:
        log.warning("Steam appdetails failed for %s: %r", appid, e)
        return None
    node = j.get(str(appid)) or {}
    if not node.get("success"):
        return None
    d = node.get("data") or {}
    out = {
        "appid": int(appid),
        "name": d.get("name") or f"App {appid}",
        "type": d.get("type") or "game",       # game / dlc / demo / music ...
        "is_free": bool(d.get("is_free")),
        "price": None,
        "url": f"https://store.steampowered.com/app/{appid}/",
    }
    po = d.get("price_overview")
    if po:
        out["price"] = {
            "final": po["final"] / 100.0,
            "initial": po["initial"] / 100.0,
            "discount": po.get("discount_percent", 0),
            "currency": po.get("currency", config.CURRENCY),
        }
    return out


# --------------------------------------------------------------------------- #
#  Instant-Gaming  (Algolia)                                                  #
# --------------------------------------------------------------------------- #
_IG_RESULTS_MARK = "window.searchResults = "


def _search_term(name):
    """IG's search finds nothing for titles containing ™ / ® / © (and Steam
    uses them a lot: "DARK SOULS™ III"), so search with them removed."""
    return re.sub(r"\s+", " ", re.sub(r"[™®©]", " ", name or "")).strip()


def _ig_search_url(term):
    return config.IG_SEARCH_URL + "?query=" + urllib.parse.quote_plus(term)


def _ig_query(term, hits=30):
    """
    Search Instant-Gaming and return the raw product hits.

    IG's search page is server-rendered and embeds the results as JSON in
    `window.searchResults = {"hits": [...]}` (same fields the old public
    Algolia index returned). Raises on network or parse failure so callers can
    tell "IG unreachable" apart from "game not sold on IG".
    """
    req = urllib.request.Request(_ig_search_url(term), headers={
        "User-Agent": _UA,
        "Accept-Language": "en",
        "Accept": "text/html",
    })
    with urllib.request.urlopen(req, timeout=10) as r:
        html = r.read().decode("utf-8", "ignore")
    start = html.find(_IG_RESULTS_MARK)
    if start < 0:
        raise ValueError("Instant-Gaming search page has no embedded results")
    data, _end = json.JSONDecoder().raw_decode(html, start + len(_IG_RESULTS_MARK))
    found = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(found, list):
        raise ValueError("Instant-Gaming results have no 'hits' list")
    # Fail loudly if the fields we rely on disappear, instead of silently
    # reporting every game as "not on Instant-Gaming".
    for h in found[:5]:
        if not isinstance(h, dict) or not {"name", "type", "prod_id"} <= h.keys() \
                or not ({"country_whitelist", "country_blacklist"} & h.keys()):
            raise ValueError("Instant-Gaming result format changed")
    return found[:hits]


# Edition / packaging words. Only stripped when they END a title, so every
# edition of a game collapses to the same base name ("Cyberpunk 2077: Ultimate
# Edition" -> "cyberpunk 2077") while words that are part of a real title stay
# ("Persona 5 Royal", "PC Building Simulator", "Mega Man Legacy Collection").
# Bundles / collections / remasters are separate products, so they're not here.
_EDITION_WORDS = {
    "goty", "deluxe", "ultimate", "standard", "edition", "definitive",
    "complete", "gold", "premium", "anniversary", "legendary", "enhanced",
    "special", "digital", "collector", "collectors", "supporter", "version",
    "pc", "steam", "key", "cd",
}
# Roman numerals become digits, so Steam's "Dark Souls III" equals IG's
# "Dark Souls 3".  Single letters (I, V, X) are left alone: they're too often
# real letters ("Mega Man X" is not "Mega Man 10").
_ROMAN = {r: str(i) for i, r in enumerate(
    "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi".split(), 1)
    if len(r) > 1}


def _tokens(s):
    """Lower-case word tokens, punctuation and a leading 'The' removed."""
    s = (s or "").lower()
    s = re.sub(r"[™®©'’]", "", s)          # ™ ® © and apostrophes (Baldur's)
    s = s.replace("&", " and ")
    s = re.sub(r"\bgame of the year\b", " goty ", s)
    t = [_ROMAN.get(x, x) for x in re.sub(r"[^a-z0-9]+", " ", s).split()]
    if len(t) > 1 and t[0] == "the":
        t = t[1:]
    return t


def _base_tokens(s):
    """Tokens with trailing edition words removed (editions collapse here)."""
    t = _tokens(s)
    while len(t) > 1 and t[-1] in _EDITION_WORDS:
        t.pop()
    return t


# Words that don't make an edition different from the plain game.
_PLAIN_EDITION = {"standard", "edition", "version", "pc", "steam", "key", "cd"}


def _edition_part(s):
    """The edition words of a title: '' for the plain game, 'deluxe' etc."""
    t = _tokens(s)
    return " ".join(x for x in t[len(_base_tokens(s)):] if x not in _PLAIN_EDITION)


def _numerals(tokens):
    """The numbers / roman numerals in a title: sequels differ exactly here."""
    return sorted(x for x in tokens if x.isdigit())


def _ig_url(hit):
    return (f"https://www.instant-gaming.com/en/"
            f"{hit.get('prod_id')}-{hit.get('seo_name')}/")


def _region_ok(hit, country):
    """
    True if this Instant-Gaming key is valid in `country` -- the same rule IG's
    own site applies: whitelisted (or worldwide) and not blacklisted.
    """
    c = country.upper()
    wl = [str(x).upper() for x in (hit.get("country_whitelist") or [])]
    bl = [str(x).upper() for x in (hit.get("country_blacklist") or [])]
    if c in bl:
        return False
    return (c in wl) or ("WORLDWIDE" in wl) or ("WW" in wl)


def _hit_price(hit):
    try:
        return float(hit.get("price_eur") or hit.get("price") or 0) or None
    except (TypeError, ValueError):
        return None


def build_ig(hit):
    """Turn a raw IG hit into the dict the rest of the app consumes."""
    platform = hit.get("type") or "?"
    price = _hit_price(hit)
    in_stock = bool(hit.get("has_stock"))
    try:
        retail = float(hit.get("retail")) if hit.get("retail") else None
    except (TypeError, ValueError):
        retail = None
    return {
        "name": hit.get("name"),
        "platform": platform,                 # Steam / GOG.com / Epic ...
        "is_steam": platform == "Steam",
        "price": price,
        "list": retail,
        "discount": hit.get("discount") or 0,
        "available": in_stock and price is not None,
        "region": hit.get("region") or "Worldwide",
        "url": _ig_url(hit),
    }


def ig_lookup(steam_name, want_dlc):
    """
    Look the game up on Instant-Gaming.

    Returns (headline_hit, edition_hits):
      * headline_hit -- the best listing whose name is the same game, or None.
        Names must match exactly once normalised (symbols, case, edition words,
        a leading "The", roman numerals); there is no fuzzy matching, so a
        game IG doesn't list under that name is simply "not on Instant-Gaming".
      * edition_hits -- when the game has 2+ Steam-key, region-valid editions
        (Standard + Deluxe ...), all of them; otherwise [].
    Raises if Instant-Gaming can't be reached or its data format changed.
    """
    target = _base_tokens(steam_name)
    if not target:
        return None, []
    hits = _ig_query(_search_term(steam_name))

    exact = []
    for h in hits:
        # keep base-vs-DLC consistent so a DLC never matches the base game
        if bool(h.get("is_dlc")) != bool(want_dlc):
            continue
        # ignore console keys -- useless to someone buying on Steam (PC)
        if h.get("type") not in config.IG_PLATFORM_PREF:
            continue
        # ignore keys that aren't valid in our region
        if not _region_ok(h, config.IG_REGION_COUNTRY):
            continue
        cand = _base_tokens(h.get("name"))
        if cand == target:
            exact.append(h)

    want_ed = _edition_part(steam_name)

    def full_sim(h):
        """How closely this listing's edition matches the hovered one's."""
        return round(difflib.SequenceMatcher(
            None, want_ed, _edition_part(h.get("name"))).ratio(), 2)

    def pref(h):
        return config.IG_PLATFORM_PREF.get(h.get("type"), 0)

    if exact:
        editions, seen = [], set()
        for h in exact:
            if h.get("type") == "Steam" and h.get("prod_id") not in seen:
                seen.add(h.get("prod_id"))
                editions.append(h)
        if len(editions) >= 2:
            editions.sort(key=lambda h: _hit_price(h) or 1e9)   # cheapest first
            # headline = the edition closest to the hovered Steam edition's name
            headline = max(editions,
                           key=lambda h: (full_sim(h), bool(h.get("has_stock"))))
            return headline, editions
        # Among listings of THIS game: Steam first, then in stock, then the
        # closest edition name, then cheapest.
        best = max(exact, key=lambda h: (pref(h), bool(h.get("has_stock")),
                                         full_sim(h), -(_hit_price(h) or 1e9)))
        return best, []

    return None, []


# --------------------------------------------------------------------------- #
#  Comparison                                                                 #
# --------------------------------------------------------------------------- #
_cache = {}   # appid -> (timestamp, result)


def compare(appid, use_cache=True):
    """
    Compare Steam vs Instant-Gaming for a given Steam appid.
    Returns a result dict the UI can render (never raises).
    """
    appid = int(appid)
    if use_cache:
        hit = _cache.get(appid)
        if hit and (time.time() - hit[0] < config.CACHE_SECONDS):
            return hit[1]

    res = {
        "appid": appid,
        "name": None,
        "currency": config.CURRENCY,
        "steam": None,       # dict or None
        "ig": None,          # dict or None (the headline match)
        "editions": None,    # list of edition dicts when there are 2+, else None
        "verdict": None,     # human readable
        "cheaper": None,     # 'steam' | 'ig' | 'equal' | None
        "saving": None,      # float, positive number
        "saving_pct": None,
        "error": None,
    }

    sd = steam_appdetails(appid)
    if not sd:
        res["error"] = "Could not read this game from Steam."
        return res

    res["name"] = sd["name"]

    # ---- Steam side ----
    if sd["is_free"]:
        res["steam"] = {"free": True, "url": sd["url"]}
    elif sd["price"]:
        res["steam"] = {
            "price": sd["price"]["final"],
            "list": sd["price"]["initial"],
            "discount": sd["price"]["discount"],
            "url": sd["url"],
        }
        res["currency"] = sd["price"]["currency"]
    else:
        res["steam"] = {"unavailable": True, "url": sd["url"]}

    # ---- Instant-Gaming side ----
    want_dlc = (sd["type"] == "dlc")
    try:
        hit, edition_hits = ig_lookup(sd["name"], want_dlc)
        lookup_failed = False
    except Exception as e:
        log.warning("Instant-Gaming lookup failed for %s: %r", appid, e)
        hit, edition_hits = None, []
        lookup_failed = True
    # IG only gives real prices in EUR; never subtract EUR from another currency.
    same_currency = (res["currency"] == IG_CURRENCY)
    if hit:
        res["ig"] = build_ig(hit)
        res["ig"]["currency_mismatch"] = not same_currency
        # When the game has several Steam/region editions, expose them all so the
        # popup can show a price + comparison for each one.
        if edition_hits:
            steam_price = (res["steam"] or {}).get("price") if same_currency else None
            eds = []
            for h in edition_hits:
                d = build_ig(h)
                if steam_price is not None and d["price"] is not None:
                    d["vs_steam"] = round(steam_price - d["price"], 2)
                else:
                    d["vs_steam"] = None
                d["is_match"] = (d["url"] == res["ig"]["url"])
                eds.append(d)
            res["editions"] = eds
    else:
        res["ig"] = {
            "not_found": True,
            "lookup_failed": lookup_failed,
            "available": False,
            "search_url": _ig_search_url(_search_term(sd["name"])),
        }

    _verdict(res)
    if not lookup_failed:   # don't keep a network failure for CACHE_SECONDS
        if len(_cache) > 500:          # keep memory bounded on long sessions
            now = time.time()
            for k in [k for k, (t, _r) in _cache.items()
                      if now - t >= config.CACHE_SECONDS]:
                del _cache[k]
        _cache[appid] = (time.time(), res)
    return res


def _verdict(res):
    s = res.get("steam") or {}
    g = res.get("ig") or {}
    sp = s.get("price") if not s.get("free") and not s.get("unavailable") else None

    if s.get("free"):
        res["verdict"] = "Free on Steam"
        res["cheaper"] = "steam"
        return
    if not g.get("available"):
        # matched but out of stock / unpriced, or no valid listing for the region
        if g.get("lookup_failed"):
            res["verdict"] = "Couldn't reach Instant-Gaming (try again)"
        elif g.get("not_found"):
            res["verdict"] = "Not available on Instant-Gaming (your region)"
        else:
            res["verdict"] = "Unavailable on Instant-Gaming (out of stock)"
        res["cheaper"] = None
        return
    gp = g.get("price")
    if sp is None:
        res["verdict"] = "Not sold on Steam in your region"
        return
    if g.get("currency_mismatch"):
        res["verdict"] = (f"Can't compare: Steam shows {res.get('currency')}, "
                          f"Instant-Gaming {IG_CURRENCY}")
        return

    diff = round(sp - gp, 2)
    if abs(diff) < 0.01:
        res["cheaper"], res["verdict"] = "equal", "Same price on both"
        res["saving"] = 0.0
        res["saving_pct"] = 0
    elif diff > 0:
        res["cheaper"] = "ig"
        res["saving"] = diff
        res["saving_pct"] = int(round(diff / sp * 100))
        res["verdict"] = f"Instant-Gaming is cheaper by {diff:.2f}{currency_symbol(res.get('currency'))}"
    else:
        res["cheaper"] = "steam"
        res["saving"] = -diff
        res["saving_pct"] = int(round(-diff / gp * 100))
        res["verdict"] = f"Steam is cheaper by {-diff:.2f}{currency_symbol(res.get('currency'))}"


def currency_symbol(code):
    return {"EUR": "€", "USD": "$", "GBP": "£"}.get(code, "")


# --------------------------------------------------------------------------- #
#  CLI test:  python price_engine.py <appid>                                  #
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    import sys
    aid = sys.argv[1] if len(sys.argv) > 1 else "1245620"   # Elden Ring
    print(json.dumps(compare(aid, use_cache=False), ensure_ascii=False, indent=2))
