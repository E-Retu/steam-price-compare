"""
wishlist.py  -  the user's Steam wishlist, in Steam's own sort orders, with
Instant-Gaming prices.

Where the data comes from
  * Wishlist + sort orders: read through the hover hook from a Steam store page
    the user already has open.  The page fetches its own (private) wishlist page
    once per sort order -- Steam renders the list already sorted -- and hands us
    back ONLY app ids, dates added and the order of each sort.  Cookies and
    tokens never leave the page.
  * Game details (name, price, discount, release date, reviews): Steam's public
    store API, 100 games per request.
  * Instant-Gaming prices: price_engine's lookup, one game at a time, slowly,
    only when the user asks, cached on disk so reopening is instant.
"""

import os
import json
import time
import random
import threading
import urllib.error
import urllib.parse
import urllib.request

import config
import steam_cdp
import price_engine
from applog import log, LOG_DIR

# Steam's wishlist sort orders: (URL value, label).  Same order as Steam's menu.
SORTS = [
    ("name", "Name"),
    ("price", "Price"),
    ("discount", "% Discount"),
    ("dateadded", "Date added"),
    ("topsellers", "Top selling"),
    ("releasedate", "Release date"),
    ("reviews", "Review score"),
]
SORT_KEYS = [k for k, _ in SORTS]

STORE_APP_TYPE_DLC = 4        # EStoreAppType: 0 game, 4 DLC, 6 software ...
CAPSULE_BASE = "https://shared.akamai.steamstatic.com/store_item_assets/"


class WishlistError(Exception):
    """A problem the user can fix; the message is shown as-is."""


# --------------------------------------------------------------------------- #
#  1. Wishlist + Steam's sort orders (in-page, through the hook)              #
# --------------------------------------------------------------------------- #
# Runs inside the logged-in Steam store page.  Returns only:
#   {country, orders: {sort: [[appid, date_added], ...]}, failed: [sort, ...]}
_FETCH_JS = r"""
(async function (SORTS) {
  if (location.origin !== "https://store.steampowered.com") return {error: "not_store"};
  var ac = document.querySelector("#application_config");
  if (!ac) return {error: "no_config"};
  var ui = {};
  try { ui = JSON.parse(ac.dataset.userinfo || "{}"); } catch (e) {}
  if (!ui.logged_in || !/^\d{17}$/.test(ui.steamid || "")) return {error: "not_logged_in"};
  async function one(sort) {
    var r = await fetch("/wishlist/profiles/" + ui.steamid + "/?sort=" + sort,
                        {credentials: "include"});
    if (!r.ok) throw new Error("HTTP " + r.status);
    var doc = new DOMParser().parseFromString(await r.text(), "text/html");
    var el = doc.getElementById("valve-ssr-data");
    if (!el) throw new Error("no data");
    var d = JSON.parse(el.textContent);
    var q = JSON.parse(d.renderContext.queryData).queries.find(function (x) {
      return x.queryKey && x.queryKey[0] === "WishlistSortedFiltered"; });
    if (!q || !q.state || !q.state.data || !Array.isArray(q.state.data.items))
      throw new Error("no wishlist");
    return q.state.data.items.map(function (i) { return [i.appid | 0, i.date_added | 0]; });
  }
  var res = await Promise.allSettled(SORTS.map(one));
  var out = {country: String(ui.country_code || ""), orders: {}, failed: []};
  res.forEach(function (r, i) {
    if (r.status === "fulfilled") out.orders[SORTS[i]] = r.value;
    else out.failed.push(SORTS[i]);
  });
  return out;
})(%s)
"""


def fetch_wishlist():
    """
    Returns dict:
      items   -- {appid: date_added}  (membership from the 'Date added' order)
      ranks   -- {sort: {appid: position}} for every sort that loaded
      failed  -- sorts Steam didn't return (shown as unavailable)
      country -- the store session's country code ("ES")
      changed -- True if the wishlist changed while the orders were loading
    Raises WishlistError with a user-facing message.
    """
    try:
        targets = steam_cdp.store_targets()
    except Exception:
        raise WishlistError("Can't reach Steam. Turn the hook ON first.")
    if not targets:
        raise WishlistError("Open any page of the Steam store inside Steam "
                            "(the Store tab), then press Refresh.")
    js = _FETCH_JS % json.dumps(SORT_KEYS)
    sess = steam_cdp.CdpSession(targets[0]["webSocketDebuggerUrl"], timeout=60)
    try:
        val = sess.eval_value(js, await_promise=True)
    except Exception as e:
        log.warning("wishlist fetch failed: %r", e)
        raise WishlistError("Steam didn't answer in time. Try Refresh.")
    finally:
        sess.close()

    if not isinstance(val, dict):
        raise WishlistError("Steam returned no wishlist. Try Refresh.")
    if val.get("error") == "not_logged_in":
        raise WishlistError("The Steam store page isn't signed in. Sign in to "
                            "Steam, then press Refresh.")
    if val.get("error"):
        raise WishlistError("Couldn't read the wishlist from that Steam page. "
                            "Open the Steam store, then press Refresh.")
    orders = {k: v for k, v in (val.get("orders") or {}).items()
              if k in SORT_KEYS and isinstance(v, list)}
    if not orders:
        raise WishlistError("Steam returned no wishlist. Try Refresh.")

    base = orders.get("dateadded") or next(iter(orders.values()))
    items = {}
    for pair in base:
        try:
            items[int(pair[0])] = int(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
    ranks, changed = {}, False
    for k, lst in orders.items():
        ids = [int(p[0]) for p in lst if isinstance(p, list) and p]
        if set(ids) != set(items):
            changed = True
        ranks[k] = {a: i for i, a in enumerate(ids)}
    failed = [k for k in SORT_KEYS if k not in orders]
    log.info("wishlist loaded: %d items, %d sorts, failed=%s, changed=%s",
             len(items), len(ranks), failed, changed)
    return {"items": items, "ranks": ranks, "failed": failed,
            "country": (val.get("country") or config.COUNTRY).upper(),
            "changed": changed}


# --------------------------------------------------------------------------- #
#  2. Game details (public store API, batched)                                #
# --------------------------------------------------------------------------- #
def _currency_from_formatted(s):
    s = s or ""
    for sym, code in (("€", "EUR"), ("£", "GBP"), ("$", "USD")):
        if sym in s:
            return code
    return None


def fetch_details(appids, country):
    """{appid: details} for the given apps, 100 per request."""
    out = {}
    appids = list(appids)
    for i in range(0, len(appids), 100):
        inp = {"ids": [{"appid": a} for a in appids[i:i + 100]],
               "context": {"language": "english", "country_code": country},
               "data_request": {"include_basic_info": True,
                                "include_release": True,
                                "include_reviews": True,
                                "include_assets": True}}
        url = ("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
               "?input_json=" + urllib.parse.quote(json.dumps(inp)))
        req = urllib.request.Request(url, headers={"User-Agent": price_engine._UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        for it in (data.get("response") or {}).get("store_items") or []:
            out[it.get("appid")] = _parse_item(it)
    return out


def _parse_item(it):
    bpo = it.get("best_purchase_option") or {}
    price = lst = None
    if bpo.get("final_price_in_cents") is not None:
        price = int(bpo["final_price_in_cents"]) / 100.0
        lst = int(bpo.get("original_price_in_cents") or bpo["final_price_in_cents"]) / 100.0
    rev = (it.get("reviews") or {}).get("summary_filtered") or {}
    rel = it.get("release") or {}
    assets = it.get("assets") or {}
    thumb = None
    if assets.get("asset_url_format") and assets.get("small_capsule"):
        thumb = (CAPSULE_BASE + assets["asset_url_format"]
                 .replace("${FILENAME}", assets["small_capsule"]))
    return {
        "name": it.get("name") or f"App {it.get('appid')}",
        "is_dlc": it.get("type") == STORE_APP_TYPE_DLC,
        "free": bool(it.get("is_free")),
        "price": price,                               # None: not purchasable now
        "list": lst,
        "discount": int(bpo.get("discount_pct") or 0),
        "currency": _currency_from_formatted(bpo.get("formatted_final_price")),
        "release": rel.get("steam_release_date") or None,
        "unreleased": bool(rel.get("is_coming_soon")) or (
            price is None and not it.get("is_free")),
        "review_pct": rev.get("percent_positive") if rev.get("review_count") else None,
        "review_label": rev.get("review_score_label") or "",
        "review_score": rev.get("review_score") if rev.get("review_count") else None,
        "thumb": thumb,                               # 231x87 capsule image URL
        "review_count": rev.get("review_count") or 0,
    }


# --------------------------------------------------------------------------- #
#  3. Instant-Gaming prices: slow, polite, cached                             #
# --------------------------------------------------------------------------- #
CACHE_FILE = os.path.join(LOG_DIR, "ig_cache.json")
_MATCHER_VERSION = "m3"      # bump when price_engine's matching changes


class IgCache:
    """appid -> IG result on disk. Found prices last IG_CACHE_HOURS, 'not on
    IG' half that. Lookup failures are never stored."""

    def __init__(self, path=CACHE_FILE):
        self.path = path
        self._lock = threading.Lock()
        self._data = {}
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                self._data = d
        except (OSError, ValueError):
            self._data = {}

    @staticmethod
    def _key(appid):
        return f"{_MATCHER_VERSION}|{appid}|{config.IG_REGION_COUNTRY}"

    def get(self, appid):
        """(True, ig_dict_or_None) if fresh, else (False, None)."""
        e = self._data.get(self._key(appid))
        if not isinstance(e, dict):
            return False, None
        ttl = config.IG_CACHE_HOURS * 3600 * (1 if e.get("ig") else 0.5)
        if time.time() - e.get("t", 0) > ttl:
            return False, None
        return True, e.get("ig")

    def put(self, appid, ig):
        with self._lock:
            self._data[self._key(appid)] = {"t": time.time(), "ig": ig}
            self._prune()
            tmp = self.path + ".tmp"
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._data, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            except OSError as e:
                log.warning("IG cache write failed: %r", e)

    def _prune(self):
        now = time.time()
        limit = config.IG_CACHE_HOURS * 3600
        for k in [k for k, e in self._data.items()
                  if not isinstance(e, dict) or now - e.get("t", 0) > limit
                  or not k.startswith(_MATCHER_VERSION + "|")]:
            del self._data[k]


class IgBlocked(Exception):
    """Instant-Gaming keeps refusing requests; stop for now."""


def fetch_image(url):
    """Raw bytes of a small Steam capsule image (only Steam's own CDN)."""
    if not url.startswith(CAPSULE_BASE):
        raise ValueError("unexpected image host")
    req = urllib.request.Request(url, headers={"User-Agent": price_engine._UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(200_000)


def ig_lookup(name, is_dlc):
    """One IG lookup -> ig dict (as build_ig) or None if not sold there.
    Raises on network/format problems (never cached)."""
    hit, _editions = price_engine.ig_lookup(name, is_dlc)
    return price_engine.build_ig(hit) if hit else None


class IgFiller(threading.Thread):
    """
    Looks up IG prices for `jobs` [(appid, name, is_dlc), ...] one at a time,
    IG_BATCH_SPACING_S apart (+ jitter), backing off when IG throttles and
    giving up after 3 failures in a row.  Results go to `out_q` as
    ("ig", appid, ig_or_None) / ("ig_failed", appid) / ("ig_done", n, blocked).
    """

    def __init__(self, jobs, cache, out_q, stop_evt):
        super().__init__(daemon=True)
        self.jobs, self.cache, self.out_q, self.stop_evt = jobs, cache, out_q, stop_evt

    def run(self):
        fails, done, blocked = 0, 0, False
        for appid, name, is_dlc in self.jobs:
            if self.stop_evt.is_set():
                break
            fresh, ig = self.cache.get(appid)
            if fresh:
                self.out_q.put(("ig", appid, ig))
                done += 1
                continue
            try:
                ig = ig_lookup(name, is_dlc)
            except Exception as e:
                fails += 1
                self.out_q.put(("ig_failed", appid))
                wait = 5 * 2 ** (fails - 1)
                if isinstance(e, urllib.error.HTTPError):
                    try:
                        wait = max(wait, int(e.headers.get("Retry-After") or 0))
                    except ValueError:
                        pass
                log.warning("IG lookup failed (%d in a row): %r", fails, e)
                if fails >= 3:
                    blocked = True
                    break
                if self.stop_evt.wait(min(wait, 60)):
                    break
                continue
            fails = 0
            self.cache.put(appid, ig)
            self.out_q.put(("ig", appid, ig))
            done += 1
            if self.stop_evt.wait(config.IG_BATCH_SPACING_S + random.uniform(0, 0.6)):
                break
        self.out_q.put(("ig_done", done, blocked))


# --------------------------------------------------------------------------- #
#  4. Multi-level sorting                                                     #
# --------------------------------------------------------------------------- #
# The table sorts by a chain of levels, e.g. [Review score, Instant-Gaming price]:
# rows are grouped by the earlier levels and ordered by the last one.  Each sort
# key therefore has
#   * a FINE order  -- used when it is the last level (Steam's own order for the
#                      Steam criteria, so a single sort matches Steam exactly);
#   * a GROUP order -- readable buckets used when another level follows
#                      ("Overwhelmingly Positive", "2024", "Mar 2025", "€10–20").
SORT_LABELS = dict(SORTS)
SORT_LABELS.update({"ig": "Instant-Gaming price", "saving": "Saving"})

_PRICE_BANDS = [(0, "Free"), (5, "Under €5"), (10, "€5–10"), (20, "€10–20"),
                (40, "€20–40"), (1e9, "€40 and up")]
_DISCOUNT_BANDS = [(0, "No discount"), (24, "Up to 24% off"), (49, "25–49% off"),
                   (74, "50–74% off"), (100, "75% off or more")]
_TOP_BANDS = [(9, "Top 10 sellers"), (24, "Top 11–25"), (49, "Top 26–50"),
              (99, "Top 51–100"), (1e9, "Beyond top 100")]
_SAVING_BANDS = [(-0.005, "Steam is cheaper"), (0.995, "Save under €1"),
                 (4.995, "Save €1–5"), (9.995, "Save €5–10"), (1e9, "Save €10 or more")]
_REVIEW_LABELS = {9: "Overwhelmingly Positive", 8: "Very Positive", 7: "Positive",
                  6: "Mostly Positive", 5: "Mixed", 4: "Mostly Negative",
                  3: "Negative", 2: "Very Negative", 1: "Overwhelmingly Negative"}


def _band(value, bands):
    """Index of the first band whose upper limit is >= value (None stays None)."""
    if value is None:
        return None
    for i, (limit, _label) in enumerate(bands):
        if value <= limit:
            return i
    return len(bands) - 1


class SortSpec:
    def __init__(self, fine, fine_desc, group, group_desc, group_label,
                 none_label="Unknown"):
        self.fine, self.fine_desc = fine, fine_desc
        self.group, self.group_desc = group, group_desc
        self.group_label = group_label          # group value -> heading text
        self.none_label = none_label            # heading for rows without a value


def sort_specs(det, ranks, ig_price, saving, added):
    """
    Build the SortSpec for every key from the current data.
      det       {appid: details}       ranks  {sort: {appid: position}}
      ig_price  appid -> IG price or None
      saving    appid -> saving or None    added  appid -> timestamp or None
    """
    def rank(k):
        r = ranks.get(k, {})
        return lambda a: r.get(a)

    def d(a, f):
        return (det.get(a) or {}).get(f)

    def steam_price(a):
        return 0.0 if d(a, "free") else d(a, "price")

    def release_year(a):
        if d(a, "unreleased"):
            return 9999                         # "Coming soon" sorts as newest
        ts = d(a, "release")
        return time.localtime(ts).tm_year if ts else None

    def month_added(a):
        ts = added(a)
        if not ts:
            return None
        t = time.localtime(ts)
        return t.tm_year * 100 + t.tm_mon

    def top_rank(a):
        return ranks.get("topsellers", {}).get(a)

    def name(a):
        return (d(a, "name") or "").casefold()

    def initial(a):
        n = name(a).lstrip()
        return n[:1].upper() if n[:1].isalpha() else "#"

    band_label = lambda bands: (lambda i: bands[i][1])
    return {
        "name": SortSpec(name, False, initial, False, lambda v: v),
        "price": SortSpec(rank("price"), False,
                          lambda a: _band(steam_price(a), _PRICE_BANDS), False,
                          band_label(_PRICE_BANDS), "Not on sale yet"),
        "discount": SortSpec(rank("discount"), False,
                             lambda a: _band(d(a, "discount") or 0, _DISCOUNT_BANDS), True,
                             band_label(_DISCOUNT_BANDS)),
        "dateadded": SortSpec(rank("dateadded"), False, month_added, True,
                              lambda v: time.strftime("Added %B %Y", time.strptime(str(v), "%Y%m")),
                              "Date unknown"),
        "topsellers": SortSpec(rank("topsellers"), False,
                               lambda a: _band(top_rank(a), _TOP_BANDS), False,
                               band_label(_TOP_BANDS), "Not ranked"),
        "releasedate": SortSpec(rank("releasedate"), False, release_year, True,
                                lambda v: "Coming soon" if v == 9999 else f"Released {v}",
                                "No release date"),
        "reviews": SortSpec(rank("reviews"), False, lambda a: d(a, "review_score"), True,
                            lambda v: _REVIEW_LABELS.get(v, "Few reviews"),
                            "No reviews yet"),
        "ig": SortSpec(ig_price, False, lambda a: _band(ig_price(a), _PRICE_BANDS), False,
                       lambda i: "Instant-Gaming: " + _PRICE_BANDS[i][1],
                       "Not on Instant-Gaming / not checked yet"),
        "saving": SortSpec(saving, True, lambda a: _band(saving(a), _SAVING_BANDS), True,
                           band_label(_SAVING_BANDS), "No like-for-like comparison"),
    }


def sort_ids(ids, chain, specs):
    """
    Sort app ids by `chain` [(key, flipped), ...]: every level but the last
    groups (GROUP order), the last orders within the groups (FINE order).
    `flipped` reverses that level. Unknown values always go last.
    """
    out = sorted(ids, key=lambda a: specs["name"].fine(a))    # stable base order
    for i in range(len(chain) - 1, -1, -1):
        key, flipped = chain[i]
        sp = specs[key]
        last = i == len(chain) - 1
        fn, desc = (sp.fine, sp.fine_desc) if last else (sp.group, sp.group_desc)
        desc = desc != flipped
        if desc:
            out.sort(key=lambda a, f=fn: (f(a) is not None, f(a) if f(a) is not None else 0),
                     reverse=True)
        else:
            out.sort(key=lambda a, f=fn: (f(a) is None, f(a) if f(a) is not None else 0))
    return out


def group_headings(ids, chain, specs):
    """{index: heading text} where the primary group changes (only when there
    is more than one level, i.e. the primary level is grouping)."""
    if len(chain) < 2:
        return {}
    sp = specs[chain[0][0]]
    out, prev = {}, object()
    for i, a in enumerate(ids):
        g = sp.group(a)
        if g != prev:
            out[i] = sp.group_label(g) if g is not None else sp.none_label
            prev = g
    return out
