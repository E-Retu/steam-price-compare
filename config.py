"""
config.py  -  all the tweakable knobs in one place.
"""

# --- Region / currency -------------------------------------------------------
# Steam price region (two-letter country code). "es" -> Spain -> EUR.
# Change to "us" for USD, "gb" for GBP, "de" for EUR (Germany), etc.
COUNTRY = "es"
CURRENCY = "EUR"          # used only for the currency symbol when Steam omits it

# --- Instant-Gaming search ----------------------------------------------------
# IG's own search page; results are read from the JSON it embeds. (IG retired
# the public Algolia index this app used to query directly.) The language path
# (/en/, /es/, /fr/ ...) picks the result language.
IG_SEARCH_URL = "https://www.instant-gaming.com/en/search/"

# Only consider Instant-Gaming keys that are actually usable in your country.
# IG sells region-locked variants (Europe / US & CA / Latin America / ...), each
# its own product page.  We keep only those valid here, using the same
# whitelist/blacklist logic IG's own site uses, so the price shown -- and the
# page the popup opens -- always matches your region.
# Follows COUNTRY above, so Steam prices and IG keys always use the same region.
IG_REGION_COUNTRY = COUNTRY.upper()

# When no Steam key exists on Instant-Gaming we fall back to another *PC*
# platform.  Higher number = more preferred.  Anything not listed here
# (PlayStation Store, Nintendo eShop, Xbox ...) is a console key and is ignored,
# because it can't be used by someone buying on Steam.
IG_PLATFORM_PREF = {
    "Steam": 100,
    "GOG.com": 40,
    "Epic Games": 30,
    "Ubisoft Connect": 25,
    "Uplay": 25,
    "EA App": 20,
    "Origin": 20,
    "Battle.net": 18,
    "Rockstar": 15,
    "Microsoft Store": 10,   # Windows / Play-Anywhere titles
}

# --- Wishlist table -----------------------------------------------------------
# "Fetch IG prices" looks games up one at a time, this many seconds apart (plus
# a little random jitter), so Instant-Gaming isn't flooded with requests.
IG_BATCH_SPACING_S = 1.2
# Instant-Gaming prices found for wishlist games are kept on disk this long
# ("not on Instant-Gaming" results half as long).
IG_CACHE_HOURS = 12

# --- Local plumbing ----------------------------------------------------------
CEF_PORT = 8080           # Steam's CEF remote-debugging port (fixed by Steam)
CACHE_SECONDS = 300       # re-use a comparison for this long per appid

# --- Popup behaviour ---------------------------------------------------------
# The popup is shown only while the cursor is over a game in Steam, and stays up
# indefinitely as long as it is (or while the cursor is on the popup itself). It
# hides once the cursor has been off both for this grace period -- a small buffer
# so moving between two adjacent games doesn't flicker.
POPUP_HIDE_GRACE_MS = 220
# The price is looked up once the cursor has rested on a game this long, so
# sweeping across a grid of games doesn't fire a lookup for each one.
HOVER_DWELL_MS = 200
POPUP_OFFSET = (18, 18)      # pixels right/down from the cursor
