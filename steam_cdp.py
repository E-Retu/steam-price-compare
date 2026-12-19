"""
steam_cdp.py
------------
Minimal Chrome-DevTools-Protocol client (standard library only) used to talk to
the Steam desktop client's CEF web UI over its local remote-debugging port.

We use it for exactly one thing: inject a tiny JavaScript "hover hook" into every
Steam page.  That hook watches the mouse and, whenever the cursor is over an
element that links to a store app (".../app/<appid>/..."), it pings our local
beacon server with that appid.  The hook is idempotent, so we can just re-inject
it on a timer to cover newly opened tabs / navigations -- no event plumbing
needed.

Nothing here ever leaves 127.0.0.1.
"""

import os
import json
import socket
import struct
import base64
import urllib.request

import config

CEF_BASE = f"http://127.0.0.1:{config.CEF_PORT}"


# --------------------------------------------------------------------------- #
#  The injected hook (runs inside each Steam page)                            #
# --------------------------------------------------------------------------- #
# Steam's store pages block any network call to localhost (mixed-content / CSP),
# so the page CANNOT push to us.  Instead the hook just records the appid under
# the cursor in a page variable (window.__IG_HOVER = "appid:timestamp"), and we
# pull that value over the CDP connection we already have.  No local server, no
# network access needed from inside the page.
#
# This expression is idempotent: it installs the mouse listeners once, then
# returns the *current* hover state every time we evaluate it.  Running it on a
# timer keeps the hook installed (across navigations) and reads the live state
# in one round-trip.
#
# State is reported as "<appid-or-empty>:<timestamp>". The appid is whatever game
# the cursor is over RIGHT NOW, or empty when it's over no game (or has left the
# window). The timestamp advances whenever that changes (the cursor enters or
# leaves a game, leaves the page, or Steam loses focus), so the Python side can
# tell which Steam page has the latest state (the one with the freshest stamp).
POLL_EXPR = r"""
(function () {
  var VER = 5;   // bump when the hook code below changes, so updates self-heal
  if (window.__igHookVer !== VER) {
    window.__igHookVer = VER;
    window.__IG_CUR = "";
    window.__IG_TS = 0;
    var appidFor = function (t) {
      if (!t || !t.closest) return "";
      var a = t.closest('a[href*="/app/"]');
      if (a) { var m = /\/app\/(\d+)/.exec(a.href || ""); if (m) return m[1]; }
      var d = t.closest('[data-ds-appid]');
      if (d) return (d.getAttribute("data-ds-appid") || "").split(",")[0] || "";
      return "";
    };
    var setCur = function (id) {
      window.__IG_CUR = id || "";
      window.__IG_TS = Date.now();
    };
    document.addEventListener("mouseover", function (e) {
      setCur(appidFor(e.target));
    }, true);
    document.addEventListener("mouseout", function (e) {
      if (!e.relatedTarget) setCur("");   // cursor left the document entirely
    }, true);
    // Alt-tab / minimise without moving the mouse: drop the hover so the
    // popup doesn't linger over other apps.
    window.addEventListener("blur", function () { setCur(""); });
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) setCur("");
    });
  }
  return window.__IG_CUR + ":" + window.__IG_TS;
})();
"""


# --------------------------------------------------------------------------- #
#  Tiny WebSocket client (one request / response per call)                    #
# --------------------------------------------------------------------------- #
def _ws_connect(ws_url, timeout=5):
    assert ws_url.startswith("ws://"), ws_url
    host_port, _, path = ws_url[len("ws://"):].partition("/")
    path = "/" + path
    host, _, port = host_port.partition(":")
    port = int(port or 80)
    sock = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(handshake.encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = sock.recv(4096)
        if not chunk:
            raise IOError("websocket handshake closed early")
        resp += chunk
    if b" 101 " not in resp.split(b"\r\n", 1)[0]:
        raise IOError("websocket upgrade failed")
    return sock


def _ws_send(sock, text):
    payload = text.encode("utf-8")
    header = bytearray([0x81])           # FIN + text frame
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", n)
    mask = os.urandom(4)
    header += mask
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_frame(sock):
    def readn(n):
        buf = b""
        while len(buf) < n:
            c = sock.recv(n - len(buf))
            if not c:
                raise IOError("websocket closed")
            buf += c
        return buf
    b0, b1 = readn(2)
    opcode = b0 & 0x0F
    ln = b1 & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", readn(2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", readn(8))[0]
    if b1 & 0x80:                      # masked (servers normally don't, but be safe)
        mask = readn(4)
        data = readn(ln)
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    else:
        data = readn(ln) if ln else b""
    return opcode, data


class CdpSession:
    """
    One long-lived DevTools connection to a single Steam page.

    Opening a DevTools connection attaches a debugger session to the page's
    renderer, and closing it detaches it again -- both are expensive for Steam
    (they run on its UI threads). So we connect once and reuse the socket for
    every poll; no CDP domains are enabled, so the idle connection costs nothing.
    """

    def __init__(self, ws_url, timeout=4):
        self.ws_url = ws_url
        self.timeout = timeout
        self._sock = _ws_connect(ws_url, timeout=timeout)
        self._sock.settimeout(timeout)
        self._next_id = 0

    def eval_value(self, expression, await_promise=False):
        """
        Run Runtime.evaluate(expression) and return the JS value (None if the
        page threw). With await_promise, waits for an async expression's result.
        Raises IOError/OSError if the connection is broken, so the caller can
        drop this session and reconnect later.
        """
        self._next_id += 1
        msg_id = self._next_id
        _ws_send(self._sock, json.dumps({
            "id": msg_id,
            "method": "Runtime.evaluate",
            "params": {"expression": expression,
                       "returnByValue": True, "awaitPromise": bool(await_promise)},
        }))
        # read frames until our reply id shows up (skip async events / pings)
        for _ in range(40):
            opcode, data = _ws_recv_frame(self._sock)
            if opcode == 0x8:            # close
                raise IOError("websocket closed by Steam")
            if opcode in (0x1, 0x2) and data:
                try:
                    obj = json.loads(data.decode("utf-8", "ignore"))
                except ValueError:
                    continue
                if obj.get("id") == msg_id:
                    if "error" in obj:
                        return None
                    res = obj.get("result", {})
                    if res.get("exceptionDetails"):
                        return None
                    return res.get("result", {}).get("value")
        raise IOError("no reply from Steam page")

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
#  Target discovery                                                           #
# --------------------------------------------------------------------------- #
def list_page_targets(timeout=3):
    """Return Steam CEF page targets that have a debugger websocket."""
    with urllib.request.urlopen(CEF_BASE + "/json", timeout=timeout) as r:
        targets = json.loads(r.read().decode("utf-8", "ignore"))
    out = []
    for t in targets:
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            out.append(t)
    return out


def debugging_available(timeout=2):
    """True if Steam's CEF remote-debugging endpoint is reachable."""
    try:
        with urllib.request.urlopen(CEF_BASE + "/json/version", timeout=timeout):
            return True
    except Exception:
        return False


def store_targets(targets=None):
    """Steam pages showing the Steam store itself (store.steampowered.com)."""
    if targets is None:
        targets = list_page_targets()
    return [t for t in targets
            if (t.get("url") or "").startswith("https://store.steampowered.com/")]


def hoverable_targets(targets=None):
    """
    Page targets worth watching: real web pages (the store + the library's
    SharedJSContext).  Skip the about:blank menu/popup surfaces -- they never
    contain game links, so polling them is wasted work.
    """
    if targets is None:
        targets = list_page_targets()
    out = []
    for t in targets:
        url = (t.get("url") or "")
        if url.startswith("http://") or url.startswith("https://"):
            out.append(t)
    return out


class HoverPoller:
    """
    Keeps one persistent CdpSession per watched Steam page and polls them.
    Sessions for pages that went away are closed; broken ones are dropped and
    reopened on a later poll.
    """

    def __init__(self):
        self._sessions = {}   # ws_url -> CdpSession

    def poll(self, targets):
        """
        Run POLL_EXPR on each target (installs the hook if needed; returns its
        live "<appid-or-empty>:<timestamp>").  Across the targets we trust the
        one with the freshest timestamp -- that's the Steam page the cursor is
        actually on.  Returns (appid_or_None, ok): the appid the cursor is over
        RIGHT NOW, and whether at least one page answered.
        """
        wanted = [t["webSocketDebuggerUrl"] for t in targets]
        for url in list(self._sessions):
            if url not in wanted:
                self._sessions.pop(url).close()

        best = None   # (ts, appid_or_None)
        ok = False
        for url in wanted:
            try:
                sess = self._sessions.get(url)
                if sess is None:
                    sess = self._sessions[url] = CdpSession(url)
                val = sess.eval_value(POLL_EXPR)
            except Exception:
                dead = self._sessions.pop(url, None)
                if dead:
                    dead.close()
                continue
            ok = True
            if not val or ":" not in val:
                continue
            cur_s, _, ts_s = val.rpartition(":")
            if not ts_s.isdigit():
                continue
            ts = int(ts_s)
            appid = int(cur_s) if cur_s.isdigit() else None
            if best is None or ts > best[0]:
                best = (ts, appid)
        return (None if best is None else best[1]), ok

    def close_all(self):
        for s in self._sessions.values():
            s.close()
        self._sessions.clear()


if __name__ == "__main__":
    print("CEF debugging available:", debugging_available())
    if debugging_available():
        tg = hoverable_targets()
        print("hoverable pages:", [t.get("url", "")[:60] for t in tg])
        poller = HoverPoller()
        print("hover now:", poller.poll(tg)[0])
        poller.close_all()
