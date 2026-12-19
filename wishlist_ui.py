"""
wishlist_ui.py  -  the wishlist table window: a Steam-style dark list.

Each row: capsule image, name, release date, reviews, top-seller rank, Steam
price + discount, Instant-Gaming price, saving, date added, and two link icons
(Steam page / Instant-Gaming page).

Sorting is a chain of up to 3 levels shown as numbered chips: click a column to
sort by it, click more columns to sub-sort within it, click a sorted column again
to reverse it.  With 2+ levels, rows are grouped under headings of the first
level ("Overwhelmingly Positive", "Released 2024", ...).

All Tk work happens on the main thread; loading, image downloads and
Instant-Gaming lookups run in background threads that only post messages to
this window's own queue, drained every 100 ms.
"""

import io
import time
import queue
import bisect
import threading
import webbrowser
import urllib.parse
import tkinter as tk
from tkinter import ttk, font as tkfont

import config
import wishlist
from price_engine import currency_symbol, IG_CURRENCY
from applog import log

try:
    from PIL import Image, ImageTk          # bundled (pystray needs it)
except Exception:                           # still works, just without images
    Image = ImageTk = None

# --- palette (matches Steam's dark store) ------------------------------------
BG, PANEL, ROW, ROW_ALT, HOVER = "#0e141b", "#16202d", "#131c27", "#17212d", "#22324a"
TEXT, DIM, FAINT, ACCENT, AMBER = "#e6edf3", "#8f9ba8", "#5d6b7a", "#66c0f4", "#d6a243"
GREEN, GREEN_BG, RED, RED_BG = "#8be28b", "#1f3d27", "#ff9b85", "#432420"
DISC_BG, DISC_FG = "#4c6b22", "#beee11"
REVIEW_COLORS = {9: ACCENT, 8: ACCENT, 7: ACCENT, 6: ACCENT, 5: "#b9a074"}
REVIEW_BAD = "#e0876a"
ICON_STEAM = ("#1b2838", ACCENT, "S")       # background, text colour, glyph
ICON_IG = ("#ff5400", "#ffffff", "IG")
ICON_IG_OFF = ("#2a3442", "#8f9ba8", "IG")

ROW_H, GROUP_H, THUMB_W, THUMB_H = 48, 30, 92, 35
MAX_LEVELS = 3
DEFAULT_CHAIN = [["dateadded", False]]

# id, heading, width (None = takes the remaining space), anchor, sort key
COLS = [
    ("thumb", "", 104, "w", None),
    ("name", "Game", None, "w", "name"),
    ("release", "Released", 92, "e", "releasedate"),
    ("reviews", "Reviews", 160, "w", "reviews"),
    ("top", "Top seller", 78, "e", "topsellers"),
    ("steam", "Steam", 88, "e", "price"),
    ("disc", "Discount", 74, "center", "discount"),
    ("ig", "Instant-Gaming", 124, "e", "ig"),
    ("saving", "Saving", 100, "center", "saving"),
    ("added", "Added", 90, "e", "dateadded"),
    ("links", "Open", 78, "center", None),
]
NAME_MIN = 200
LEVEL_MARKS = "①②③"
HINT = ("Click a column to sort  ·  click more columns to sort within it  ·  "
        "click a sorted column again to reverse")


def _rounded(c, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


def _date(ts):
    return time.strftime("%d %b %Y", time.localtime(ts)) if ts else ""


class WishlistWindow:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.cache = wishlist.IgCache()
        self.wl, self.det = None, {}
        self.ig, self.ig_state = {}, {}       # appid -> ig dict/None, "ok"/"failed"
        self.thumbs = {}                      # appid -> PhotoImage
        self.chain = [list(l) for l in DEFAULT_CHAIN]
        self.chain_is_default = True
        self.order, self.headings = [], {}
        self.row_pos = {}                     # appid -> (y, index)
        self._row_ys, self._row_ids = [], []  # for hover hit-testing
        self._bg = {}                         # appid -> background rect id
        self._hover = None
        self.filler = None
        self._after = self._resize_after = self._filter_after = None
        self._width = 0

        w = self.win = tk.Toplevel(root)
        w.title("Wishlist — Steam vs Instant-Gaming")
        w.configure(bg=BG)
        w.geometry("1360x760")
        w.minsize(1240, 420)
        w.protocol("WM_DELETE_WINDOW", self.close)
        self._fonts()
        self._ttk_style()
        self._build()
        self._poll()
        self.load()

    # ------------------------------------------------------------------ look
    def _fonts(self):
        f = lambda size, weight="normal", **kw: tkfont.Font(
            root=self.win, family="Segoe UI", size=size, weight=weight, **kw)
        self.f_title = f(14, "bold")
        self.f_name = f(10, "bold")
        self.f_text = f(9)
        self.f_bold = f(10, "bold")
        self.f_small = f(8)
        self.f_strike = f(8, overstrike=True)
        self.f_head = f(9, "bold")
        self.f_group = f(10, "bold")
        self.f_icon = f(8, "bold")

    def _ttk_style(self):
        s = ttk.Style(self.win)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure("W.Vertical.TScrollbar", background=PANEL, troughcolor=BG,
                    bordercolor=BG, arrowcolor=DIM, lightcolor=PANEL, darkcolor=PANEL)
        s.configure("W.Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL,
                    bordercolor=BG, lightcolor=ACCENT, darkcolor=ACCENT, thickness=4)

    def _button(self, parent, text, cmd, primary=False):
        b = tk.Button(parent, text=text, command=cmd, relief="flat", bd=0,
                      cursor="hand2", padx=14, pady=5, font=self.f_text,
                      bg=ACCENT if primary else PANEL,
                      fg="#0b1117" if primary else TEXT,
                      activebackground="#8fd3ff" if primary else HOVER,
                      activeforeground="#0b1117" if primary else TEXT,
                      disabledforeground=FAINT)
        return b

    def _build(self):
        w = self.win
        top = tk.Frame(w, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 4))
        tk.Label(top, text="Your wishlist", bg=BG, fg=TEXT,
                 font=self.f_title).pack(side="left")
        self.count = tk.Label(top, text="", bg=BG, fg=DIM, font=self.f_text)
        self.count.pack(side="left", padx=(10, 0), pady=(5, 0))
        self.refresh_btn = self._button(top, "⟳  Refresh", self.load)
        self.refresh_btn.pack(side="right")
        self.fetch_btn = self._button(top, "Fetch Instant-Gaming prices", self.fetch_ig,
                                      primary=True)
        self.fetch_btn.pack(side="right", padx=(0, 8))

        # search box with a placeholder
        sb = tk.Frame(top, bg=PANEL)
        sb.pack(side="right", padx=(0, 16))
        self.search_var = tk.StringVar()
        self.search = tk.Entry(sb, textvariable=self.search_var, bg=PANEL, fg=TEXT,
                               insertbackground=TEXT, relief="flat", width=26,
                               font=self.f_text)
        self.search.pack(side="left", ipady=5, padx=10)
        self._placeholder(True)
        self.search.bind("<FocusIn>", lambda e: self._placeholder(False))
        self.search.bind("<FocusOut>", lambda e: self._placeholder(not self.search_var.get()))
        self.search_var.trace_add("write", lambda *a: self._on_filter())

        # sort bar: "Sort by [combo]   (1) Reviews ▼ ×  (2) IG ▲ ×   Reset"
        bar = tk.Frame(w, bg=BG)
        bar.pack(fill="x", padx=16, pady=(6, 6))
        tk.Label(bar, text="Sort by", bg=BG, fg=DIM, font=self.f_text).pack(side="left")
        self.sort_var = tk.StringVar()
        self.sort_btn = tk.Menubutton(bar, textvariable=self.sort_var, bg=PANEL, fg=TEXT,
                                      activebackground=HOVER, activeforeground=TEXT,
                                      relief="flat", bd=0, padx=12, pady=4, width=14,
                                      anchor="w", cursor="hand2", font=self.f_text,
                                      indicatoron=False)
        self.sort_menu = tk.Menu(self.sort_btn, tearoff=False, bg=PANEL, fg=TEXT,
                                 activebackground=HOVER, activeforeground=TEXT,
                                 bd=0, font=self.f_text)
        self.sort_btn.config(menu=self.sort_menu)
        self.sort_btn.pack(side="left", padx=(8, 12))
        self._fill_sort_menu([k for k, _l in wishlist.SORTS])
        self.chips = tk.Frame(bar, bg=BG)
        self.chips.pack(side="left")
        self.hint = tk.Label(bar, text=HINT, bg=BG, fg=FAINT, font=self.f_small)
        self.hint.pack(side="right")

        self.progress = ttk.Progressbar(w, style="W.Horizontal.TProgressbar",
                                        mode="determinate")
        # table: fixed header canvas + scrolling body canvas
        table = self.table = tk.Frame(w, bg=BG)
        table.pack(fill="both", expand=True, padx=16)
        self.head = tk.Canvas(table, height=32, bg=PANEL, highlightthickness=0, bd=0)
        self.head.pack(fill="x")
        inner = tk.Frame(table, bg=BG)
        inner.pack(fill="both", expand=True)
        self.body = tk.Canvas(inner, bg=BG, highlightthickness=0, bd=0)
        self.scroll = ttk.Scrollbar(inner, orient="vertical", command=self.body.yview,
                                    style="W.Vertical.TScrollbar")
        self.body.configure(yscrollcommand=self.scroll.set)
        self.body.pack(side="left", fill="both", expand=True)
        self.scroll.pack(side="right", fill="y")

        self.status = tk.Label(w, text="", bg=BG, fg=DIM, anchor="w", font=self.f_text)
        self.status.pack(fill="x", padx=16, pady=(8, 12))

        b = self.body
        b.bind("<Configure>", self._on_resize)
        b.bind("<Motion>", self._on_motion)
        b.bind("<Button-1>", self._on_click)
        b.tag_bind("link", "<Enter>", lambda e: (b.config(cursor="hand2"), self._link_tip()))
        b.tag_bind("link", "<Leave>", lambda e: self.win.after(30, self._link_left))
        b.bind("<Double-1>", self._on_double)
        b.bind("<Enter>", lambda e: b.bind_all("<MouseWheel>", self._on_wheel))
        b.bind("<Leave>", lambda e: (b.unbind_all("<MouseWheel>"), self._set_hover(None)), add="+")
        self.head.bind("<Button-1>", self._on_head_click)
        self.head.bind("<Motion>", self._on_head_motion)
        self._render_chips()

    def _placeholder(self, show):
        if show and not self.search_var.get():
            self.search.config(fg=FAINT)
            self.search.insert(0, "Filter by name")
            self._ph = True
        elif not show and getattr(self, "_ph", False):
            self._ph = False
            self.search.delete(0, "end")
            self.search.config(fg=TEXT)

    # -------------------------------------------------------------- lifecycle
    def lift(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()

    def exists(self):
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def close(self):
        self.stop_evt.set()
        for a in (self._after, self._resize_after, self._filter_after):
            if a:
                try:
                    self.win.after_cancel(a)
                except tk.TclError:
                    pass
        try:
            self.body.unbind_all("<MouseWheel>")
            self.win.destroy()
        except tk.TclError:
            pass

    def _poll(self):
        try:
            for _ in range(200):
                self._handle(self.q.get_nowait())
        except queue.Empty:
            pass
        except Exception:
            log.exception("wishlist window update failed")
        if self.exists():
            self._after = self.win.after(100, self._poll)

    # ---------------------------------------------------------------- loading
    def load(self):
        self.stop_evt.set()
        self.stop_evt = threading.Event()
        self.filler = None
        self.refresh_btn.config(state="disabled")
        self.fetch_btn.config(state="disabled")
        self.progress.pack_forget()
        self._status("Reading your wishlist from Steam…")
        stop = self.stop_evt

        def work():
            try:
                wl = wishlist.fetch_wishlist()
                det = wishlist.fetch_details(wl["items"], wl["country"])
                if not stop.is_set():
                    self.q.put(("loaded", wl, det))
            except wishlist.WishlistError as e:
                self.q.put(("error", str(e)))
            except Exception as e:
                log.exception("wishlist load failed")
                self.q.put(("error", f"Couldn't load the wishlist ({type(e).__name__}). "
                                     "Try Refresh."))
        threading.Thread(target=work, daemon=True).start()

    def _load_thumbs(self):
        if Image is None:
            return
        todo = [(a, self.det[a].get("thumb")) for a in self.order
                if a not in self.thumbs and self.det.get(a, {}).get("thumb")]
        todo += [(a, self.det[a].get("thumb")) for a in self.det
                 if a not in self.thumbs and a not in self.order and self.det[a].get("thumb")]
        if not todo:
            return
        jobs, stop, lock = list(todo), self.stop_evt, threading.Lock()

        def work():
            while not stop.is_set():
                with lock:
                    if not jobs:
                        return
                    a, url = jobs.pop(0)
                try:
                    self.q.put(("thumb", a, wishlist.fetch_image(url)))
                except Exception:
                    pass                                    # keep the placeholder
        for _ in range(3):
            threading.Thread(target=work, daemon=True).start()

    def fetch_ig(self):
        if not self.wl or (self.filler and self.filler.is_alive()):
            return
        jobs = [(a, self.det[a]["name"], self.det[a]["is_dlc"]) for a in self.order
                if a in self.det and self.ig_state.get(a) != "ok"]
        jobs += [(a, self.det[a]["name"], self.det[a]["is_dlc"]) for a in self.det
                 if a not in self.order and self.ig_state.get(a) != "ok"]
        if not jobs:
            self._status("All Instant-Gaming prices are up to date.")
            return
        self._ig_total, self._ig_done = len(jobs), 0
        self.fetch_btn.config(state="disabled", text="Fetching…")
        self.progress.config(maximum=len(jobs), value=0)
        self.progress.pack(fill="x", padx=16, pady=(0, 6), before=self.table)
        mins = max(1, round(len(jobs) * (config.IG_BATCH_SPACING_S + 0.6) / 60))
        self._status(f"Looking up {len(jobs)} games on Instant-Gaming, one at a time "
                     f"(about {mins} min). You can sort and browse meanwhile.")
        self.filler = wishlist.IgFiller(jobs, self.cache, self.q, self.stop_evt)
        self.filler.start()

    # --------------------------------------------- messages from background
    def _handle(self, msg):
        kind = msg[0]
        if kind == "loaded":
            _k, wl, det = msg
            self.wl, self.det = wl, det
            self.ig, self.ig_state = {}, {}
            for a in wl["items"]:                    # cached IG prices show at once
                fresh, ig = self.cache.get(a)
                if fresh:
                    self.ig[a], self.ig_state[a] = ig, "ok"
            self._fill_sort_menu([k for k, _l in wishlist.SORTS if k not in wl["failed"]])
            self.chain = [l for l in self.chain if l[0] not in wl["failed"]] \
                or [list(l) for l in DEFAULT_CHAIN]
            self.refresh_btn.config(state="normal")
            self.fetch_btn.config(state="normal", text="Fetch Instant-Gaming prices")
            self._resort()
            self._load_thumbs()
            self._summary()
        elif kind == "error":
            self.refresh_btn.config(state="normal")
            self._status(msg[1], AMBER)
        elif kind == "thumb":
            _k, a, data = msg
            try:
                img = Image.open(io.BytesIO(data)).convert("RGB").resize(
                    (THUMB_W, THUMB_H), Image.LANCZOS)
                self.thumbs[a] = ImageTk.PhotoImage(img, master=self.win)
                self._redraw_row(a)
            except Exception:
                pass
        elif kind == "ig":
            _k, a, ig = msg
            self.ig[a], self.ig_state[a] = ig, "ok"
            self._ig_done = getattr(self, "_ig_done", 0) + 1
            self.progress.config(value=self._ig_done)
            self._redraw_row(a)                      # in place: rows don't jump
            self._status(f"Instant-Gaming prices: {self._ig_done} of {self._ig_total} "
                         "looked up…")
        elif kind == "ig_failed":
            self.ig_state[msg[1]] = "failed"
            self._ig_done = getattr(self, "_ig_done", 0) + 1
            self.progress.config(value=self._ig_done)
            self._redraw_row(msg[1])
        elif kind == "ig_done":
            _k, _n, blocked = msg
            self.progress.pack_forget()
            self.fetch_btn.config(state="normal", text="Fetch Instant-Gaming prices")
            if any(k in ("ig", "saving") for k, _f in self.chain):
                self._resort()                       # now the IG values are complete
            if blocked:
                self._status("Instant-Gaming stopped answering, so the lookup paused. "
                             "Press Fetch again later; prices found so far are kept.", AMBER)
            else:
                self._summary()

    def _status(self, text, color=DIM):
        if getattr(self, "_tip_saved", None) is not None:   # a link tip is showing
            self._tip_saved = (text, color)
        else:
            self.status.config(text=text, fg=color)

    def _summary(self):
        wl = self.wl
        if not wl:
            return
        n = len(wl["items"])
        have = sum(1 for a in wl["items"] if self.ig_state.get(a) == "ok")
        cheaper = sum(1 for a in wl["items"] if (self._saving(a) or 0) > 0.009)
        bits = [f"Instant-Gaming prices for {have} of {n}" +
                ("" if have == n else " — press Fetch for the rest")]
        if have:
            bits.append(f"{cheaper} cheaper on Instant-Gaming")
        if wl["failed"]:
            bits.append("Steam didn't return: " +
                        ", ".join(l for k, l in wishlist.SORTS if k in wl["failed"]))
        if wl["changed"]:
            bits.append("your wishlist changed while loading — press Refresh")
        self._status("   ·   ".join(bits), AMBER if (wl["failed"] or wl["changed"]) else DIM)

    # ------------------------------------------------------------------ data
    def _saving(self, a):
        """Steam price minus IG price, only for like-for-like comparisons."""
        d, g = self.det.get(a) or {}, self.ig.get(a)
        if not g or not g.get("available") or not g.get("is_steam"):
            return None
        if d.get("price") is None or d.get("currency") != IG_CURRENCY:
            return None
        return round(d["price"] - g["price"], 2)

    def _ig_price(self, a):
        g = self.ig.get(a)
        return g["price"] if g and g.get("available") and g.get("price") is not None else None

    def _specs(self):
        return wishlist.sort_specs(self.det, self.wl["ranks"], self._ig_price,
                                   self._saving, lambda a: self.wl["items"].get(a))

    def _filter_text(self):
        t = "" if getattr(self, "_ph", False) else self.search_var.get()
        return t.strip().casefold()

    # --------------------------------------------------------------- sorting
    def _resort(self):
        if not self.wl:
            return
        specs = self._specs()
        ids = [a for a in self.wl["items"] if a in self.det]
        f = self._filter_text()
        if f:
            ids = [a for a in ids if f in self.det[a]["name"].casefold()]
        self.order = wishlist.sort_ids(ids, self.chain, specs)
        self.headings = wishlist.group_headings(self.order, self.chain, specs)
        self.count.config(text=(f"{len(self.order)} of {len(self.wl['items'])} games"
                                if f else f"{len(self.wl['items'])} games"))
        self._render_chips()
        self._draw_header()
        self._redraw()
        self.body.yview_moveto(0)

    def _level_desc(self, i):
        """Is level i of the chain shown descending (for the arrow)?"""
        key, flipped = self.chain[i]
        sp = wishlist.sort_specs({}, {}, lambda a: None, lambda a: None,
                                 lambda a: None)[key]
        last = i == len(self.chain) - 1
        return (sp.fine_desc if last else sp.group_desc) != flipped

    def _click_sort(self, key):
        """Column click: replace the default sort, add a sub-sort, or reverse."""
        if not self.wl or key in self.wl["failed"]:
            return
        keys = [k for k, _f in self.chain]
        if key in keys:
            lvl = self.chain[keys.index(key)]
            lvl[1] = not lvl[1]
        elif self.chain_is_default:
            self.chain = [[key, False]]
        elif len(self.chain) >= MAX_LEVELS:
            self.chain[-1] = [key, False]
        else:
            self.chain.append([key, False])
        self.chain_is_default = False
        self._resort()

    def _fill_sort_menu(self, keys):
        self.sort_menu.delete(0, "end")
        for k, label in wishlist.SORTS:
            if k in keys:
                self.sort_menu.add_command(label=label, command=lambda k=k: self._pick_sort(k))

    def _pick_sort(self, key):
        """'Sort by' menu: start a fresh sort on this column."""
        if not self.wl or key in self.wl["failed"]:
            return
        self.chain, self.chain_is_default = [[key, False]], False
        self._resort()

    def _remove_level(self, i):
        del self.chain[i]
        if not self.chain:
            self.chain, self.chain_is_default = [list(l) for l in DEFAULT_CHAIN], True
        self._resort()

    def _reset_sort(self):
        self.chain, self.chain_is_default = [list(l) for l in DEFAULT_CHAIN], True
        self._resort()

    def _render_chips(self):
        for c in self.chips.winfo_children():
            c.destroy()
        self.sort_var.set(wishlist.SORT_LABELS.get(self.chain[0][0], "") + "  ▾")
        for i, (key, _f) in enumerate(self.chain):
            if i:
                tk.Label(self.chips, text="›", bg=BG, fg=FAINT,
                         font=self.f_bold).pack(side="left", padx=4)
            chip = tk.Frame(self.chips, bg=PANEL)
            chip.pack(side="left")
            arrow = "▼" if self._level_desc(i) else "▲"
            num = f"{LEVEL_MARKS[i]}  " if len(self.chain) > 1 else ""
            lab = tk.Label(chip, text=f"{num}{wishlist.SORT_LABELS[key]}  {arrow}",
                           bg=PANEL, fg=ACCENT if i == 0 else TEXT, font=self.f_text,
                           cursor="hand2", padx=8, pady=3)
            lab.pack(side="left")
            lab.bind("<Button-1>", lambda e, k=key: self._click_sort(k))
            if not self.chain_is_default:
                x = tk.Label(chip, text="✕", bg=PANEL, fg=DIM, font=self.f_small,
                             cursor="hand2", padx=6)
                x.pack(side="left")
                x.bind("<Button-1>", lambda e, j=i: self._remove_level(j))
        if not self.chain_is_default:
            r = tk.Label(self.chips, text="Reset", bg=BG, fg=DIM, font=self.f_small,
                         cursor="hand2", padx=10)
            r.pack(side="left")
            r.bind("<Button-1>", lambda e: self._reset_sort())

    # --------------------------------------------------------------- layout
    def _columns(self):
        """[(id, x_left, width, anchor, sort key)] for the current width."""
        width = max(self._width, 900)
        fixed = sum(c[2] for c in COLS if c[2])
        name_w = max(NAME_MIN, width - fixed)
        out, x = [], 0
        for cid, _h, w, anchor, key in COLS:
            w = w or name_w
            out.append((cid, x, w, anchor, key))
            x += w
        return out

    @staticmethod
    def _anchor_x(x, w, anchor, pad=10):
        return {"w": x + pad, "e": x + w - pad, "center": x + w / 2}[anchor]

    def _fit(self, text, font, width):
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    def _draw_header(self):
        h = self.head
        h.delete("all")
        sorted_at = {k: i for i, (k, _f) in enumerate(self.chain)}
        for cid, x, w, anchor, key in self._columns():
            head = next(c[1] for c in COLS if c[0] == cid)
            if not head:
                continue
            color = DIM
            if key in sorted_at:
                i = sorted_at[key]
                arrow = "▼" if self._level_desc(i) else "▲"
                num = f"{LEVEL_MARKS[i]} " if len(self.chain) > 1 else ""
                head = f"{num}{head} {arrow}"
                color = ACCENT
            tags = ("head", f"sort:{key}") if key else ("head",)
            h.create_text(self._anchor_x(x, w, anchor), 16, text=head, fill=color,
                          font=self.f_head, anchor={"w": "w", "e": "e", "center": "center"}[anchor],
                          tags=tags)
            if key:  # whole cell clickable
                h.create_rectangle(x, 0, x + w, 32, outline="", fill="",
                                   tags=("head", f"sort:{key}"))

    def _on_head_click(self, e):
        for item in self.head.find_overlapping(e.x, e.y, e.x, e.y):
            for t in self.head.gettags(item):
                if t.startswith("sort:"):
                    self._click_sort(t[5:])
                    return

    def _on_head_motion(self, e):
        over = any(t.startswith("sort:") for i in self.head.find_overlapping(e.x, e.y, e.x, e.y)
                   for t in self.head.gettags(i))
        self.head.config(cursor="hand2" if over else "")

    # ------------------------------------------------------------------ rows
    def _redraw(self):
        c = self.body
        c.delete("all")
        self.row_pos, self._bg, self._hover = {}, {}, None
        self._row_ys, self._row_ids = [], []
        width = max(self._width, 900)
        y = 0
        counts = self._group_counts()
        for i, a in enumerate(self.order):
            if i in self.headings:
                c.create_rectangle(0, y, width, y + GROUP_H, fill=BG, outline="")
                c.create_text(12, y + GROUP_H / 2 + 2, text=self.headings[i], fill=ACCENT,
                              font=self.f_group, anchor="w")
                c.create_text(12 + self.f_group.measure(self.headings[i]) + 10,
                              y + GROUP_H / 2 + 2, text=f"{counts[i]}", fill=FAINT,
                              font=self.f_small, anchor="w")
                c.create_line(0, y + GROUP_H - 1, width, y + GROUP_H - 1, fill=PANEL)
                y += GROUP_H
            self.row_pos[a] = (y, i)
            self._row_ys.append(y)
            self._row_ids.append(a)
            self._draw_row(a, y, i)
            y += ROW_H
        if not self.order:
            c.create_text(width / 2, 60, fill=DIM, font=self.f_text,
                          text="No games match." if self._filter_text() else "")
        c.configure(scrollregion=(0, 0, width, max(y + 8, 1)))

    def _group_counts(self):
        idx = sorted(self.headings)
        out = {}
        for j, i in enumerate(idx):
            nxt = idx[j + 1] if j + 1 < len(idx) else len(self.order)
            out[i] = nxt - i
        return out

    def _redraw_row(self, a):
        if a not in self.row_pos:
            return
        y, i = self.row_pos[a]
        self.body.delete(f"r{a}")
        self._draw_row(a, y, i)
        if self._hover == a:
            self.body.itemconfig(self._bg[a], fill=HOVER)

    def _draw_row(self, a, y, i):
        c, d = self.body, self.det.get(a) or {}
        tag = f"r{a}"
        kw = {"tags": (tag,)}
        cols = {cid: (x, w, anchor) for cid, x, w, anchor, _k in self._columns()}
        width = max(self._width, 900)
        mid = y + ROW_H / 2
        self._bg[a] = c.create_rectangle(0, y, width, y + ROW_H - 1, outline="",
                                         fill=ROW_ALT if i % 2 else ROW, **kw)
        sv = self._saving(a)
        if sv is not None and sv > 0.009:                 # cheaper on IG: green edge
            c.create_rectangle(0, y, 3, y + ROW_H - 1, fill=GREEN, outline="", **kw)

        # image
        x, w, _ = cols["thumb"]
        if a in self.thumbs:
            c.create_image(x + 10, mid, image=self.thumbs[a], anchor="w", **kw)
        else:
            c.create_rectangle(x + 10, mid - THUMB_H / 2, x + 10 + THUMB_W, mid + THUMB_H / 2,
                               fill=PANEL, outline="", **kw)

        # name (+ a small second line for DLC / coming soon / software)
        x, w, _ = cols["name"]
        name = self._fit(d.get("name") or f"App {a}", self.f_name, w - 14)
        sub = []
        if d.get("is_dlc"):
            sub.append("DLC")
        if d.get("unreleased"):
            sub.append("Coming soon")
        g = self.ig.get(a)
        if sub:
            c.create_text(x + 6, mid - 8, text=name, fill=TEXT, font=self.f_name, anchor="w", **kw)
            c.create_text(x + 6, mid + 10, text=self._fit("  ·  ".join(sub), self.f_small, w - 14),
                          fill=AMBER if d.get("unreleased") else DIM, font=self.f_small,
                          anchor="w", **kw)
        else:
            c.create_text(x + 6, mid, text=name, fill=TEXT, font=self.f_name, anchor="w", **kw)

        # released
        x, w, an = cols["release"]
        rel = d.get("release")
        if d.get("unreleased"):
            txt, col = (_date(rel) if rel else "Coming soon"), AMBER
        else:
            txt, col = (_date(rel) or "—"), DIM
        c.create_text(self._anchor_x(x, w, an), mid, text=txt, fill=col,
                      font=self.f_text, anchor="e", **kw)

        # reviews: coloured label + percentage
        x, w, _ = cols["reviews"]
        if d.get("review_pct") is None:
            c.create_text(x + 10, mid, text="No reviews yet", fill=FAINT, font=self.f_text,
                          anchor="w", **kw)
        else:
            col = REVIEW_COLORS.get(d.get("review_score"), REVIEW_BAD)
            label = d.get("review_label") or ""
            c.create_text(x + 10, mid - 7, text=label, fill=col, font=self.f_text,
                          anchor="w", **kw)
            c.create_text(x + 10, mid + 9, text=f"{d['review_pct']}% of "
                          f"{d.get('review_count', 0):,} reviews", fill=FAINT,
                          font=self.f_small, anchor="w", **kw)

        # top seller rank (within the wishlist)
        x, w, an = cols["top"]
        r = self.wl["ranks"].get("topsellers", {}).get(a)
        c.create_text(self._anchor_x(x, w, an), mid, text=f"#{r + 1}" if r is not None else "",
                      fill=DIM, font=self.f_text, anchor="e", **kw)

        # steam price (+ original price struck through when discounted)
        x, w, an = cols["steam"]
        cur = currency_symbol(d.get("currency"))
        ex = self._anchor_x(x, w, an)
        if d.get("free"):
            c.create_text(ex, mid, text="Free", fill=ACCENT, font=self.f_bold, anchor="e", **kw)
        elif d.get("price") is None:
            c.create_text(ex, mid, text="Not on sale", fill=FAINT, font=self.f_text,
                          anchor="e", **kw)
        elif d.get("discount"):
            c.create_text(ex, mid - 7, text=f"{d['price']:.2f}{cur}", fill=TEXT,
                          font=self.f_bold, anchor="e", **kw)
            c.create_text(ex, mid + 10, text=f"{d['list']:.2f}{cur}", fill=FAINT,
                          font=self.f_strike, anchor="e", **kw)
        else:
            c.create_text(ex, mid, text=f"{d['price']:.2f}{cur}", fill=TEXT,
                          font=self.f_bold, anchor="e", **kw)

        # discount badge (Steam green)
        x, w, an = cols["disc"]
        if d.get("discount"):
            t = f"-{d['discount']}%"
            bw = self.f_bold.measure(t) + 14
            cx = x + w / 2
            c.create_rectangle(cx - bw / 2, mid - 11, cx + bw / 2, mid + 11, fill=DISC_BG,
                               outline="", **kw)
            c.create_text(cx, mid, text=t, fill=DISC_FG, font=self.f_bold, **kw)

        # instant-gaming price / state
        x, w, an = cols["ig"]
        ex = self._anchor_x(x, w, an)
        state = self.ig_state.get(a)
        isym = currency_symbol(IG_CURRENCY)
        if state is None:
            c.create_text(ex, mid, text="not checked", fill=FAINT, font=self.f_small,
                          anchor="e", **kw)
        elif state == "failed":
            c.create_text(ex, mid, text="couldn't check", fill=RED, font=self.f_small,
                          anchor="e", **kw)
        elif g is None:
            c.create_text(ex, mid, text="not on Instant-Gaming", fill=FAINT,
                          font=self.f_small, anchor="e", **kw)
        elif not g.get("available"):
            c.create_text(ex, mid, text="out of stock", fill=AMBER, font=self.f_small,
                          anchor="e", **kw)
        else:
            best = sv is not None and sv > 0.009
            note = []
            if not g.get("is_steam"):
                note.append(f"{g.get('platform')} key")
            if note:
                c.create_text(ex, mid - 7, text=f"{g['price']:.2f}{isym}",
                              fill=GREEN if best else TEXT, font=self.f_bold, anchor="e", **kw)
                c.create_text(ex, mid + 10, text=" · ".join(note), fill=AMBER,
                              font=self.f_small, anchor="e", **kw)
            else:
                c.create_text(ex, mid, text=f"{g['price']:.2f}{isym}",
                              fill=GREEN if best else TEXT, font=self.f_bold, anchor="e", **kw)

        # saving pill
        x, w, _ = cols["saving"]
        if sv is not None and abs(sv) >= 0.01:
            t = f"Save {sv:.2f}{isym}" if sv > 0 else f"{-sv:.2f}{isym} more"
            fg, bg = (GREEN, GREEN_BG) if sv > 0 else (RED, RED_BG)
            bw = self.f_text.measure(t) + 16
            cx = x + w / 2
            _rounded(c, cx - bw / 2, mid - 11, cx + bw / 2, mid + 11, 10, fill=bg,
                     outline="", **kw)
            c.create_text(cx, mid, text=t, fill=fg, font=self.f_text, **kw)
        elif sv is not None:
            c.create_text(x + w / 2, mid, text="same price", fill=DIM, font=self.f_small, **kw)

        # date added
        x, w, an = cols["added"]
        c.create_text(self._anchor_x(x, w, an), mid, text=_date(self.wl["items"].get(a)),
                      fill=DIM, font=self.f_text, anchor="e", **kw)

        # link icons: Steam page, Instant-Gaming page
        x, w, _ = cols["links"]
        has_ig = bool(g and g.get("url"))
        for j, (spec, kind, tip) in enumerate((
                (ICON_STEAM, "steam", "Open on Steam"),
                (ICON_IG if has_ig else ICON_IG_OFF, "ig",
                 "Open on Instant-Gaming" if has_ig else "Search Instant-Gaming"))):
            bx = x + 10 + j * 32
            bg, fg, glyph = spec
            ltag = (tag, "link", f"{kind}:{a}")
            _rounded(c, bx, mid - 11, bx + 26, mid + 11, 6, fill=bg,
                     outline=ACCENT if kind == "steam" else "", width=1, tags=ltag)
            c.create_text(bx + 13, mid, text=glyph, fill=fg, font=self.f_icon, tags=ltag)

    # ------------------------------------------------------------- events
    def _on_resize(self, e):
        if abs(e.width - self._width) < 2:
            return
        self._width = e.width
        if self._resize_after:
            self.win.after_cancel(self._resize_after)
        self._resize_after = self.win.after(60, self._after_resize)

    def _after_resize(self):
        self._resize_after = None
        self._draw_header()
        if self.wl:
            self._redraw()

    def _on_filter(self):
        if getattr(self, "_ph", False):
            return
        if self._filter_after:
            self.win.after_cancel(self._filter_after)
        self._filter_after = self.win.after(150, self._resort)

    def _on_wheel(self, e):
        self.body.yview_scroll(int(-e.delta / 120) * 3, "units")
        self._on_motion(None)

    def _row_at(self, y):
        i = bisect.bisect_right(self._row_ys, y) - 1
        if 0 <= i < len(self._row_ids) and y < self._row_ys[i] + ROW_H:
            return self._row_ids[i]
        return None

    def _set_hover(self, a):
        if a == self._hover:
            return
        if self._hover in self._bg and self._hover in self.row_pos:
            _y, i = self.row_pos[self._hover]
            self.body.itemconfig(self._bg[self._hover], fill=ROW_ALT if i % 2 else ROW)
        self._hover = a
        if a in self._bg:
            self.body.itemconfig(self._bg[a], fill=HOVER)

    def _on_motion(self, e):
        if e is None:
            px = self.body.winfo_pointery() - self.body.winfo_rooty()
            y = self.body.canvasy(px)
        else:
            y = self.body.canvasy(e.y)
        self._set_hover(self._row_at(y))

    def _link_at_current(self):
        for t in self.body.gettags("current"):
            if t.startswith("steam:") or t.startswith("ig:"):
                kind, a = t.split(":")
                return kind, int(a)
        return None

    def _link_left(self):
        if not self.exists() or self._link_at_current():
            return                                  # moved straight onto another icon
        self.body.config(cursor="")
        self._link_tip(clear=True)

    def _link_tip(self, clear=False):
        """Say what a link icon does in the status line while hovering it."""
        if clear:
            if getattr(self, "_tip_saved", None) is not None:
                self.status.config(text=self._tip_saved[0], fg=self._tip_saved[1])
                self._tip_saved = None
            return
        link = self._link_at_current()
        if not link:
            return
        kind, a = link
        name = (self.det.get(a) or {}).get("name", "")
        if kind == "steam":
            tip = f"Open {name} on Steam"
        elif (self.ig.get(a) or {}).get("url"):
            tip = f"Open {name} on Instant-Gaming"
        else:
            tip = f"Search Instant-Gaming for {name}"
        if getattr(self, "_tip_saved", None) is None:
            self._tip_saved = (self.status.cget("text"), self.status.cget("fg"))
        self.status.config(text=tip, fg=TEXT)

    def _on_click(self, _e):
        link = self._link_at_current()
        if link:
            self._open(*link)

    def _on_double(self, e):
        if self._link_at_current():
            return
        a = self._row_at(self.body.canvasy(e.y))
        if a is not None:
            self._open("ig" if (self.ig.get(a) or {}).get("url") else "steam", a)

    def _open(self, kind, a):
        if kind == "steam":
            webbrowser.open(f"https://store.steampowered.com/app/{a}/")
            return
        g = self.ig.get(a)
        if g and g.get("url"):
            webbrowser.open(g["url"])
        else:
            name = (self.det.get(a) or {}).get("name") or ""
            webbrowser.open("https://www.instant-gaming.com/en/search/?query="
                            + urllib.parse.quote_plus(wishlist.price_engine._search_term(name)))
