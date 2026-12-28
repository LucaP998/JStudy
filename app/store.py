"""Database helpers shared by the web server and the worker."""
import json
import re
import sqlite3
from pathlib import Path

import levels

HERE = Path(__file__).resolve().parent


def connect(path):
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init(path):
    """Create the tables, and upgrade databases made by older versions."""
    with connect(path) as conn:
        conn.executescript((HERE / "schema.sql").read_text())
        added = [("sets", "level TEXT"), ("jobs", "level TEXT"), ("mocks", "level TEXT"), ("answers", "mock_id INTEGER"),
                 ("sets", "no_review INTEGER NOT NULL DEFAULT 0"), ("sets", "cram_id INTEGER"),
                 ("jobs", "cram_id INTEGER"), ("answers", "cram_id INTEGER"),
                 ("sets", "grammar_id TEXT"), ("sets", "steered INTEGER NOT NULL DEFAULT 0"),
                 ("grammar_pages", "note TEXT"), ("grammar_pages", "previous TEXT"),
                 ("mocks", "paper INTEGER NOT NULL DEFAULT 0")]
        for table, coldef in added:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            if coldef.split()[0] not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {coldef}")
        # Rows from before levels existed (only N3 was supported then) are N3.
        legacy = any(conn.execute(f"SELECT 1 FROM {t} WHERE level IS NULL LIMIT 1").fetchone()
                     for t in ("sets", "jobs", "mocks"))
        if legacy:
            for table in ("sets", "jobs", "mocks"):
                conn.execute(f"UPDATE {table} SET level = ? WHERE level IS NULL", (levels.LEGACY_LEVEL,))
            if not current_level(conn):
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('level', ?)", (levels.LEGACY_LEVEL,))
        tag_grammar(conn)
        # Mock plans from before levels used {key, label}; rename to {subtype}.
        for m in conn.execute("SELECT id, plan FROM mocks").fetchall():
            plan = json.loads(m["plan"])
            if plan and "subtype" not in plan[0]:
                for slot in plan:
                    slot["subtype"] = slot.pop("label", slot.get("key"))
                    slot.pop("key", None)
                conn.execute("UPDATE mocks SET plan = ? WHERE id = ?", (json.dumps(plan), m["id"]))


def current_level(conn):
    """The level the student picked in the app, or None before the first choice."""
    r = conn.execute("SELECT value FROM meta WHERE key = 'level'").fetchone()
    return r[0] if r and r[0] in levels.LEVELS else None


# Settings changed in the app (Settings page → Preferences), stored as JSON in meta 'settings'.
MODELS = ("opus", "sonnet", "haiku")
STOCK = {"small": 0.5, "normal": 1.0, "large": 2.0}      # multiplier for how many unseen questions to keep ready
DEFAULT_SETTINGS = {
    "model": "opus",
    "pause_5h": 85,            # % of the 5-hour limit that pauses automatic questions; None = never pause
    "pause_week": 90,          # same for the weekly limit
    "review_steps": [10, 1440, 4320],   # minutes to wait before each review (1–5 steps)
    "stock": "normal",
    "schedule": "studying",    # "studying" = write questions only while the app is in use; "always"
}
MAX_STEP = 365 * 1440


def clean_settings(raw):
    """Validated settings from user input; raises ValueError with a readable message."""
    s = dict(DEFAULT_SETTINGS)
    raw = raw or {}
    if "model" in raw:
        if raw["model"] not in MODELS:
            raise ValueError("Unknown model.")
        s["model"] = raw["model"]
    for key in ("pause_5h", "pause_week"):
        if key in raw:
            v = raw[key]
            if v is not None and not (isinstance(v, int) and 10 <= v <= 100):
                raise ValueError("Pause limits must be between 10% and 100%, or off.")
            s[key] = v
    if "review_steps" in raw:
        steps = raw["review_steps"]
        if not (isinstance(steps, list) and 1 <= len(steps) <= 5
                and all(isinstance(x, int) and 1 <= x <= MAX_STEP for x in steps)):
            raise ValueError("Review needs 1 to 5 steps, each between 1 minute and 1 year.")
        s["review_steps"] = steps
    if "stock" in raw:
        if raw["stock"] not in STOCK:
            raise ValueError("Unknown stock size.")
        s["stock"] = raw["stock"]
    if "schedule" in raw:
        if raw["schedule"] not in ("studying", "always"):
            raise ValueError("Unknown schedule.")
        s["schedule"] = raw["schedule"]
    return s


def get_settings(conn):
    r = conn.execute("SELECT value FROM meta WHERE key = 'settings'").fetchone()
    try:
        return clean_settings(json.loads(r[0]) if r else {})
    except ValueError:
        return dict(DEFAULT_SETTINGS)


def save_settings(conn, raw):
    s = clean_settings(raw)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('settings', ?)", (json.dumps(s),))
    return s


# ------------------------------------------------------------ weekly goals (meta 'weekly_goals')
# Optional targets for each week (Monday to Sunday, local time), off by default. Every answer
# counts, at any level and in any page (Study, reviews, mock exams, cram). Units: questions, except
# reading, which counts texts (a passage with several questions is one text).
GOALS = {   # goal: (question categories it counts, unit)
    "vocab": (("vocab",), "questions"),
    "grammar": (("grammar", "order", "textgrammar"), "questions"),
    "reading": (("reading",), "texts"),
    "listening": (("listening",), "questions"),
}
GOAL_MAX = 1000


def get_goals(conn):
    """{goal: weekly target}; 0 = no goal. All zero means the feature is off."""
    r = conn.execute("SELECT value FROM meta WHERE key = 'weekly_goals'").fetchone()
    try:
        saved = json.loads(r[0]) if r else {}
    except ValueError:
        saved = {}
    return {g: saved[g] if isinstance(saved.get(g), int) and 0 <= saved[g] <= GOAL_MAX else 0 for g in GOALS}


def save_goals(conn, raw):
    raw = raw or {}
    goals = {}
    for g in GOALS:
        v = raw.get(g, 0)
        if not (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= GOAL_MAX):
            raise ValueError(f"Each weekly goal must be a whole number from 0 to {GOAL_MAX}.")
        goals[g] = v
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('weekly_goals', ?)", (json.dumps(goals),))
    return goals


def goal_counts(conn, start, end):
    """{goal: {done, answered, correct}} between two local times ('YYYY-mm-dd HH:MM:SS'), end excluded.
    done is in the goal's unit; answered/correct count questions (correct = right and not unsure)."""
    out = {}
    for g, (cats, unit) in GOALS.items():
        r = conn.execute(f"""SELECT COUNT(DISTINCT a.set_id) texts, COUNT(*) n,
                                    COALESCE(SUM(a.correct AND NOT a.unsure), 0) ok
                             FROM answers a JOIN sets s ON s.id = a.set_id
                             WHERE a.answered_at >= ? AND a.answered_at < ?
                             AND s.category IN ({",".join("?" * len(cats))})""", (start, end, *cats)).fetchone()
        out[g] = {"done": r["texts"] if unit == "texts" else r["n"], "answered": r["n"], "correct": r["ok"]}
    return out


# ------------------------------------------------------------ grammar points (app/grammar/points.json)
# Every point has a permanent id (g0001…), a form, variants, a kind, a short meaning and its levels.
# Sets that test a point carry sets.grammar_id: given by Claude when the batch was steered to a list of
# points, otherwise matched from sets.target (tag_grammar, run at every start for still-untagged sets).
GRAMMAR_CATEGORIES = ("grammar", "order")      # question types tagged with a grammar point
_points = None


def grammar_points():
    """[point, …] in file order, loaded once."""
    global _points
    if _points is None:
        _points = json.loads((HERE / "grammar" / "points.json").read_text())["points"]
    return _points


def grammar_point(pid):
    return next((p for p in grammar_points() if p["id"] == pid), None)


def grammar_for(level):
    return [p for p in grammar_points() if level in p["levels"]]


def _norm(text):
    """Comparable form: furigana markup and （notes） dropped, 〜, spaces and punctuation removed."""
    text = re.sub(r"\[([^|\]]+)\|[^\]]*\]", r"\1", text or "")
    text = re.sub(r"[（(][^）)]*[）)]", "", text)
    return re.sub(r"[〜～~…・\s、。/／+＋？?！!]", "", text)


def _pieces(text):
    """Parts between 〜 marks, normalized: 「まるで〜のようだ」 → ["まるで", "のようだ"]."""
    text = re.sub(r"[（(][^）)]*[）)]", "", text or "")
    return [x for x in (_norm(x) for x in re.split(r"[〜～~…]", text)) if x]


def match_grammar(target, level=None):
    """Grammar point id for a set's free-text target, or None. An exact match on a form or variant wins
    (a point of the set's level preferred). Otherwise the longest form or variant whose parts each end
    a part of the target, in order: 〜ことはない matches わざわざ〜ことはない, まるで〜ようだ matches
    まるで〜のようだ, but 〜ていた does not match 〜ていただく."""
    inner = re.findall(r"[（(]([^）)]*)[）)]", target or "")
    if inner:   # labels like 使役受身（〜させられる）: the pattern in brackets counts too
        for x in [target] + inner:
            pid = _match(x, level)
            if pid:
                return pid
        return None
    return _match(target, level)


def _match(target, level):
    t, segs = _norm(target), _pieces(target)
    if not t:
        return None
    exact, part = [], []
    for p in grammar_points():
        for f in [p["form"]] + p["variants"]:
            n = _norm(f)
            if not n:
                continue
            if n == t:
                exact.append((f != p["form"], level not in p["levels"], p))
                continue
            pcs, i = _pieces(f), 0
            for seg in segs:
                if i < len(pcs) and seg.endswith(pcs[i]):
                    i += 1
            if pcs and i == len(pcs) and len(n) >= 3:
                part.append((len(n), p))
    if exact:   # the main form before a variant, then a point of the set's level
        return min(exact, key=lambda x: x[:2])[2]["id"]
    if part:
        best = max(n for n, _ in part)
        cands = [p for n, p in part if n == best]
        return next((p for p in cands if level in p["levels"]), cands[0])["id"]
    return None


def tag_grammar(conn):
    """Give untagged grammar-type sets their point (new points in the list can match old sets too)."""
    rows = conn.execute(f"""SELECT id, level, target FROM sets WHERE grammar_id IS NULL AND target IS NOT NULL
                            AND category IN ({",".join("?" * len(GRAMMAR_CATEGORIES))})""",
                        GRAMMAR_CATEGORIES).fetchall()
    for r in rows:
        pid = match_grammar(r["target"], r["level"])
        if pid:
            conn.execute("UPDATE sets SET grammar_id = ? WHERE id = ?", (pid, r["id"]))


def grammar_stats(conn, level=None):
    """{point_id: {answered, correct, wrong, last}} over all answers to tagged sets (any level: a point
    studied at N3 counts at N2 too), plus practice recorded through the API (grammar_practice).
    correct = right and not marked unsure."""
    out = {}
    for r in conn.execute("""SELECT gid, SUM(n) n, SUM(ok) ok, MAX(last) last FROM (
                               SELECT s.grammar_id gid, COUNT(*) n,
                                      SUM(CASE WHEN a.correct AND NOT a.unsure THEN 1 ELSE 0 END) ok,
                                      MAX(a.answered_at) last
                               FROM answers a JOIN sets s ON s.id = a.set_id
                               WHERE s.grammar_id IS NOT NULL GROUP BY s.grammar_id
                               UNION ALL
                               SELECT point_id, COUNT(*), SUM(correct), MAX(created_at)
                               FROM grammar_practice GROUP BY point_id)
                             GROUP BY gid"""):
        out[r["gid"]] = {"answered": r["n"], "correct": r["ok"], "wrong": r["n"] - r["ok"], "last": r["last"]}
    return out
