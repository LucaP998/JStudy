"""Optional, read-only Anki integration.

Set ANKI_COLLECTION to an Anki collection file (collection.anki2), for example the one a
self-hosted Anki sync server keeps for your user, and mount its folder read-only into the
container. When ANKI_COLLECTION is not set the feature is off and nothing here runs.

The live file may be open in Anki or in the sync server, and recent changes may still be
only in its WAL file, so every read works on a fresh copy of both in a temporary folder.
Anki itself is never written to.
"""
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

PATH = os.environ.get("ANKI_COLLECTION", "").strip()
CACHE_SECONDS = 30          # a copy is a few tens of MB: don't redo it on every request
_cache = {"at": 0.0, "value": None}
_lock = threading.Lock()


def configured():
    return bool(PATH)


def _rollover(con):
    """Hour at which Anki's day starts (Preferences → Review → Next day starts at; default 4)."""
    try:
        row = con.execute("SELECT val FROM config WHERE key = 'rollover'").fetchone()   # Anki 2.1.28+
        if row:
            return int(json.loads(row[0]))
    except sqlite3.OperationalError:
        row = con.execute("SELECT conf FROM col").fetchone()                           # older collections
        if row and row[0]:
            return int(json.loads(row[0]).get("rollover", 4))
    return 4


def _with_copy(fn):
    """fn(con) on a fresh copy of the collection (and its WAL); errors become {"error": …}."""
    src = Path(PATH)
    if not src.is_file():
        return {"configured": True, "error": f"Anki collection not found at {PATH}"}
    tmp = Path(tempfile.mkdtemp(prefix="jstudy-anki-"))
    try:
        dst = tmp / "collection.anki2"
        shutil.copyfile(src, dst)
        wal = Path(PATH + "-wal")
        if wal.is_file():
            shutil.copyfile(wal, Path(str(dst) + "-wal"))
        con = sqlite3.connect(dst)
        try:
            return fn(con)
        finally:
            con.close()
    except (OSError, sqlite3.Error) as e:
        return {"configured": True, "error": f"Could not read the Anki collection: {e}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# revlog: one row per answer; id = time in ms. ease 0 and type 4 are manual
# reschedules (Forget, Set due date), not reviews.
REAL = "ease > 0 AND type != 4"


def _read():
    def fn(con):
        rollover = _rollover(con)
        now = datetime.now()
        start = now.replace(hour=rollover, minute=0, second=0, microsecond=0)
        if now < start:
            start -= timedelta(days=1)
        reviews, cards = con.execute(f"SELECT COUNT(*), COUNT(DISTINCT cid) FROM revlog WHERE id >= ? AND {REAL}",
                                     (int(start.timestamp() * 1000),)).fetchone()
        mod = con.execute("SELECT mod FROM col").fetchone()[0]
        return {"configured": True, "reviews_today": reviews, "cards_today": cards,
                "day_start": start.strftime("%Y-%m-%d %H:%M"),
                "last_change": datetime.fromtimestamp(mod / 1000).strftime("%Y-%m-%d %H:%M")}
    return _with_copy(fn)


def period(start, end):
    """Anki activity between two local datetimes, each moved to Anki's day start (so a Monday
    00:00 start means Monday 4:00 with the default rollover): reviews, days with reviews, new
    cards started (cards with learning-step answers), and retention = share of review-card answers that were not "Again"."""
    if not PATH:
        return {"configured": False}

    def fn(con):
        rollover = _rollover(con)
        a, b = (int((d + timedelta(hours=rollover)).timestamp() * 1000) for d in (start, end))
        rows = con.execute(f"SELECT id, type, ease, cid FROM revlog WHERE id >= ? AND id < ? AND {REAL}", (a, b)).fetchall()
        days = {datetime.fromtimestamp(i / 1000 - rollover * 3600).date() for i, _, _, _ in rows}
        rev = [e for _, t, e, _ in rows if t == 1]
        return {"configured": True, "reviews": len(rows), "days": len(days),
                "new": len({c for _, t, _, c in rows if t == 0}),
                "retention": round(sum(e > 1 for e in rev) / len(rev), 3) if rev else None}
    return _with_copy(fn)


def today():
    """Reviews done in the current Anki day. last_change is when the collection last changed,
    which for a sync server's copy is the last sync."""
    if not PATH:
        return {"configured": False}
    with _lock:
        if _cache["value"] is None or time.time() - _cache["at"] > CACHE_SECONDS:
            _cache["value"], _cache["at"] = _read(), time.time()
        return _cache["value"]
