"""
app.py  -  Steam <-> Instant-Gaming hover price comparison.

Run it, then hover any game in the Steam desktop client.  A small popup appears
next to your cursor showing the Steam price vs the Instant-Gaming price and who
is cheaper.  Click the popup to open the Instant-Gaming page.

Pieces (all local, std-lib only):
  * a watcher thread          -> polls Steam over its CDP debug port for the
                                 appid currently under the cursor
  * a worker thread           -> turns an appid into a price comparison
  * a Tk popup (main thread)  -> draws the result next to the cursor

Note: Steam's store pages block any network call to localhost, so the page can't
push to us.  Instead a tiny injected hook records the hovered appid in a page
variable and we *pull* it over the CDP connection.  That means there is no extra
local server / open port -- the only thing we talk to is Steam's own debug port.
"""

import os
import sys
import time
import queue
import threading
import webbrowser

import config
import steam_cdp
from applog import log, setup as setup_log
import setup_steam
from price_engine import compare, currency_symbol, IG_CURRENCY


def _resource(name):
    """Path to a bundled resource, working both as a script and a PyInstaller exe."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)

try:
    import tkinter as tk
    from tkinter import font as tkfont
except Exception:
    print("tkinter is required but not available in this Python.")
    sys.exit(1)


# Make geometry / pointer coords line up on high-DPI displays.
def _dpi_aware():
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor v1
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _virtual_screen(win):
    """(x, y, w, h) of the whole desktop across all monitors (Windows)."""
    try:
        import ctypes
        gsm = ctypes.windll.user32.GetSystemMetrics
        w, h = gsm(78), gsm(79)          # SM_CXVIRTUALSCREEN / SM_CYVIRTUALSCREEN
        if w and h:
            return gsm(76), gsm(77), w, h  # SM_XVIRTUALSCREEN / SM_YVIRTUALSCREEN
    except Exception:
        pass
    return 0, 0, win.winfo_screenwidth(), win.winfo_screenheight()


# Thread-safe channels between the background threads and the Tk main loop.
result_q = queue.Queue()    # (appid, result-dict) ready to render
worker_q = queue.Queue()    # appids awaiting a price comparison


# --------------------------------------------------------------------------- #
#  Worker: appid -> comparison (runs off the UI thread so hovers stay snappy) #
# --------------------------------------------------------------------------- #
def start_worker():
    def loop():
        while True:
            appid = worker_q.get()
            # Only the newest request matters: skip any the cursor already left.
            try:
                while True:
                    appid = worker_q.get_nowait()
            except queue.Empty:
                pass
            try:
                result_q.put((appid, compare(appid)))
            except Exception as e:
                log.exception("compare failed for %s", appid)
                result_q.put((appid, {"appid": appid, "error": str(e)}))
    threading.Thread(target=loop, daemon=True).start()


# --------------------------------------------------------------------------- #
#  Watcher: poll Steam's CDP port for the appid under the cursor              #
# --------------------------------------------------------------------------- #
def start_watcher(publish_state, publish_hover):
    """
    Background thread. Does its jobs OFF the UI thread:
      * publishes the appid the cursor is over in Steam RIGHT NOW (or None) so the
        popup can follow the cursor live -- shown while hovering a game, hidden
        when not.
      * publishes (enabled, live) state so the UI never has to do its own
        blocking network/IO check (that was causing window-drag stutter).
    Both callbacks just set values -- no Tk calls.
    """
    steam_path = setup_steam.steam_path()

    # Steam's UI threads serve every DevTools request we make, so the hot loop
    # only does one cheap Runtime.evaluate per page over connections that stay
    # open (HoverPoller). Liveness and the page list are refreshed every
    # REFRESH_S, or straight away when polling stops working.
    REFRESH_S = 2.0

    def loop():
        poller = steam_cdp.HoverPoller()
        targets = []
        last_refresh = 0.0
        while True:
            now = time.time()
            if now - last_refresh > REFRESH_S:
                last_refresh = now
                enabled = bool(steam_path and setup_steam.is_enabled(steam_path))
                try:
                    targets = steam_cdp.hoverable_targets()
                    live = True
                except Exception:
                    targets, live = [], False
                publish_state(enabled, live)

            if not targets:
                poller.close_all()
                publish_hover(None)
                time.sleep(1.0)
                last_refresh = 0.0      # re-check Steam next time round
                continue

            try:
                cur, ok = poller.poll(targets)
            except Exception:
                cur, ok = None, False
            publish_hover(cur)
            if not ok:
                last_refresh = 0.0      # pages gone / Steam closed: re-list now

            time.sleep(0.15)
    threading.Thread(target=loop, daemon=True).start()


# --------------------------------------------------------------------------- #
#  The cursor popup                                                           #
# --------------------------------------------------------------------------- #
C_BG     = "#11161d"
C_TEXT   = "#e6edf3"
C_DIM    = "#8b98a5"
C_STEAM  = "#66c0f4"
C_GREEN  = "#3fb950"
C_RED    = "#ff7b72"
C_AMBER  = "#d29922"

# --- Direction C "Refined Ledger" popup palette --------------------------- #
C_CARD2    = "#10151c"   # card fill
C_BORDER2  = "#2a3340"   # card border
C_DIVIDER  = "#1c242e"   # hairline divider
C_MUTED    = "#7c8b99"   # eyebrow / footer / sub
C_VALUE    = "#cdd6e0"   # neutral price value
C_WAS      = "#6b7785"   # struck-through "was" price
C_RAIL_DIM = "#3a4654"   # neutral accent rail
C_TAG_BG   = "#161d27"
C_TAG_BD   = "#243043"
C_DOT_OFF  = "#2c3848"   # non-matched edition dot
PILL_GREEN = ("#62d07d", "#12291a")   # (fg, bg)
PILL_BLUE  = ("#79cdf2", "#10222f")
CHIP_UP    = ("#ff9b94", "#2b1a1a")   # ▲ pricier than Steam
CHIP_DOWN  = ("#62d07d", "#12291a")   # ▼ cheaper than Steam

# popup card geometry
_R = 13            # corner radius
_RAIL_INSET = 7    # gap left of the accent rail
_RAIL_W = 4        # accent rail width
_RAIL_GAP = 11     # gap between rail and content
_PAD_R = 15        # card padding right of content
_PAD_T = 13        # card padding above content
_PAD_B = 13        # card padding below content


class Popup:
    def __init__(self, root):
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)

        # A color-key for true rounded corners: the canvas paints this color
        # outside the rounded card, and Windows makes those pixels transparent.
        # If the platform refuses it, fall back to an opaque square-ish card.
        self._matte = "#ff00ff"
        self._rounded = True
        try:
            self.win.wm_attributes("-transparentcolor", self._matte)
        except tk.TclError:
            self._rounded = False
        bg = self._matte if self._rounded else C_CARD2
        self.win.configure(bg=bg)

        self.canvas = tk.Canvas(self.win, bg=bg, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        # Clicking the card chrome (margins / rail) opens the headline page.
        # Content widgets are embedded via create_window with their own bindings,
        # so this canvas handler never double-fires on them.
        self.canvas.bind("<Button-1>", lambda _e=None: self._open(self._url))

        self.content = None
        self._url = None
        self._cardw = None
        self._cardh = None

        self.f_title = tkfont.Font(family="Segoe UI Semibold", size=12)
        self.f_label = tkfont.Font(family="Segoe UI", size=10)
        self.f_small = tkfont.Font(family="Segoe UI", size=9)
        self.f_price = tkfont.Font(family="Segoe UI Semibold", size=11)
        self.f_pill = tkfont.Font(family="Segoe UI Semibold", size=8)
        self.f_strike = tkfont.Font(family="Segoe UI", size=9, overstrike=True)

    # -- card scaffolding --------------------------------------------------- #
    def _begin(self):
        """Start a fresh content frame (the rounded card is drawn in _finish)."""
        if self.content is not None:
            self.content.destroy()
        self.content = tk.Frame(self.canvas, bg=C_CARD2)
        return self.content

    @staticmethod
    def _round_rect(c, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return c.create_polygon(pts, smooth=True, **kw)

    def _pill(self, parent, text, fg, bg):
        f = self.f_pill
        w = f.measure(text)
        h = f.metrics("linespace")
        cw, ch = w + 14, h + 4
        c = tk.Canvas(parent, width=cw, height=ch, bg=C_CARD2,
                      highlightthickness=0, bd=0)
        self._round_rect(c, 1, 1, cw - 1, ch - 1, ch / 2 - 1, fill=bg, outline="")
        c.create_text(cw / 2, ch / 2 + 1, text=text, fill=fg, font=f)
        return c

    def _tag(self, parent, text):
        f = self.f_small
        cw = f.measure(text) + 14
        ch = f.metrics("linespace") + 4
        c = tk.Canvas(parent, width=cw, height=ch, bg=C_CARD2,
                      highlightthickness=0, bd=0)
        self._round_rect(c, 1, 1, cw - 1, ch - 1, 5, fill=C_TAG_BG,
                         outline=C_TAG_BD, width=1)
        c.create_text(cw / 2, ch / 2 + 1, text=text, fill=C_MUTED, font=f)
        return c

    def _header(self, parent, title, tag=None):
        h = tk.Frame(parent, bg=C_CARD2)
        h.pack(fill="x", pady=(0, 7))
        if tag:
            self._tag(h, tag).pack(side="right", padx=(8, 0))
        tk.Label(h, text=title, bg=C_CARD2, fg=C_TEXT, font=self.f_title,
                 wraplength=250, justify="left").pack(side="left")

    def _finish(self, rail_color, x, y):
        """Measure the content, draw the rounded card + rail, place, show."""
        c = self.canvas
        c.delete("all")
        self.content.update_idletasks()
        cw = self.content.winfo_reqwidth()
        ch = self.content.winfo_reqheight()
        content_x = _RAIL_INSET + _RAIL_W + _RAIL_GAP
        card_w = content_x + cw + _PAD_R
        card_h = _PAD_T + ch + _PAD_B
        self._cardw, self._cardh = card_w, card_h
        c.config(width=card_w, height=card_h)
        self._round_rect(c, 0.5, 0.5, card_w - 0.5, card_h - 0.5, _R,
                         fill=C_CARD2, outline=C_BORDER2, width=1)
        self._round_rect(c, _RAIL_INSET, _PAD_T, _RAIL_INSET + _RAIL_W,
                         card_h - _PAD_T, _RAIL_W / 2, fill=rail_color, outline="")
        c.create_window(content_x, _PAD_T, anchor="nw", window=self.content)
        self._bind_clicks(self.content, self._url)
        self._place(x, y)

    def _row(self, parent, left, right, right_color=C_TEXT, sub=None):
        r = tk.Frame(parent, bg=C_CARD2)
        r.pack(fill="x", pady=(3, 0))
        tk.Label(r, text=left, bg=C_CARD2, fg=C_DIM, font=self.f_label).pack(side="left")
        tk.Label(r, text=right, bg=C_CARD2, fg=right_color,
                 font=self.f_price).pack(side="right")
        if sub:
            s = tk.Frame(parent, bg=C_CARD2)
            s.pack(fill="x")
            tk.Label(s, text=sub, bg=C_CARD2, fg=C_DIM,
                     font=self.f_small).pack(side="right")

    def _price_row(self, parent, label, value_text, value_color, was=None, disc=None):
        """A store row: label left; was-price + discount pill + value right."""
        r = tk.Frame(parent, bg=C_CARD2)
        r.pack(fill="x", pady=(3, 0))
        tk.Label(r, text=label, bg=C_CARD2, fg=C_DIM, font=self.f_label).pack(side="left")
        tk.Label(r, text=value_text, bg=C_CARD2, fg=value_color,
                 font=self.f_price).pack(side="right")
        if disc:
            self._pill(r, disc, *PILL_GREEN).pack(side="right", padx=(0, 7))
        if was:
            tk.Label(r, text=was, bg=C_CARD2, fg=C_WAS,
                     font=self.f_strike).pack(side="right", padx=(0, 7))

    @staticmethod
    def _edition_label(full_name, game_name):
        """Shorten 'Game Name - Deluxe Edition' to just 'Deluxe Edition'."""
        fn = (full_name or "").strip()
        gn = (game_name or "").strip()
        if gn and fn.lower().startswith(gn.lower()):
            rest = fn[len(gn):].lstrip(" -:–—").strip()
            return rest or "Standard"
        return fn

    def _edition_row(self, parent, ed, sym, game_name):
        # One container per edition, tagged with its own URL so a click anywhere
        # on this edition opens *that* edition's page.
        box = tk.Frame(parent, bg=C_CARD2)
        box.pack(fill="x", pady=(3, 0))
        box._ig_url = ed.get("url")

        r = tk.Frame(box, bg=C_CARD2)
        r.pack(fill="x")
        matched = ed.get("is_match")

        dot = tk.Canvas(r, width=11, height=15, bg=C_CARD2,
                        highlightthickness=0, bd=0)
        dot.create_oval(2, 5, 9, 12, fill=(C_GREEN if matched else C_DOT_OFF),
                        outline="")
        dot.pack(side="left")
        label = self._edition_label(ed.get("name", ""), game_name)
        if len(label) > 24:
            label = label[:23] + "…"
        tk.Label(r, text=label, bg=C_CARD2, fg=(C_TEXT if matched else C_DIM),
                 font=self.f_label).pack(side="left", padx=(3, 0))

        if not ed.get("available"):
            tk.Label(r, text="Unavailable", bg=C_CARD2, fg=C_AMBER,
                     font=self.f_price).pack(side="right")
            sub = "out of stock"
            if ed.get("price") is not None:
                sub += f"    list {ed['price']:.2f}{sym}"
            s = tk.Frame(box, bg=C_CARD2)
            s.pack(fill="x")
            tk.Label(s, text=sub, bg=C_CARD2, fg=C_DIM,
                     font=self.f_small).pack(side="right")
            return

        vs = ed.get("vs_steam")
        cheaper = vs is not None and vs > 0.009
        tk.Label(r, text=f"{ed['price']:.2f}{sym}", bg=C_CARD2,
                 fg=(C_GREEN if cheaper else C_VALUE),
                 font=self.f_price).pack(side="right")
        if vs is not None:
            if vs > 0.009:
                self._pill(r, f"▼ {vs:.2f}{sym}", *CHIP_DOWN).pack(side="right", padx=(0, 7))
            elif vs < -0.009:
                self._pill(r, f"▲ {-vs:.2f}{sym}", *CHIP_UP).pack(side="right", padx=(0, 7))
            else:
                self._pill(r, "= Steam", C_MUTED, C_TAG_BG).pack(side="right", padx=(0, 7))
        if ed.get("discount"):
            s = tk.Frame(box, bg=C_CARD2)
            s.pack(fill="x")
            tk.Label(s, text=f"-{ed['discount']}% off retail", bg=C_CARD2,
                     fg=C_DIM, font=self.f_small).pack(side="right")

    def show_loading(self, appid, x, y):
        self._url = f"https://store.steampowered.com/app/{appid}/"
        c = self._begin()
        tk.Label(c, text="Comparing prices…", bg=C_CARD2, fg=C_DIM,
                 font=self.f_label).pack(padx=2, pady=6)
        self._finish(C_RAIL_DIM, x, y)

    def show_result(self, res, x, y):
        sym = currency_symbol(res.get("currency"))
        isym = currency_symbol(IG_CURRENCY)   # IG listing prices are in EUR
        c = self._begin()

        if res.get("error"):
            self._url = None
            tk.Label(c, text=res["error"], bg=C_CARD2, fg=C_RED, font=self.f_label,
                     wraplength=230, justify="left").pack(pady=4)
            self._finish(C_AMBER, x, y)
            return

        g = res.get("ig") or {}
        editions = res.get("editions")
        multi = bool(editions and len(editions) >= 2)
        cheaper = res.get("cheaper")

        # title (+ platform tag for a single match)
        tag = None
        if not multi and not g.get("not_found") and g.get("platform"):
            tag = "Steam key" if g.get("is_steam") else f"{g.get('platform')} key"
        self._header(c, res["name"], tag)

        # Steam row
        s = res.get("steam") or {}
        if s.get("free"):
            self._row(c, "Steam", "Free", C_STEAM)
        elif s.get("unavailable"):
            self._row(c, "Steam", "n/a", C_DIM, sub="not sold in your region")
        else:
            self._price_row(
                c, "Steam", f"{s['price']:.2f}{sym}",
                C_STEAM if cheaper == "steam" else C_VALUE,
                was=(f"{s['list']:.2f}{sym}" if s.get("discount") else None),
                disc=(f"-{s['discount']}%" if s.get("discount") else None))

        # Instant-Gaming section
        self._url = None
        if multi:
            hdr = tk.Frame(c, bg=C_CARD2)
            hdr.pack(fill="x", pady=(8, 2))
            tk.Label(hdr, text="Instant-Gaming editions", bg=C_CARD2,
                     fg=C_STEAM, font=self.f_small).pack(side="left")
            tk.Label(hdr, text=f"Steam keys · {g.get('region') or 'your region'}",
                     bg=C_CARD2, fg=C_MUTED,
                     font=self.f_small).pack(side="right")
            for ed in editions[:5]:
                self._edition_row(c, ed, isym, res["name"])
            self._url = g.get("url")
        elif g.get("not_found"):
            self._row(c, "Instant-Gaming", "Unavailable", C_AMBER,
                      sub=("couldn't reach the site" if g.get("lookup_failed")
                           else "no listing for your region"))
            self._url = g.get("search_url")
        elif not g.get("available"):
            sub_bits = []
            if not g.get("is_steam"):
                sub_bits.append(f"{g.get('platform')} key")
            sub_bits.append("out of stock")
            if g.get("price") is not None:
                sub_bits.append(f"last {g['price']:.2f}{isym}")
            self._row(c, "Instant-Gaming", "Unavailable", C_AMBER,
                      sub="    ".join(sub_bits))
            self._url = g.get("url")
        else:
            self._price_row(
                c, "Instant-Gaming", f"{g['price']:.2f}{isym}",
                C_GREEN if cheaper == "ig" else C_VALUE,
                was=(f"{g['list']:.2f}{isym}" if (g.get("discount") and g.get("list")) else None),
                disc=(f"-{g['discount']}%" if g.get("discount") else None))
            note = []
            if not g.get("is_steam"):
                note.append(f"{g.get('platform')} key (not Steam)")
            if g.get("region") and g["region"] != "Worldwide":
                note.append(f"region: {g['region']}")
            if note:
                nf = tk.Frame(c, bg=C_CARD2)
                nf.pack(fill="x")
                tk.Label(nf, text="    ".join(note), bg=C_CARD2, fg=C_DIM,
                         font=self.f_small).pack(side="right")
            self._url = g.get("url")

        # verdict line (divider + concise verdict + savings pill)
        vcolor = {"ig": C_GREEN, "steam": C_STEAM, "equal": C_AMBER}.get(cheaper, C_MUTED)
        tk.Frame(c, bg=C_DIVIDER, height=1).pack(fill="x", pady=(9, 0))
        vr = tk.Frame(c, bg=C_CARD2)
        vr.pack(fill="x", pady=(8, 0))
        if cheaper in ("ig", "steam") and res.get("saving"):
            line = "▼ Instant-Gaming is cheaper" if cheaper == "ig" else "▼ Steam is cheaper"
            self._pill(vr, f"{res['saving']:.2f}{sym} · {res['saving_pct']}%",
                       *(PILL_GREEN if cheaper == "ig" else PILL_BLUE)).pack(side="right")
            tk.Label(vr, text=line, bg=C_CARD2, fg=vcolor,
                     font=self.f_label).pack(side="left")
        else:
            tk.Label(vr, text=res.get("verdict") or "", bg=C_CARD2, fg=vcolor,
                     font=self.f_label, wraplength=240, justify="left").pack(side="left")

        # hint
        if multi:
            hint = "click an edition → open its page"
        elif g.get("not_found"):
            hint = "click → search Instant-Gaming" if self._url else ""
        else:
            hint = "click → open Instant-Gaming" if self._url else ""
        if hint:
            tk.Label(c, text=hint, bg=C_CARD2, fg=C_MUTED,
                     font=self.f_small).pack(anchor="e", pady=(7, 0))

        rail = {"ig": C_GREEN, "steam": C_STEAM, "equal": C_AMBER}.get(cheaper)
        if rail is None:
            rail = C_AMBER if (g.get("not_found") or not g.get("available")) else C_RAIL_DIM
        self._finish(rail, x, y)

    # -- placement / lifecycle --------------------------------------------- #
    def _place(self, x, y):
        self.win.update_idletasks()
        w = int(self._cardw or self.win.winfo_reqwidth())
        h = int(self._cardh or self.win.winfo_reqheight())
        vx, vy, vw, vh = _virtual_screen(self.win)
        ox, oy = config.POPUP_OFFSET
        px = min(x + ox, vx + vw - w - 8)
        py = y + oy
        if py + h > vy + vh - 8:
            py = y - h - oy
        px, py = max(px, vx + 8), max(py, vy + 8)
        self.win.geometry(f"{w}x{h}+{px}+{py}")   # "+-1000" = left monitor
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        # No timer: the popup's lifetime is driven entirely by the hover state
        # (handled in the main pump loop). It stays up while a game is hovered.

    def cursor_over(self):
        """True if the OS cursor is currently within the popup window."""
        try:
            if self.win.state() == "withdrawn":
                return False
            px, py = self.win.winfo_pointerxy()
            x, y = self.win.winfo_rootx(), self.win.winfo_rooty()
            w, h = self.win.winfo_width(), self.win.winfo_height()
            return x <= px < x + w and y <= py < y + h
        except tk.TclError:
            return False

    def hide(self):
        self.win.withdraw()

    def _bind_clicks(self, widget, default_url):
        """
        Bind a click on every widget to open a URL. A widget (or any ancestor)
        tagged with `_ig_url` overrides the default for itself and its subtree --
        that's how each edition row opens its own page while the rest of the
        popup opens the headline match.
        """
        url = getattr(widget, "_ig_url", None) or default_url
        widget.bind("<Button-1>", lambda _e=None, u=url: self._open(u))
        for c in widget.winfo_children():
            self._bind_clicks(c, url)

    def _open(self, url):
        if url:
            webbrowser.open(url)
        self.hide()


# --------------------------------------------------------------------------- #
#  Main                                                                       #
# --------------------------------------------------------------------------- #
class ControlPanel:
    """
    The single window the user sees: a friendly on/off switch + status.

    It owns the whole setup so the user never touches a .bat or a command line --
    one button turns the Steam hook on (with a restart + progress) and off again.
    """
    def __init__(self, root, on_toggle, on_close, on_wishlist):
        self.root = root
        self._busy = False
        self._steam_path = setup_steam.steam_path()
        # Cached state, kept fresh by the background watcher (never touch the
        # network from the UI thread -- that was stalling window drags).
        self._st_enabled = self.is_enabled()
        self._st_live = False
        self._error = None        # (message, was_turning_on) of the last failure
        self.has_tray = False     # set by main() once the tray icon is built

        root.title("Steam Price Compare")
        root.configure(bg=C_BG)
        root.resizable(False, False)
        root.geometry("+90+90")              # size follows the content
        root.protocol("WM_DELETE_WINDOW", on_close)
        try:
            root.iconbitmap(_resource("app.ico"))
        except Exception:
            pass

        wrap = tk.Frame(root, bg=C_BG)
        wrap.pack(fill="both", expand=True, padx=20, pady=18)

        tk.Label(wrap, text="Steam  ↔  Instant-Gaming", bg=C_BG, fg=C_STEAM,
                 font=tkfont.Font(family="Segoe UI", size=14, weight="bold")
                 ).pack(anchor="w")
        tk.Label(wrap, text="Hover any game in Steam to see if it's\ncheaper on Instant-Gaming.",
                 bg=C_BG, fg=C_DIM, justify="left",
                 font=tkfont.Font(family="Segoe UI", size=9)
                 ).pack(anchor="w", pady=(3, 14))

        srow = tk.Frame(wrap, bg=C_BG)
        srow.pack(anchor="w", fill="x")
        self.dot = tk.Label(srow, text="●", bg=C_BG, fg=C_DIM,
                            font=tkfont.Font(size=12))
        self.dot.pack(side="left")
        self.status = tk.Label(srow, text="Checking…", bg=C_BG, fg=C_TEXT,
                               font=tkfont.Font(family="Segoe UI", size=10, weight="bold"))
        self.status.pack(side="left", padx=(7, 0))

        self.btn = tk.Button(wrap, text="…", command=on_toggle, relief="flat",
                             bd=0, cursor="hand2", pady=9,
                             font=tkfont.Font(family="Segoe UI", size=11, weight="bold"))
        self.btn.pack(fill="x", pady=(16, 6))

        self.wl_btn = tk.Button(wrap, text="☰   Wishlist prices", command=on_wishlist,
                                relief="flat", bd=0, cursor="hand2", pady=7,
                                bg="#2a3340", fg=C_TEXT, activebackground="#374251",
                                activeforeground=C_TEXT, disabledforeground="#56606b",
                                font=tkfont.Font(family="Segoe UI", size=10))
        self.wl_btn.pack(fill="x", pady=(0, 10))

        self.note = tk.Label(wrap, text="", bg=C_BG, fg="#6b7785", justify="left",
                             wraplength=318, font=tkfont.Font(family="Segoe UI", size=8))
        self.note.pack(anchor="w")

    # -- state ------------------------------------------------------------- #
    def is_enabled(self):
        """One-shot real check (used for toggle decisions, not in the refresh loop)."""
        return bool(self._steam_path and setup_steam.is_enabled(self._steam_path))

    def hook_on(self):
        """The hook counts as on if the flag is set OR a running Steam still has
        the port open (e.g. a Turn OFF whose Steam restart failed)."""
        return self.is_enabled() or self._st_live

    def publish_state(self, enabled, live):
        """Called from the watcher thread -- just stores booleans, no Tk calls."""
        self._st_enabled = enabled
        self._st_live = live

    def set_busy(self, text):
        self._busy = True
        self._error = None
        self.dot.config(fg=C_AMBER)
        self.status.config(text=text)
        self.btn.config(state="disabled", text="Working…",
                        bg="#2a3340", fg=C_DIM, activebackground="#2a3340")
        self.wl_btn.config(state="disabled")
        self.note.config(text="This takes a few seconds while Steam restarts.")
        self.root.update_idletasks()

    def clear_busy(self, error=None):
        self._busy = False
        self._error = error
        self.refresh()

    def refresh(self):
        """Drive the dot / status / button from cached state (no I/O here)."""
        if self._busy:
            return
        enabled = self._st_enabled
        live = self._st_live
        # the wishlist is read through the hook, so it needs Steam's port live
        self.wl_btn.config(state="normal" if live else "disabled")
        if self._error:
            msg, was_on = self._error
            # resolved by itself? (Turn ON came up late / Turn OFF took effect)
            if (was_on and enabled and live) or (not was_on and not enabled and not live):
                self._error = None
        if self._error:
            hook_on = enabled or live
            self.dot.config(fg=C_RED)
            self.status.config(text="Steam needs a hand")
            self.btn.config(state="normal",
                            text="■   Turn OFF" if hook_on else "▶   Turn ON",
                            bg="#2a3340" if hook_on else C_GREEN,
                            fg=C_TEXT if hook_on else "#0b1117",
                            activebackground="#374251" if hook_on else "#5fd07a")
            self.note.config(text=msg)
            return
        if not enabled:
            self.dot.config(fg=C_DIM)
            self.status.config(text="Off")
            self.btn.config(state="normal", text="▶   Turn ON", bg=C_GREEN,
                            fg="#0b1117", activebackground="#5fd07a")
            self.note.config(text="Switches on Steam's built-in local hook so the tool can "
                                  "read the game you're hovering. It stays on your PC only.")
        elif live:
            self.dot.config(fg=C_GREEN)
            self.status.config(text="Ready — hover a game in Steam")
            self.btn.config(state="normal", text="■   Turn OFF", bg="#2a3340",
                            fg=C_TEXT, activebackground="#374251")
            self.note.config(text=("Leave this running while you browse Steam. "
                                   "Closing this window keeps it in the tray — use "
                                   "the tray icon's Quit to turn it off.")
                             if self.has_tray else
                             ("Leave this running while you browse Steam. "
                              "Closing it turns the hook back off."))
        else:
            self.dot.config(fg=C_AMBER)
            self.status.config(text="Starting Steam… one moment")
            self.btn.config(state="normal", text="■   Turn OFF", bg="#2a3340",
                            fg=C_TEXT, activebackground="#374251")
            self.note.config(text="")


def build_tray(cmd_q, panel):
    """A system-tray icon, or None if pystray/Pillow aren't available."""
    try:
        import pystray
        from PIL import Image
    except Exception:
        return None
    try:
        image = Image.open(_resource("app.ico"))
    except Exception:
        return None

    def toggle_text(_item=None):
        return "Turn OFF comparison" if panel._st_enabled else "Turn ON comparison"

    menu = pystray.Menu(
        pystray.MenuItem("Open", lambda *a: cmd_q.put("show"), default=True),
        pystray.MenuItem(toggle_text, lambda *a: cmd_q.put("toggle")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", lambda *a: cmd_q.put("quit")),
    )
    return pystray.Icon("steam_price_compare", image, "Steam Price Compare", menu)


def main():
    _dpi_aware()
    start_worker()
    log.info("started")

    root = tk.Tk()

    # Everything that touches Tk runs on this (main) thread. Background threads
    # (tray, toggle/quit workers) only put commands on this queue; tick() runs
    # them. Tkinter isn't thread-safe, so no root.after() from other threads.
    cmd_q = queue.Queue()
    tray = {"icon": None}
    closing = {"started": False, "finished": False, "after_toggle": False}
    toggling = {"active": False}
    minimized_once = {"done": False}

    def finish_quit():
        if closing["finished"]:
            return
        closing["finished"] = True
        if wl_win["w"] is not None and wl_win["w"].exists():
            wl_win["w"].close()
        if tray["icon"]:
            try:
                tray["icon"].stop()
            except Exception:
                pass
        log.info("quit")
        root.quit()

    def really_quit():
        # Full exit: turn the hook off (if on) in the background so the window
        # stays responsive while Steam restarts, then end the loop.
        if closing["started"]:
            return
        if toggling["active"]:
            # A Turn ON/OFF is still restarting Steam: finish that first, then
            # quit (killing it half-way could leave Steam closed or hooked).
            closing["after_toggle"] = True
            root.deiconify()
            return
        closing["started"] = True
        if not panel.hook_on():
            finish_quit()
            return
        root.deiconify()                    # show the shutdown message
        panel.set_busy("Turning off & restarting Steam…")

        def work():
            ok = False
            try:
                ok = setup_steam.disable(restart=True)
            except Exception:
                log.exception("disable on quit failed")
            cmd_q.put(("quit_done", ok))
        threading.Thread(target=work, daemon=True).start()

    def do_toggle():
        if panel._busy or closing["started"] or toggling["active"]:
            return
        turning_on = not panel.hook_on()
        toggling["active"] = True
        panel.set_busy("Setting up & restarting Steam…" if turning_on
                       else "Turning off & restarting Steam…")

        def work():
            ok = False
            try:
                ok = (setup_steam.enable(restart=True) if turning_on
                      else setup_steam.disable(restart=True))
            except Exception:
                log.exception("toggle failed")
            if not ok:
                log.warning("toggle %s did not complete", "on" if turning_on else "off")
            cmd_q.put(("toggle_done", ok, turning_on))
        threading.Thread(target=work, daemon=True).start()

    def on_window_close():
        # X button: tuck into the tray and keep running (if a tray exists);
        # otherwise fully quit.
        if tray["icon"]:
            root.withdraw()
            if not minimized_once["done"]:
                minimized_once["done"] = True
                try:
                    tray["icon"].notify(
                        "Still running here. Right-click → Quit to turn it off.",
                        "Steam Price Compare")
                except Exception:
                    pass
        else:
            really_quit()

    wl_win = {"w": None}

    def open_wishlist():
        if not panel._st_live:
            return
        w = wl_win["w"]
        if w is not None and w.exists():
            w.lift()
            return
        import wishlist_ui
        wl_win["w"] = wishlist_ui.WishlistWindow(root)

    panel = ControlPanel(root, on_toggle=do_toggle, on_close=on_window_close,
                         on_wishlist=open_wishlist)
    popup = Popup(root)

    # The appid the cursor is over in Steam right now (or None). Updated by the
    # watcher thread (atomic dict write), read by the pump on the UI thread.
    hover = {"appid": None}

    # Watcher publishes (enabled, live) state and the live hover appid.
    start_watcher(panel.publish_state,
                  lambda appid: hover.__setitem__("appid", appid))

    tray["icon"] = build_tray(cmd_q, panel)
    panel.has_tray = bool(tray["icon"])
    if tray["icon"]:
        threading.Thread(target=tray["icon"].run, daemon=True).start()

    def tick():
        # Run queued commands on the UI thread, then repaint from cached state.
        try:
            while True:
                cmd = cmd_q.get_nowait()
                if cmd == "show":
                    root.deiconify(); root.lift(); root.focus_force()
                elif cmd == "toggle":
                    do_toggle()
                elif cmd == "quit":
                    really_quit()
                elif isinstance(cmd, tuple) and cmd[0] == "quit_done":
                    if cmd[1]:
                        finish_quit()
                        return
                    # Couldn't turn the hook off: stay open and say so, so the
                    # user isn't left with the port open without knowing.
                    closing["started"] = False
                    panel.clear_busy((
                        "Couldn't restart Steam, so the hook may still be on. "
                        "Close Steam yourself, then Quit again.", False))
                elif isinstance(cmd, tuple) and cmd[0] == "toggle_done":
                    _tag, ok, turning_on = cmd
                    toggling["active"] = False
                    panel.clear_busy(None if ok else ((
                        "Steam couldn't be restarted, so the hook wasn't "
                        "turned on. Try Turn ON again." if turning_on else
                        "Steam couldn't be restarted, so the hook may still "
                        "be on. Close Steam yourself, or try Turn OFF again."),
                        turning_on))
                    if closing["after_toggle"]:
                        closing["after_toggle"] = False
                        really_quit()
        except queue.Empty:
            pass
        except Exception:
            log.exception("tick failed")
        panel.refresh()
        root.after(300, tick)
    root.after(150, tick)

    # `shown`   = appid the popup is currently displaying (or None).
    # `pending` = (appid, since) waiting for the hover to settle before lookup.
    # `off_since` = when the cursor first left all games (for the hide grace).
    # `pos` = where the popup was anchored, so result render doesn't make it jump.
    state = {"shown": None, "pending": None, "off_since": None, "pos": None}

    def pump():
        # Drives the popup purely from the live hover state:
        #   * cursor over a game        -> show it (and keep it up)
        #   * cursor rests on it        -> look the price up (dwell debounce, so
        #                                  sweeping across a grid costs nothing)
        #   * cursor over the popup     -> keep it up (so editions stay clickable)
        #   * cursor off both (briefly) -> hide after the grace period
        # Wrapped so a bad render can never stop the loop (reschedule in finally).
        try:
            cur = hover["appid"]
            now = time.time()

            if cur is not None:
                state["off_since"] = None
                if cur != state["shown"]:
                    state["shown"] = cur
                    state["pending"] = (cur, now)
                    x, y = root.winfo_pointerxy()
                    state["pos"] = (x, y)
                    popup.show_loading(cur, x, y)
            elif state["shown"] is not None:
                # not over a game; keep it while the cursor is on the popup
                if popup.cursor_over():
                    state["off_since"] = None
                else:
                    if state["off_since"] is None:
                        state["off_since"] = now
                    elif (now - state["off_since"]) * 1000 >= config.POPUP_HIDE_GRACE_MS:
                        popup.hide()
                        state["shown"] = None
                        state["pending"] = None
                        state["off_since"] = None

            pend = state["pending"]
            if pend and pend[0] == state["shown"] \
                    and (now - pend[1]) * 1000 >= config.HOVER_DWELL_MS \
                    and (cur == pend[0] or popup.cursor_over()):
                worker_q.put(pend[0])
                state["pending"] = None

            # render any finished comparisons (only if still the current one)
            try:
                while True:
                    rid, res = result_q.get_nowait()
                    if rid == state["shown"]:
                        x, y = state["pos"] or root.winfo_pointerxy()
                        popup.show_result(res, x, y)
            except queue.Empty:
                pass
        except Exception:
            log.exception("popup update failed")
        finally:
            root.after(50, pump)

    root.after(50, pump)
    root.mainloop()

    # Safety net: if mainloop ended some other way (window destroyed), still
    # make sure debugging gets turned off -- synchronously, there's no UI left.
    if not closing["finished"]:
        try:
            if panel.hook_on():
                setup_steam.disable(restart=True)
        except Exception:
            log.exception("disable on exit failed")
    try:
        root.destroy()
    except Exception:
        pass


def cli_disable():
    """`Steam Price Compare.exe --disable`: turn the hook off without the UI.
    Used by 'Disable Steam hover.bat' after a force-kill (no Python needed)."""
    log.info("--disable from command line")
    try:
        ok = setup_steam.disable(restart=True)
    except Exception:
        log.exception("--disable failed")
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    if "--disable" in sys.argv[1:]:
        setup_log()
        sys.exit(cli_disable())
    setup_log()
    main()
