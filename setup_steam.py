"""
setup_steam.py
--------------
Enable or disable Steam's CEF remote-debugging hook, and restart Steam so the
change takes effect.

Enabling = create an empty file called  .cef-enable-remote-debugging  in the
Steam install folder.  This is a supported Steam launch flag (the same one used
by Steam client mods).  While the file exists, every Steam launch opens a
local-only debugging port on 127.0.0.1:8080.  Deleting the file disables it.

Usage:
    python setup_steam.py status
    python setup_steam.py enable     [--no-restart]
    python setup_steam.py disable    [--no-restart]
"""

import os
import sys
import time
import subprocess
import winreg

import config
import steam_cdp
from applog import log

FLAG_NAME = ".cef-enable-remote-debugging"


def steam_path():
    """Locate the Steam install directory from the registry."""
    for root, key in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam")):
        try:
            with winreg.OpenKey(root, key) as k:
                for val in ("SteamPath", "InstallPath"):
                    try:
                        p = winreg.QueryValueEx(k, val)[0]
                        if p and os.path.isdir(p):
                            return os.path.normpath(p)
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            pass
    return None


def steam_exe(path):
    exe = os.path.join(path, "steam.exe")
    return exe if os.path.isfile(exe) else "steam"


def flag_file(path):
    return os.path.join(path, FLAG_NAME)


def is_enabled(path):
    return os.path.isfile(flag_file(path))


def is_running():
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq steam.exe", "/NH"],
            capture_output=True, text=True, timeout=10).stdout.lower()
        return "steam.exe" in out
    except Exception:
        return False


def restart_steam(path):
    """
    Close Steam (if running) and start it again. Returns True once Steam has
    been relaunched. Never gives up half-way silently: a slow shutdown no longer
    aborts before the relaunch step (that used to leave Steam closed).
    """
    exe = steam_exe(path)
    if is_running():
        print("  - shutting down Steam ...")
        try:
            subprocess.run([exe, "-shutdown"], timeout=20)
        except subprocess.TimeoutExpired:
            pass                    # Steam is still closing; keep waiting below
        except OSError as e:
            log.warning("could not ask Steam to shut down: %r", e)
        deadline = time.monotonic() + 60
        while is_running() and time.monotonic() < deadline:
            time.sleep(1)
        if is_running():
            log.warning("Steam did not close within 60 s; not relaunching")
            print("WARNING: Steam is still closing. Start it again once it's gone.")
            return False
        time.sleep(2)
    print("  - launching Steam ...")
    try:
        # Detached so closing our tool doesn't close Steam.
        subprocess.Popen([exe], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    except OSError as e:
        log.error("could not start Steam: %r", e)
        print("ERROR: could not start Steam. Please start it yourself.")
        return False
    return True


def wait_for_debug_port(seconds=40):
    print("  - waiting for the debugging port to come up ...")
    for _ in range(seconds):
        if steam_cdp.debugging_available():
            return True
        time.sleep(1)
    return False


def enable(restart=True):
    path = steam_path()
    if not path:
        print("ERROR: could not find your Steam installation.")
        return False
    f = flag_file(path)
    created = not os.path.isfile(f)
    if created:
        open(f, "w").close()
        print(f"Enabled: created {f}")
    else:
        print(f"Already enabled: {f}")
    if restart:
        if not restart_steam(path):
            # Steam never restarted, so the port isn't open: don't leave a flag
            # behind that would silently switch the hook on at the next launch.
            if created:
                try:
                    os.remove(f)
                except OSError:
                    pass
            return False
        if wait_for_debug_port():
            print("OK - Steam CEF debugging is live on "
                  f"127.0.0.1:{config.CEF_PORT}")
            return True
        # Steam did relaunch with the flag; it's just slow. The app shows
        # "Starting Steam…" until the port appears, so this isn't a failure.
        print("WARNING: Steam restarted but the debug port did not appear yet. "
              "Give it a few more seconds, or restart Steam manually.")
        return True
    print("Now fully restart Steam (Steam menu > Exit, then reopen) to apply.")
    return True


def disable(restart=True):
    path = steam_path()
    if not path:
        print("ERROR: could not find your Steam installation.")
        return False
    f = flag_file(path)
    had_flag = os.path.isfile(f)
    if had_flag:
        os.remove(f)
        print(f"Disabled: removed {f}")
    else:
        print("Already disabled (no flag file).")
    # Restart if the running Steam may have the hook: it had the flag (it might
    # still be starting, port not open yet) or its port is open. Don't bounce
    # Steam for nothing when the hook was already off.
    if restart and is_running() and (had_flag or steam_cdp.debugging_available()):
        if not restart_steam(path):
            return False
        print("Steam restarted; remote debugging is now OFF.")
    elif restart:
        print("Remote debugging is OFF. It stays off on the next Steam launch.")
    return True


def status():
    path = steam_path()
    print(f"Steam path     : {path}")
    if path:
        print(f"Debug enabled  : {is_enabled(path)}  ({flag_file(path)})")
    print(f"Steam running  : {is_running()}")
    print(f"Debug port live: {steam_cdp.debugging_available()} "
          f"(127.0.0.1:{config.CEF_PORT})")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    no_restart = "--no-restart" in sys.argv
    if cmd == "enable":
        sys.exit(0 if enable(restart=not no_restart) else 1)
    elif cmd == "disable":
        sys.exit(0 if disable(restart=not no_restart) else 1)
    else:
        status()
