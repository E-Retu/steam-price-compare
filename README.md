# Steam ↔ Instant-Gaming hover price comparison

Hover any game in the **Steam desktop client** and a small popup appears next to
your cursor showing the **Steam price vs the Instant-Gaming price** and who's
cheaper. Click the popup to open the Instant-Gaming page.

It reads the `…/app/<appid>/` link under your cursor straight from Steam's own
UI, looks the game up on Steam's price API and on Instant-Gaming's own search
page, and compares them. No typing, no copy-paste.

![Wishlist table](wishlist-preview.png)

**Download:** the ready-to-run `Steam Price Compare.exe` is on the [Releases page](../../releases/latest).

---

## How to use — the easy way (no install)

1. **Double-click `Steam Price Compare.exe`.**
   A small window opens. *(First time, Windows may show a blue "Windows protected
   your PC" box because the app isn't code-signed — click **More info → Run
   anyway**. This is normal for small indie tools.)*

2. **Click the green `▶ Turn ON` button.**
   It switches on Steam's hover hook and restarts Steam for you (takes a few
   seconds — you'll see a progress message). When it says **"Ready — hover a game
   in Steam,"** you're set.

3. **Hover any game in the Steam store or library.** A popup shows the Steam
   price vs Instant-Gaming and who's cheaper. Click it (or a specific edition) to
   open that page.

4. **It lives in your system tray.** Closing the window just tucks it into the
   tray (bottom-right of the taskbar) so it keeps working in the background.
   Right-click the tray icon for **Open**, **Turn ON/OFF**, and **Quit**.
   **Quit** is what fully turns the hook off and restarts Steam — so when you're
   completely done, quit from the tray.

5. **Wishlist prices.** With the hook on, open any page of the Steam store
   inside Steam and click **☰ Wishlist prices** in the app. A table of your whole
   wishlist opens — see [Wishlist table](#wishlist-table) below.

That's it — no Python, no setup, nothing to install. Want it on your desktop?
Right-click `Steam Price Compare.exe` → **Send to → Desktop (create shortcut)**.

`Disable Steam hover.bat` is a tiny backup: only needed if the app was force-killed
(e.g. via Task Manager) before it could turn the hook off itself. It uses the
`.exe` (`Steam Price Compare.exe --disable`), so it needs no Python either.

### Advanced: run from source

If you have Python 3 and prefer the source, run **`Run from source (needs Python).bat`**
(or `python app.py`). It's the same app — the tray icon needs `pip install pystray
pillow`; without them it still runs and just turns the hook off when you close the
window. To rebuild the `.exe`: `pip install pyinstaller pillow pystray` then
`python -m PyInstaller --onefile --noconsole --name "Steam Price Compare" --icon app.ico --add-data "app.ico;." --hidden-import pystray._win32 app.py`.

---

## What you'll see

```
ELDEN RING
Steam              59.99€
Instant-Gaming     29.59€   -51%
▼  Instant-Gaming is cheaper by 30.40€  (51%)
            click → open Instant-Gaming
```

When a game has several editions on Instant-Gaming (Standard, Deluxe, …) that are
Steam keys valid in your region, the popup lists them all with a per-edition
comparison, cheapest first. The `›` marks the edition that matches the Steam page
you're hovering (the like-for-like one used for the headline verdict):

```
Resident Evil 4
Steam                 9.99€
Instant-Gaming editions              Steam · Europe
› Standard            11.19€   ▲ 1.20€ vs Steam
  Gold Edition        13.89€   ▲ 3.90€ vs Steam
  Deluxe Edition    Unavailable   out of stock
▼  Steam is cheaper by 1.20€
            click an edition → open its page
```

**Clicking** a specific edition row opens *that* edition's Instant-Gaming page.
For a single match (or a GOG/Epic fallback) clicking anywhere on the popup opens
that one page, as before.

The popup appears only while your cursor is over a game in Steam, and stays up
for as long as it is — no timeout. Move your cursor onto the popup itself and it
also stays (so you can read it or click an edition); move off both the game and
the popup and it disappears. Tune the small hide delay with `POPUP_HIDE_GRACE_MS`
in `config.py`.

The popup is honest about edge cases:

- **Editions** — `▼ vs Steam` (green) means that edition is cheaper than the
  Steam price; `▲ vs Steam` means dearer. Only Steam-key, region-valid editions
  are listed. The `›` marks the like-for-like edition used for the verdict.
- **`GOG.com key (not Steam)`** — Instant-Gaming doesn't sell a Steam key for
  this game, so the closest PC match (GOG/Epic/…) is shown and labelled. It's
  the same game, just a different launcher.
- **`Unavailable`** — shown in amber when the product can't actually be bought
  in your region: either there's no listing valid for your country, or the
  matching key is out of stock. The page link still opens so you can check.
- **No guessing** — a game only gets an Instant-Gaming price when IG lists it
  under the same name (ignoring ™/®, capitals, punctuation, edition words like
  *Deluxe*, a leading *The*, and *II* vs *2*). Anything else shows as **not on
  Instant-Gaming**. Sequels, DLC and spin-offs never match.
- **Region** — only keys valid in your region are ever considered (see below),
  so the price shown *and* the page the popup opens always match where you are.
  Console-only keys (PlayStation/Nintendo/Xbox) are ignored too.

---

## Wishlist table

A Steam-style list of every game on your wishlist: capsule image, name, release
date, reviews, top-seller rank, Steam price (with discount), Instant-Gaming
price, saving and date added. Rows cheaper on Instant-Gaming have a green edge
and a green **Save €X** pill; a red pill means Steam is cheaper.

- **Open icons** — every row has two: **S** opens the game's Steam page, **IG**
  opens its Instant-Gaming page (orange). A grey **IG** means no listing is known
  yet, and clicking it searches Instant-Gaming for the game instead.
- **Sort** — click a column heading. The *Sort by* menu has Steam's own criteria
  (*Name, Price, % Discount, Date added, Top selling, Release date, Review
  score*), and a single sort uses Steam's own ordering, so it matches the
  wishlist page exactly.
- **Sort within a sort** — click more columns to add levels (up to 3), shown as
  numbered chips ① ② ③. Example: sort by *Review score*, then click
  *Instant-Gaming*: the list is grouped under headings (Overwhelmingly Positive,
  Very Positive, …) and each group is ordered by Instant-Gaming price. The first
  level groups in readable steps (review category, release year, month added,
  price and discount bands, top 10/25/50/100). Click a sorted column again to
  reverse it, **✕** on a chip removes that level, **Reset** goes back to *Date
  added*. Games with no value for a level (no reviews, not checked on
  Instant-Gaming, …) always go last.
- **Filter by name** with the box at the top right.
- **Instant-Gaming prices** aren't fetched automatically. Press **Fetch
  Instant-Gaming prices**: games are looked up one at a time, about 1–2 s apart,
  so a 300-game wishlist takes several minutes the first time (a progress bar
  shows how far it is). You can sort and browse meanwhile; rows don't jump while
  prices arrive. Results are remembered for 12 hours (`IG_CACHE_HOURS`), so
  opening the table again is instant. If Instant-Gaming stops answering, the
  lookup pauses and keeps what it found.
- **Saving** is only shown for a like-for-like comparison: a Steam key, a
  and both prices in euros. Other keys are marked under the price (e.g.
  *GOG.com key*).
- The button only works while the hook is on, and needs a Steam **store** page
  open in Steam (the Store tab): that's where your wishlist is read from, so it
  stays private — no need to make your profile public.

## Accuracy notes

- **Steam side** is the live store price for your region (`COUNTRY` in
  `config.py`, default `es` → EUR).
- **Instant-Gaming side** is read from their own search page — the same prices
  their website shows in listings. Exact name matches (ignoring edition words
  like *Deluxe* / *GOTY* at the end of a title) always win. Only **Steam keys** are treated as a true
  like-for-like match; other PC stores are a clearly-labelled fallback.
- **Region** — IG sells region-locked variants (Europe / US & CA / Latin
  America / …), each its own page. The tool keeps only keys valid in your
  country (it follows `COUNTRY`, default `es`) using the same whitelist/blacklist
  rule IG's own site uses, so you never get sent to an out-of-region page.
- **Currency** — Instant-Gaming lists prices in EUR. If your Steam region isn't
  a euro country, the popup shows both prices but says it can't compare them.
- Prices are cached for 5 minutes per game (see `CACHE_SECONDS`). A price is
  only looked up once the cursor rests on a game for `HOVER_DWELL_MS` (0.2 s),
  so sweeping across a page of games doesn't fire dozens of lookups.

Change region/currency, the matching strictness, or platform preferences in
**`config.py`**.

---

## Security

Enabling the hover feature switches on Steam's **CEF remote-debugging** port,
bound to **`127.0.0.1:8080`** (localhost only — not reachable from the network).

While it's on, any program running as your Windows user can inspect and script
the Steam client's web UI, including your logged-in store session (it could, for
example, read session cookies or click things in Steam for you). Only run it on a
PC where you trust the other software you run. The risk is limited to while the
hook is on, and the tool **turns it off for you when you Quit** (from
the tray icon, or the Turn OFF button) — it removes the flag and restarts Steam.
So the port is only open while you're actively using the tool. Note that just
*closing the window* tucks it into the tray and keeps the hook on; use **Quit**
to fully turn it off. The **`Disable Steam hover.bat`** script is a manual backup
in case the app is force-killed before it can clean up.

This is the same mechanism Steam client mods (e.g. Millennium) use — a supported
launch flag, not an exploit.

**The tool's own footprint is deliberately small:**

- It opens **no extra ports and runs no local server**. The hook it injects into
  Steam just records the appid under your cursor in a page variable; the tool
  *reads* that value back over Steam's existing debug connection. So the only
  thing it ever connects to locally is Steam's own debug port.
- The code it injects into Steam is fixed: the hover snippet notes the appid under
  your cursor, and the wishlist snippet (below) reads your wishlist's app ids,
  dates added and sort orders. Nothing else from the page, your account or your
  session is read, and none of it is sent anywhere.
- All outbound traffic is HTTPS with normal certificate verification, only to
  `store.steampowered.com` / `api.steampowered.com` (Steam) and
  `www.instant-gaming.com` (search page).
  No `pip` packages, no `shell`, no `eval`.
- **Wishlist table** (only when you open it): a snippet run in your open Steam
  store page loads your own wishlist page there, signed in as you, and returns
  just the app ids, dates added and Steam's sort orders. Your cookies and login
  never leave Steam's page. Game details and capsule images come from Steam's public store API / CDN.
  When you press **Fetch IG prices**, each game's name is searched on
  Instant-Gaming.
- The only things written to disk are a small error log,
  `%LOCALAPPDATA%\SteamPriceCompare\app.log` (max ~0.5 MB; errors and on/off
  events, never which games you hover or have wishlisted), and
  `ig_cache.json` in the same folder: the Instant-Gaming matches found for your
  wishlist games (listing name, price, link), so the table opens instantly.
  Delete it any time.

---

## Files

| File | Purpose |
|------|---------|
| **`Steam Price Compare.exe`** | **The app — double-click this. No install needed.** |
| `Disable Steam hover.bat` | Backup off-switch (only if the app was force-killed) |
| `Run from source (needs Python).bat` | Advanced: launch the Python source instead |
| `app.py` | The running tool: control panel + hover watcher + cursor popup |
| `config.py` | Region, currency, matching, timings — all the knobs |
| `price_engine.py` | Steam + Instant-Gaming price lookup and comparison |
| `steam_cdp.py` | Talks to Steam's CEF, injects the hover hook |
| `setup_steam.py` | Enable/disable the debugging hook, restart Steam |
| `wishlist.py` | Reads the wishlist + Steam's sort orders, details, images, IG lookups, cache and the multi-level sort |
| `wishlist_ui.py` | The wishlist table window |
| `applog.py` | The small error log (see Security) |
| `app.ico` | App icon |

### Command line (optional)

```bat
python setup_steam.py status         :: is debugging on? is the port live?
python setup_steam.py enable
python setup_steam.py disable
python price_engine.py 1245620       :: compare a single appid (Elden Ring)
"Steam Price Compare.exe" --disable  :: turn the hook off without opening the app
```
