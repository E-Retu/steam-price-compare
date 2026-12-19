"""
applog.py  -  one small log file, so failures are visible even in the
--noconsole .exe (where print() goes nowhere).

Log: %LOCALAPPDATA%\\SteamPriceCompare\\app.log  (rotated, max ~2 x 256 KB)
It records errors and state changes only -- never what you hover or browse.
"""

import os
import logging
import logging.handlers

LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                       "SteamPriceCompare")
LOG_FILE = os.path.join(LOG_DIR, "app.log")

log = logging.getLogger("spc")


def setup():
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=256 * 1024, backupCount=1, encoding="utf-8")
    except OSError:
        h = logging.NullHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    return log
