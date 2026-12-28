"""JStudy web server (runs in the jstudy-web container).

Serves the single-page UI, the listening mp3s and a small JSON API on top of
the SQLite database that worker/worker.py (host, headless Claude + VOICEVOX)
fills with questions. Python stdlib only. Everything shown is for the current
JLPT level (meta 'level'); other levels' data stays in the database.
"""
import json
import os
import random
import re
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anki
import levels
import paper
import store

HERE = Path(__file__).resolve().parent
DB_PATH = os.environ.get("DB_PATH", "/data/jstudy.db")
AUDIO_DIR = Path(os.environ.get("AUDIO_DIR", "/data/audio"))
PORT = int(os.environ.get("PORT", "8097"))

CATEGORIES = levels.CATEGORIES
# Relative share of each category in mixed mode, multiplied by the recent error rate.
MIX_WEIGHTS = {"vocab": 3, "grammar": 2, "order": 1, "textgrammar": 1, "reading": 2, "listening": 3}
# A set answered wrong (or "unsure") comes back after the review steps chosen in
# Settings; each correct review moves it one step; after the last step it is retired.
NOTE_MAX = 1000              # characters of a comment when asking to rewrite a grammar page
ASK_MAX = 1000                # characters of a question to Claude about an answered question
PROFILE_MAX = 4000            # characters of the learner profile sent with every Claude request
REVIEW_SHARE = 0.35          # chance to show a due review instead of a new set
FMT = "%Y-%m-%d %H:%M:%S"


def db():
    return store.connect(DB_PATH)


def now():
    return datetime.now().strftime(FMT)


def touch(conn):
    """Heartbeat read by the worker: the student is studying right now."""
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_active', ?)", (now(),))


def review_state(conn, level):
    """{set_id: (due, last_answered, due_items)} for the level's usable sets in the
    review cycle. Each question of a set is tracked on its own, so a reading text
    with one missed question comes back with only that question. Every answer to a
    question is an attempt; wrong or unsure ones restart its review steps."""
    attempts = {}
    for r in conn.execute("""SELECT a.set_id, a.item, a.correct, a.unsure, a.answered_at
                             FROM answers a JOIN sets s ON s.id = a.set_id
                             WHERE s.level = ? AND s.status IN ('ready', 'cram') AND NOT COALESCE(s.no_review, 0)
                             ORDER BY a.id""", (level,)):
        attempts.setdefault((r["set_id"], r["item"]), []).append(
            ((not r["correct"]) or bool(r["unsure"]), r["answered_at"]))
    t = datetime.now()
    steps = [timedelta(minutes=m) for m in store.get_settings(conn)["review_steps"]]
    out = {}
    for (sid, item), lst in attempts.items():
        bads = [i for i, (bad, _) in enumerate(lst) if bad]
        if not bads:
            continue
        goods_after = len(lst) - 1 - bads[-1]
        if goods_after >= len(steps):
            continue
        last = datetime.strptime(lst[-1][1], FMT)
        due, prev_last, items = out.get(sid, (False, last, []))
        if t - last >= steps[goods_after]:
            due = True
            items = sorted(items + [item])
        out[sid] = (due, max(last, prev_last), items)
    return out


def error_rates(conn, level):
    rates = {}
    for r in conn.execute(
            """SELECT s.category, AVG(CASE WHEN a.correct AND NOT a.unsure THEN 0.0 ELSE 1.0 END) AS err
               FROM (SELECT * FROM answers ORDER BY id DESC LIMIT 1000) a JOIN sets s ON s.id = a.set_id
               WHERE s.level = ? GROUP BY s.category""", (level,)):
        rates[r["category"]] = r["err"]
    return rates


def set_payload(row, reason, only_items=None):
    """A set as sent to the page. For a review, only_items keeps just the questions that
    are due; item_map gives their original numbers (answers are stored under those)."""
    data = json.loads(row["data"])
    if only_items:
        data["item_count"] = len(data["items"])
        data["items"] = [data["items"][i] for i in only_items]
        data["item_map"] = only_items
    gp = store.grammar_point(row["grammar_id"]) if row["grammar_id"] else None
    return {"id": row["id"], "level": row["level"], "category": row["category"], "subtype": row["subtype"],
            "target": row["target"], "audio": row["audio"], "origin": row["origin"],
            "grammar": {"id": gp["id"], "form": gp["form"]} if gp else None,
            "reason": reason, **data}


def review_payload(row, state):
    return set_payload(row, "review", state[row["id"]][2])


def pick_next(conn, level, mode, exclude):
    cats = CATEGORIES if mode in ("mix", "review") else [mode]
    marks = ",".join("?" * len(cats))
    no_mock = "AND origin != 'mock'" if active_mock(conn) else ""
    ready = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM sets WHERE status IN ('ready', 'cram') AND level = ? AND category IN ({marks}) {no_mock}",
        (level, *cats))}
    state = review_state(conn, level)
    due = sorted((last, sid) for sid, (is_due, last, _) in state.items()
                 if is_due and sid in ready and sid not in exclude)
    if mode == "review":
        if due:
            return review_payload(ready[due[0][1]], state), None
        pending = [sid for sid, (is_due, _, _) in state.items() if not is_due and sid in ready]
        return None, ("No reviews due right now." if not pending else
                      f"No reviews due right now ({len(pending)} waiting for their next review).")

    answered = {r[0] for r in conn.execute("SELECT DISTINCT set_id FROM answers")}
    # cram sets come back as reviews, but never as new questions
    unseen = [r for sid, r in ready.items() if sid not in answered and sid not in exclude and r["status"] == "ready"]
    if due and (not unseen or random.random() < REVIEW_SHARE):
        return review_payload(ready[due[0][1]], state), None
    if not unseen:
        return None, "No new questions left here. Claude is generating more; this page checks again by itself."
    if mode == "mix":
        rates = error_rates(conn, level)
        avail = sorted({r["category"] for r in unseen})
        weights = [MIX_WEIGHTS[c] * (0.5 + rates.get(c, 0.5)) for c in avail]
        cat = random.choices(avail, weights)[0]
        unseen = [r for r in unseen if r["category"] == cat]
    # Requested sets first (the student asked for them), then sets written for chosen grammar points (the
    # neutral ones are kept for mocks, see worker.mock_reserve_low), then oldest first.
    unseen.sort(key=lambda r: (r["origin"] != "request", not r["steered"], r["id"]))
    return set_payload(unseen[0], "new"), None


# ------------------------------------------------------------------ mock exams

def active_mock(conn):
    return conn.execute("SELECT * FROM mocks WHERE status = 'active' ORDER BY id DESC LIMIT 1").fetchone()


def assemble(conn, mock):
    """Fill the mock's empty slots with unseen ready sets of the right type
    (sets Claude wrote for this mock first). Sets written for chosen grammar points (steered)
    are never used: a mock must look like the real exam. Returns the updated plan."""
    plan = json.loads(mock["plan"])
    changed = False
    for slot in plan:
        need = slot["count"] - len(slot["set_ids"])
        if need <= 0:
            continue
        rows = conn.execute(
            """SELECT id FROM sets WHERE status = 'ready' AND level = ? AND category = ? AND subtype = ?
               AND id NOT IN (SELECT set_id FROM answers) AND NOT steered
               ORDER BY origin = 'mock' DESC, id LIMIT ?""",
            (mock["level"], slot["category"], slot["subtype"], need)).fetchall()
        for r in rows:
            conn.execute("UPDATE sets SET status = 'mock' WHERE id = ?", (r["id"],))
            slot["set_ids"].append(r["id"])
            changed = True
    if changed:
        conn.execute("UPDATE mocks SET plan = ? WHERE id = ?", (json.dumps(plan), mock["id"]))
    return plan


def start_mock(conn, level, size, on_paper=False):
    plan = [dict(s, set_ids=[]) for s in levels.mock_plan(level, size)]
    cur = conn.execute("INSERT INTO mocks (level, size, plan, paper) VALUES (?, ?, ?, ?)",
                       (level, size, json.dumps(plan), int(on_paper)))
    mock = conn.execute("SELECT * FROM mocks WHERE id = ?", (cur.lastrowid,)).fetchone()
    plan = assemble(conn, mock)
    # Ask Claude for whatever is missing, in exam order (the worker runs jobs by id).
    for slot in plan:
        need = slot["count"] - len(slot["set_ids"])
        if need > 0:
            conn.execute("INSERT INTO jobs (level, category, count, focus, origin) VALUES (?, ?, ?, ?, 'mock')",
                         (level, slot["category"], need,
                          f"Mock exam: write ONLY sets of the subtype 「{slot['subtype']}」, and use exactly "
                          f"that text as the subtype field."))


def end_mock(conn, mock, status):
    plan = json.loads(mock["plan"])
    ids = [i for s in plan for i in s["set_ids"]]
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(f"UPDATE sets SET status = 'ready' WHERE status = 'mock' AND id IN ({marks})", ids)
    # Sets still being written for it simply join the normal pool.
    conn.execute("UPDATE sets SET origin = 'auto' WHERE origin = 'mock'")
    conn.execute("UPDATE jobs SET origin = 'auto' WHERE origin = 'mock' AND status IN ('pending', 'running')")
    conn.execute("UPDATE mocks SET status = ?, finished_at = ? WHERE id = ?", (status, now(), mock["id"]))


def discard_mock(conn, mock):
    """Remove a mock and every answer given in it, as if it never happened.
    Its questions go back to the unseen pool."""
    if mock["status"] == "active":
        # Questions still to be written for it are not wanted either: don't spend Claude usage on them.
        conn.execute("""UPDATE jobs SET status = 'cancelled', finished_at = datetime('now', 'localtime')
                        WHERE origin = 'mock' AND status = 'pending'""")
        end_mock(conn, mock, "abandoned")
    conn.execute("DELETE FROM answers WHERE mock_id = ?", (mock["id"],))
    conn.execute("DELETE FROM mocks WHERE id = ?", (mock["id"],))


def load_sets(conn, mock):
    ids = [i for s in json.loads(mock["plan"]) for i in s["set_ids"]]
    if not ids:
        return {}
    rows = conn.execute(f"SELECT * FROM sets WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    return {r["id"]: set_payload(r, "mock") for r in rows}


def item_numbers(plan, sets):
    """{(set_id, item): question number} in exam order, 1-based. Sets not written yet keep
    their places (slot items per set), so numbers don't move while a mock fills up."""
    nums, n = {}, 0
    for slot in plan:
        for sid in slot["set_ids"]:
            for i in range(len(sets[sid]["items"]) if sid in sets else slot.get("items", 1)):
                n += 1
                nums[(sid, i)] = n
        n += max(0, slot["count"] - len(slot["set_ids"])) * slot.get("items", 1)
    return nums


def mock_scores(conn, mock, sets):
    """Per section and per slot: correct / total items (unanswered items count as wrong)."""
    got = {(r["set_id"], r["item"]): r for r in conn.execute(
        "SELECT * FROM answers WHERE mock_id = ? ORDER BY id", (mock["id"],))}
    sections = {sec: {"correct": 0, "total": 0} for sec in levels.SCORING[mock["level"]]["sections"]}
    slots = []
    for slot in json.loads(mock["plan"]):
        ok = total = 0
        for sid in slot["set_ids"]:
            for i in range(len(sets[sid]["items"])):
                total += 1
                a = got.get((sid, i))
                ok += bool(a and a["correct"])
        sec = sections[levels.section_of(mock["level"], slot["category"])]
        sec["correct"] += ok
        sec["total"] += total
        slots.append({"subtype": slot["subtype"], "category": slot["category"], "correct": ok, "total": total})
    return sections, slots, got


def scoring_info(level):
    s = levels.SCORING[level]
    return {"sections": list(s["sections"]), "max": s["max"], "pass_total": s["pass_total"],
            "pass_section": s["pass_section"]}


def mock_view(conn, level):
    history = []
    for m in conn.execute("SELECT * FROM mocks WHERE status = 'done' AND level = ? ORDER BY id DESC LIMIT 10",
                          (level,)).fetchall():
        history.append({"id": m["id"], "size": m["size"], "finished_at": m["finished_at"], "paper": bool(m["paper"]),
                        "sections": mock_scores(conn, m, load_sets(conn, m))[0]})
    info = {"level": level, "scoring": scoring_info(level), "history": history,
            "sizes": {sz: levels.mock_items(level, sz) for sz in ("half", "full")}}
    mock = active_mock(conn)
    if not mock:
        return {"mock": None, **info}
    plan = assemble(conn, mock)
    mock = conn.execute("SELECT * FROM mocks WHERE id = ?", (mock["id"],)).fetchone()
    sets = load_sets(conn, mock)
    answered = {f"{r['set_id']}:{r['item']}": r["chosen"] for r in conn.execute(
        "SELECT set_id, item, chosen FROM answers WHERE mock_id = ?", (mock["id"],))}
    # Still on the way: sets Claude has yet to write, and written listening sets still being recorded.
    pending = conn.execute("SELECT COALESCE(SUM(count - made), 0) FROM jobs WHERE origin = 'mock' "
                           "AND status IN ('pending', 'running')").fetchone()[0]
    pending += conn.execute("SELECT COUNT(*) FROM sets WHERE status = 'needs_audio' AND level = ?",
                            (mock["level"],)).fetchone()[0]
    total = sum(s["count"] * s.get("items", 1) for s in plan)
    return {**info, "mock": {"id": mock["id"], "level": mock["level"], "size": mock["size"],
                             "paper": bool(mock["paper"]), "created_at": mock["created_at"], "total_items": total},
            "slots": [{"subtype": s["subtype"], "category": s["category"], "count": s["count"],
                       "filled": len(s["set_ids"])} for s in plan],
            "sets": [sets[i] for s in plan for i in s["set_ids"]],
            "answered": answered, "pending": pending,
            "numbers": {f"{sid}:{i}": n for (sid, i), n in item_numbers(plan, sets).items()}}


def mock_result(conn, mock_id):
    mock = conn.execute("SELECT * FROM mocks WHERE id = ?", (mock_id,)).fetchone()
    if not mock:
        return None
    sets = load_sets(conn, mock)
    sections, slots, got = mock_scores(conn, mock, sets)
    plan = json.loads(mock["plan"])
    nums = item_numbers(plan, sets)
    review = []
    for s in plan:
        for sid in s["set_ids"]:
            st = sets[sid]
            marks = [{"chosen": got[(sid, i)]["chosen"] if (sid, i) in got else None,
                      "correct": bool(got.get((sid, i)) and got[(sid, i)]["correct"]),
                      "unsure": bool(got.get((sid, i)) and got[(sid, i)]["unsure"])}
                     for i in range(len(st["items"]))]
            review.append({**st, "marks": marks, "numbers": [nums[(sid, i)] for i in range(len(st["items"]))],
                           "missed": any(not m["correct"] or m["unsure"] for m in marks)})
    return {"id": mock["id"], "level": mock["level"], "size": mock["size"], "created_at": mock["created_at"],
            "finished_at": mock["finished_at"], "paper": bool(mock["paper"]), "scoring": scoring_info(mock["level"]),
            "sections": sections, "slots": slots, "review": review}


def paper_view(conn, mock, furi="exam", take_break=False):
    """A paper mock: booklets in exam order (問題 groups, printed question numbers), the listening
    playlist, the answers typed in so far, and what is still missing before it can be printed.
    furi: exam (readings only on kanji above the level), all, or none (the page drops them)."""
    # a finished mock keeps its sets: only a running one is still being filled
    plan = assemble(conn, mock) if mock["status"] == "active" else json.loads(mock["plan"])
    sets = load_sets(conn, mock)
    level = mock["level"]
    if furi == "exam":
        sets = {sid: paper.map_text(s, lambda t: paper.exam_furigana(t, level)) for sid, s in sets.items()}
    booklets = []
    for title, _, cats in paper.BOOKLETS[level]:
        listening = cats == ["listening"]
        groups, n = [], 0
        for slot in plan:
            if slot["category"] not in cats or not slot["set_ids"]:
                continue
            if listening:
                n = 0                                   # listening numbers restart in every 問題 (1番, 2番…)
            out = []
            for sid in slot["set_ids"]:
                s = dict(sets[sid])
                s["numbers"] = list(range(n + 1, n + 1 + len(s["items"])))
                n += len(s["items"])
                out.append(s)
            no = len(groups) + 1
            groups.append({"no": no, "category": slot["category"], "subtype": slot["subtype"], "sets": out,
                           "instruction": paper.listen_instruction(level, slot["subtype"], no,
                                                                   3 if slot["subtype"] == "即時応答" else 4)
                           if listening else paper.instruction(level, slot, out)})
        booklets.append({"title": title, "listening": listening, "groups": groups,
                         "minutes": paper.booklet_minutes(level, mock["size"], cats)})
    listen = next((b["groups"] for b in booklets if b["listening"]), [])
    steps = paper.playlist(level, listen, take_break)
    for st in steps:
        if "say" in st:
            st["file"] = paper.clip_name(st["say"], level)
        elif "sound" in st:
            st["file"] = paper.SOUNDS[st["sound"]]
    files = {st["file"] for st in steps if "file" in st} | {st["audio"] for st in steps if "audio" in st}
    missing_audio = sum(1 for f in files if not f or not (AUDIO_DIR / f).is_file())
    missing_sets = sum(s["count"] - len(s["set_ids"]) for s in plan)
    pending = conn.execute("SELECT COALESCE(SUM(count - made), 0) FROM jobs WHERE origin = 'mock' "
                           "AND status IN ('pending', 'running')").fetchone()[0]
    rows = conn.execute("SELECT set_id, item, chosen, unsure FROM answers WHERE mock_id = ?", (mock["id"],)).fetchall()
    answered = {f"{r['set_id']}:{r['item']}": r["chosen"] for r in rows}
    unsure = [f"{r['set_id']}:{r['item']}" for r in rows if r["unsure"]]
    return {"unsure": unsure, "mock": {"id": mock["id"], "level": level, "size": mock["size"], "created_at": mock["created_at"],
                     "status": mock["status"]},
            "booklets": booklets, "playlist": steps, "answered": answered,
            "missing_sets": missing_sets, "writing": pending > 0, "missing_audio": missing_audio,
            "ready": (missing_sets == 0 or not pending) and missing_audio == 0}


def save_sheet(conn, mock, marks, unsure=()):
    """Store the answers typed in from a paper mock's answer sheet ({"set:item": option or None}).
    Replaces what was typed before; blank answers are not stored (they count as wrong). unsure: the
    "set:item" keys marked 🤔 (they come back for review even when right)."""
    unsure = {str(k) for k in unsure or ()}
    sets = {sid: s for sid, s in load_sets(conn, mock).items()}
    conn.execute("DELETE FROM answers WHERE mock_id = ?", (mock["id"],))
    n = 0
    for key, chosen in marks.items():
        try:
            sid, i = map(int, key.split(":"))
        except ValueError:
            continue
        if sid not in sets or not 0 <= i < len(sets[sid]["items"]) or chosen is None:
            continue
        options = sets[sid]["items"][i]["options"]
        if not isinstance(chosen, int) or not 0 <= chosen < len(options):
            continue
        conn.execute("INSERT INTO answers (set_id, item, chosen, correct, unsure, mock_id) VALUES (?,?,?,?,?,?)",
                     (sid, i, chosen, int(chosen == sets[sid]["items"][i]["answer"]), int(key in unsure), mock["id"]))
        n += 1
    return n


# ------------------------------------------------------------------ cram sessions

CRAM_SIZES = (10, 20, 30)
TOPIC_MAX = 80


def active_cram(conn):
    return conn.execute("SELECT * FROM crams WHERE status IN ('planning', 'active', 'failed') "
                        "ORDER BY id DESC LIMIT 1").fetchone()


def cram_sets(conn, cram_id):
    """The cram's usable sets in the order they were written."""
    return [set_payload(r, "cram") for r in conn.execute(
        "SELECT * FROM sets WHERE cram_id = ? AND status = 'cram' ORDER BY id", (cram_id,))]


def cram_answers(conn, cram_id):
    """{(set_id, item): first answer row given in the cram} (later review answers don't change it)."""
    got = {}
    for r in conn.execute("SELECT * FROM answers WHERE cram_id = ? ORDER BY id", (cram_id,)):
        got.setdefault((r["set_id"], r["item"]), r)
    return got


def cram_pending(conn, cram_id):
    """(sets still to be written or recorded, their questions)."""
    sets = items = 0
    per = {}
    cram = conn.execute("SELECT plan FROM crams WHERE id = ?", (cram_id,)).fetchone()
    for x in json.loads(cram["plan"] or "[]"):
        per[x["category"]] = max(per.get(x["category"], 1), x["items"])
    for r in conn.execute("SELECT category, count - made n FROM jobs WHERE cram_id = ? "
                          "AND status IN ('pending', 'running')", (cram_id,)):
        sets += r["n"]
        items += r["n"] * per.get(r["category"], 1)
    n = conn.execute("SELECT COUNT(*) FROM sets WHERE cram_id = ? AND status = 'needs_audio'", (cram_id,)).fetchone()[0]
    return sets + n, items + n


def cram_score(conn, cram):
    sets = cram_sets(conn, cram["id"])
    got = cram_answers(conn, cram["id"])
    answered = [a for a in got.values()]
    return sets, got, {"correct": sum(1 for a in answered if a["correct"]), "answered": len(answered),
                       "total": sum(len(s["items"]) for s in sets)}


def cram_suggestions(conn, level):
    """Topics worth cramming, from recent mistakes: words/points missed more than once and weak question types."""
    out = []
    for r in conn.execute("""SELECT s.target t, COUNT(*) n FROM (SELECT * FROM answers ORDER BY id DESC LIMIT 400) a
                             JOIN sets s ON s.id = a.set_id
                             WHERE s.level = ? AND (NOT a.correct OR a.unsure) AND s.target IS NOT NULL
                             AND s.category IN ('vocab', 'grammar', 'order') AND length(s.target) <= 20
                             GROUP BY s.target HAVING n >= 2 ORDER BY n DESC, MAX(a.id) DESC LIMIT 4""", (level,)):
        out.append({"topic": r["t"], "why": f"missed {r['n']}×"})
    for r in conn.execute("""SELECT s.subtype t, COUNT(*) n, AVG(a.correct AND NOT a.unsure) ok
                             FROM (SELECT * FROM answers ORDER BY id DESC LIMIT 400) a JOIN sets s ON s.id = a.set_id
                             WHERE s.level = ? GROUP BY s.subtype HAVING n >= 8 ORDER BY ok LIMIT 2""", (level,)):
        if r["ok"] < 0.75:
            out.append({"topic": r["t"], "why": f"{round(100 * r['ok'])}% right"})
    return out


def cram_view(conn, level):
    history = []
    for c in conn.execute("SELECT * FROM crams WHERE status = 'done' AND level = ? ORDER BY id DESC LIMIT 20", (level,)).fetchall():
        sc = cram_score(conn, c)[2]
        history.append({"id": c["id"], "topic": c["topic"], "title": c["title"], "size": c["size"],
                        "finished_at": c["finished_at"], **sc})
    info = {"level": level, "sizes": CRAM_SIZES, "history": history, "suggestions": cram_suggestions(conn, level)}
    cram = active_cram(conn)
    if not cram:
        return {"cram": None, **info}
    sets, got, sc = cram_score(conn, cram)
    pend_sets, pend_items = cram_pending(conn, cram["id"])
    nxt = None
    for s in sets:
        todo = [i for i in range(len(s["items"])) if (s["id"], i) not in got]
        if todo:
            nxt = {"set": s, "item": todo[0]}
            break
    return {**info, "cram": {"id": cram["id"], "topic": cram["topic"], "title": cram["title"], "size": cram["size"],
                             "status": cram["status"], "error": cram["error"], "plan": json.loads(cram["plan"] or "[]"),
                             "answered": sc["answered"], "correct": sc["correct"], "total": sc["total"] + pend_items,
                             "pending": pend_sets},
            "next": nxt}


def cram_result(conn, cram_id):
    cram = conn.execute("SELECT * FROM crams WHERE id = ?", (cram_id,)).fetchone()
    if not cram:
        return None
    sets, got, sc = cram_score(conn, cram)
    review, types, n = [], {}, 0
    for st in sets:
        if not any((st["id"], i) in got for i in range(len(st["items"]))):
            continue                     # not reached (cram finished early): not a mistake
        marks, nums = [], []
        for i in range(len(st["items"])):
            a = got.get((st["id"], i))
            marks.append({"chosen": a["chosen"] if a else None, "correct": bool(a and a["correct"]),
                          "unsure": bool(a and a["unsure"])})
            n += 1
            nums.append(n)
            t = types.setdefault(st["subtype"], {"subtype": st["subtype"], "category": st["category"], "correct": 0, "total": 0})
            if a:
                t["total"] += 1
                t["correct"] += bool(a["correct"])
        review.append({**st, "marks": marks, "numbers": nums,
                       "missed": any((not m["correct"] or m["unsure"]) and m["chosen"] is not None for m in marks)})
    return {"id": cram["id"], "level": cram["level"], "topic": cram["topic"], "title": cram["title"],
            "size": cram["size"], "status": cram["status"], "created_at": cram["created_at"],
            "finished_at": cram["finished_at"], **sc, "types": list(types.values()), "review": review}


def end_cram(conn, cram, discard=False):
    """Finish a cram (keeps its answers) or discard it (as if it never happened). Questions still being
    written for it are cancelled: cram questions are never used outside their cram."""
    conn.execute("""UPDATE jobs SET status = 'cancelled', finished_at = datetime('now', 'localtime')
                    WHERE cram_id = ? AND status = 'pending'""", (cram["id"],))
    if discard:
        conn.execute("DELETE FROM answers WHERE cram_id = ?", (cram["id"],))
        conn.execute("UPDATE sets SET status = 'retired' WHERE cram_id = ? AND status IN ('cram', 'needs_audio')",
                     (cram["id"],))
        conn.execute("DELETE FROM crams WHERE id = ?", (cram["id"],))
    else:
        conn.execute("UPDATE crams SET status = 'done', finished_at = ? WHERE id = ?", (now(), cram["id"]))


def stats(conn, level):
    # "Correct" includes answers marked unsure: the mark only sends the question back for review.
    cats = {c: {"answered": 0, "correct": 0, "unsure": 0, "week_answered": 0, "week_correct": 0,
                "unseen": 0, "generating": 0} for c in CATEGORIES}
    week = (datetime.now() - timedelta(days=7)).strftime(FMT)
    for r in conn.execute(
            """SELECT s.category c, COUNT(*) n, SUM(a.correct) ok, SUM(a.unsure) uns,
                      SUM(a.answered_at >= ?) wn, SUM(a.answered_at >= ? AND a.correct) wok
               FROM answers a JOIN sets s ON s.id = a.set_id WHERE s.level = ? GROUP BY s.category""",
            (week, week, level)):
        if r["c"] in cats:
            cats[r["c"]].update(answered=r["n"], correct=r["ok"], unsure=r["uns"],
                                week_answered=r["wn"], week_correct=r["wok"])
    for r in conn.execute(
            """SELECT category c, COUNT(*) n FROM sets WHERE status = 'ready' AND level = ?
               AND id NOT IN (SELECT set_id FROM answers) GROUP BY category""", (level,)):
        if r["c"] in cats:
            cats[r["c"]]["unseen"] = r["n"]
    for r in conn.execute(
            """SELECT category c, SUM(count - made) n FROM jobs WHERE status IN ('pending', 'running')
               AND level = ? AND origin != 'cram' GROUP BY category""", (level,)):
        if r["c"] in cats:
            cats[r["c"]]["generating"] = r["n"]
    for r in conn.execute("SELECT category c, COUNT(*) n FROM sets WHERE status = 'needs_audio' AND level = ? "
                          "AND origin != 'cram' GROUP BY category", (level,)):
        if r["c"] in cats:
            cats[r["c"]]["generating"] += r["n"]
    today = datetime.now().strftime("%Y-%m-%d")
    t = conn.execute("""SELECT COUNT(*) n, SUM(a.correct) ok FROM answers a
                        JOIN sets s ON s.id = a.set_id WHERE a.answered_at >= ? AND s.level = ?""",
                     (today, level)).fetchone()
    mistakes = [dict(r) for r in conn.execute(
        """SELECT s.id, s.category, s.subtype, s.target, a.correct, a.unsure, a.answered_at
           FROM answers a JOIN sets s ON s.id = a.set_id
           WHERE (NOT a.correct OR a.unsure) AND s.level = ? ORDER BY a.id DESC LIMIT 25""", (level,))]
    # Same order the worker uses: running first, then mock/requests, then the current level, oldest first.
    queue = [dict(r) for r in conn.execute(
        """SELECT * FROM jobs WHERE status IN ('pending', 'running')
           ORDER BY status = 'running' DESC, origin NOT IN ('request', 'mock'), level IS NOT ?, id""", (level,))]
    recent = [dict(r) for r in conn.execute(
        "SELECT * FROM jobs WHERE status NOT IN ('pending', 'running') ORDER BY id DESC LIMIT 8")]
    audio_waiting = conn.execute("SELECT COUNT(*) FROM sets WHERE status = 'needs_audio'").fetchone()[0]
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM meta")}
    state = review_state(conn, level)
    return {"level": level, "levels": levels.LEVELS,
            "categories": cats, "today": {"answered": t["n"], "correct": t["ok"] or 0},
            "reviews_due": sum(1 for d, _, _ in state.values() if d), "reviews_waiting": len(state),
            "mistakes": mistakes, "queue": queue, "recent_jobs": recent, "audio_waiting": audio_waiting,
            "flagged": conn.execute("SELECT COUNT(*) FROM sets WHERE status = 'flagged' AND level = ?",
                                    (level,)).fetchone()[0],
            "worker_seen": meta.get("worker_seen"), "worker_note": meta.get("worker_note"),
            "auto_paused": meta.get("auto_paused") or "", "settings": store.get_settings(conn),
            "worker_warning": meta.get("worker_warning"),
            "engine": meta.get("engine"), "usage": json.loads(meta.get("usage") or "{}")}


def goals_view(conn, recap=False):
    """Weekly goals (Monday–Sunday, local time): this week's progress and pace, and last week's
    results. Pace = the share of the goal due by the end of today (rounded down), so a goal of
    25 expects 3 by Monday night and 25 by Sunday. recap=True adds last week's Anki activity
    when the Anki integration is on (it reads a copy of the collection, so only when asked)."""
    goals = store.get_goals(conn)
    now_dt = datetime.now()
    monday = (now_dt - timedelta(days=now_dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    weeks = {"this": (monday, monday + timedelta(days=7)), "last": (monday - timedelta(days=7), monday)}
    day = now_dt.weekday() + 1
    out = {"goals": goals, "on": any(goals.values()),
           "units": {g: unit for g, (_, unit) in store.GOALS.items()},
           "categories": {g: list(cats) for g, (cats, _) in store.GOALS.items()},
           "now": now_dt.strftime(FMT), "day": day}
    for key, (a, b) in weeks.items():
        counts = store.goal_counts(conn, a.strftime(FMT), b.strftime(FMT))
        w = {"start": a.strftime("%Y-%m-%d"), "end": (b - timedelta(days=1)).strftime("%Y-%m-%d"), "goals": {}}
        for g, target in goals.items():
            c = counts[g]
            item = {**c, "target": target}
            if target:
                if key == "this":
                    pace = target * day // 7
                    gap = max(pace - c["done"], 0)
                    if gap and store.GOALS[g][1] == "questions":
                        gap = min(max(-(-gap // 5) * 5, 5), target - c["done"])   # a round number, at least 5
                    item.update(pace=pace, behind=c["done"] < pace, suggest=gap)
                item["met"] = c["done"] >= target
            w["goals"][g] = item
        out[key] = w
    if recap and anki.configured():
        out["last"]["anki"] = anki.period(*weeks["last"])
    return out


def grammar_list(conn, level):
    """The level's grammar points with the student's results on each."""
    st = store.grammar_stats(conn)
    pages = {r[0] for r in conn.execute("SELECT point_id FROM grammar_pages WHERE status = 'done'")}
    return {"level": level, "points": [dict(p, stats=st.get(p["id"]), page=p["id"] in pages)
                                       for p in store.grammar_for(level)]}


def grammar_view(conn, pid):
    """One point: its data, results, explanation page (status) and the latest questions on it."""
    p = store.grammar_point(pid)
    if not p:
        return None
    page = conn.execute("SELECT status, content, error, note, previous FROM grammar_pages WHERE point_id = ?",
                        (pid,)).fetchone()
    recent = []
    for r in conn.execute("""SELECT s.id, s.subtype, s.data, a.item, a.correct, a.unsure, a.answered_at
                             FROM answers a JOIN sets s ON s.id = a.set_id WHERE s.grammar_id = ?
                             ORDER BY a.id DESC LIMIT 8""", (pid,)):
        it = json.loads(r["data"])["items"][r["item"]]
        recent.append({"set_id": r["id"], "subtype": r["subtype"], "question": it["question"],
                       "answer": it["options"][it["answer"]], "correct": bool(r["correct"]) and not r["unsure"],
                       "unsure": bool(r["unsure"]), "at": r["answered_at"]})
    return {"point": p, "stats": store.grammar_stats(conn).get(pid),
            "page": dict(page) if page else None, "recent": recent}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/", "/index.html", "/paper"):
            body = (HERE / ("paper.html" if url.path == "/paper" else "index.html")).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path.startswith("/static/") or url.path == "/favicon.ico":
            self.send_static("icon-32.png" if url.path == "/favicon.ico" else url.path[len("/static/"):])
        elif url.path.startswith("/audio/"):
            self.send_audio(url.path[len("/audio/"):])
        elif url.path == "/api/next":
            mode = q.get("mode", "mix")
            if mode not in CATEGORIES + ["mix", "review"]:
                return self.send_json({"error": "bad mode"}, 400)
            exclude = {int(x) for x in q.get("exclude", "").split(",") if x.isdigit()}
            with db() as conn:
                level = store.current_level(conn)
                if not level:
                    return self.send_json({"set": None, "need_level": True})
                touch(conn)
                s, msg = pick_next(conn, level, mode, exclude)
            self.send_json({"set": s, "message": msg})
        elif url.path == "/api/mock":
            with db() as conn:
                level = store.current_level(conn)
                if not level:
                    return self.send_json({"mock": None, "need_level": True})
                touch(conn)
                self.send_json(mock_view(conn, level))
        elif url.path == "/api/mock/paper":
            with db() as conn:
                # the running paper mock, or a finished one (?id=) to replay its listening or reprint it
                mock = (conn.execute("SELECT * FROM mocks WHERE id = ? AND status = 'done'", (int(q["id"]),)).fetchone()
                        if q.get("id", "").isdigit() else active_mock(conn))
                if not mock or not mock["paper"]:
                    return self.send_json({"error": "No paper mock is running."}, 404)
                touch(conn)
                furi = q.get("furi") if q.get("furi") in ("exam", "all", "none") else "exam"
                self.send_json(paper_view(conn, mock, furi, q.get("break") == "1"))
        elif url.path == "/api/mock/result":
            with db() as conn:
                r = mock_result(conn, int(q.get("id", 0)))
            self.send_json(r or {"error": "not found"}, 200 if r else 404)
        elif url.path == "/api/cram":
            with db() as conn:
                level = store.current_level(conn)
                if not level:
                    return self.send_json({"cram": None, "need_level": True})
                touch(conn)
                self.send_json(cram_view(conn, level))
        elif url.path == "/api/cram/result":
            with db() as conn:
                r = cram_result(conn, int(q.get("id", 0) or 0))
            self.send_json(r or {"error": "not found"}, 200 if r else 404)
        elif url.path == "/api/anki/today":
            # Optional Anki integration (ANKI_COLLECTION): reviews done in the current Anki day.
            self.send_json(anki.today())
        elif url.path == "/api/profile":
            with db() as conn:
                r = conn.execute("SELECT value FROM meta WHERE key = 'learner_profile'").fetchone()
            self.send_json({"text": r[0] if r else ""})
        elif url.path == "/api/ask":
            # One question to Claude (polled by the page until it is answered).
            with db() as conn:
                r = conn.execute("SELECT id, status, answer, error FROM asks WHERE id = ?",
                                 (int(q.get("id", 0) or 0),)).fetchone()
            self.send_json(dict(r) if r else {"error": "not found"}, 200 if r else 404)
        elif url.path == "/api/asks":
            # Earlier questions about this question, oldest first.
            with db() as conn:
                rows = conn.execute("""SELECT id, question, answer, status, error FROM asks WHERE set_id = ? AND item = ?
                                       ORDER BY id""", (int(q.get("set_id", 0) or 0), int(q.get("item", 0) or 0)))
                self.send_json({"asks": [dict(r) for r in rows]})
        elif url.path == "/api/settings":
            with db() as conn:
                self.send_json(store.get_settings(conn))
        elif url.path == "/api/grammar":
            with db() as conn:
                level = q.get("level") or store.current_level(conn)
                if level not in levels.LEVELS:
                    return self.send_json({"need_level": True})
                self.send_json(grammar_list(conn, level))
        elif url.path == "/api/grammar/point":
            with db() as conn:
                r = grammar_view(conn, q.get("id", ""))
            self.send_json(r or {"error": "not found"}, 200 if r else 404)
        elif url.path == "/api/goals":
            with db() as conn:
                self.send_json(goals_view(conn, q.get("recap") == "1"))
        elif url.path == "/api/stats":
            with db() as conn:
                self.send_json(stats(conn, store.current_level(conn)))
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self.read_json()
        except ValueError:
            return self.send_json({"error": "bad json"}, 400)
        with db() as conn:
            level = store.current_level(conn)
            if path in ("/api/mock/start", "/api/generate", "/api/cram/start") and not level:
                return self.send_json({"error": "Choose your JLPT level first."}, 409)
            if path == "/api/answer":
                row = conn.execute("SELECT data FROM sets WHERE id = ?", (body.get("set_id"),)).fetchone()
                if not row:
                    return self.send_json({"error": "no such set"}, 404)
                items = json.loads(row["data"])["items"]
                i = int(body.get("item", 0))
                if not 0 <= i < len(items):
                    return self.send_json({"error": "bad item"}, 400)
                chosen = body.get("chosen")
                correct = int(chosen == items[i]["answer"])
                cur = conn.execute("INSERT INTO answers (set_id, item, chosen, correct, unsure, mock_id, cram_id) "
                                   "VALUES (?,?,?,?,?,?,?)", (body["set_id"], i, chosen, correct,
                                                              int(bool(body.get("unsure"))), body.get("mock_id"),
                                                              body.get("cram_id")))
                touch(conn)
                self.send_json({"correct": bool(correct), "answer": items[i]["answer"], "answer_id": cur.lastrowid})
            elif path == "/api/undo":
                # Mis-tap: remove the answer just given (only the latest one, and only for a few minutes).
                n = conn.execute("""DELETE FROM answers WHERE id = ? AND id = (SELECT MAX(id) FROM answers)
                                    AND answered_at >= datetime('now', 'localtime', '-10 minutes')""",
                                 (body.get("answer_id"),)).rowcount
                self.send_json({"ok": bool(n)})
            elif path == "/api/level":
                new = str(body.get("level", "")).upper()
                if new not in levels.LEVELS:
                    return self.send_json({"error": "bad level"}, 400)
                if active_mock(conn):
                    return self.send_json({"error": "Finish or abandon the running mock exam first."}, 409)
                if active_cram(conn):
                    return self.send_json({"error": "Finish or discard the running cram first."}, 409)
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('level', ?)", (new,))
                # Automatic top-ups for the previous level are no longer wanted (requests still run).
                conn.execute("""UPDATE jobs SET status = 'cancelled', finished_at = datetime('now', 'localtime')
                                WHERE origin = 'auto' AND status = 'pending' AND level != ?""", (new,))
                touch(conn)
                self.send_json({"ok": True, "level": new})
            elif path == "/api/mock/start":
                if active_mock(conn):
                    return self.send_json({"error": "a mock is already running"}, 409)
                if active_cram(conn):
                    return self.send_json({"error": "Finish or discard your cram first (Cram page)."}, 409)
                if body.get("size") not in ("half", "full"):
                    return self.send_json({"error": "bad size"}, 400)
                start_mock(conn, level, body["size"], bool(body.get("paper")))
                touch(conn)
                self.send_json({"ok": True})
            elif path == "/api/mock/sheet":
                mock = active_mock(conn)
                if not mock or not mock["paper"]:
                    return self.send_json({"error": "No paper mock is running."}, 404)
                if not isinstance(body.get("answers"), dict):
                    return self.send_json({"error": "bad answers"}, 400)
                n = save_sheet(conn, mock, body["answers"], body.get("unsure") if isinstance(body.get("unsure"), list) else ())
                touch(conn)
                self.send_json({"ok": True, "saved": n})
            elif path in ("/api/mock/finish", "/api/mock/abandon"):
                mock = active_mock(conn)
                if not mock:
                    return self.send_json({"error": "no active mock"}, 404)
                if path.endswith("abandon") and body.get("discard"):
                    discard_mock(conn, mock)
                else:
                    end_mock(conn, mock, "done" if path.endswith("finish") else "abandoned")
                self.send_json({"ok": True, "id": mock["id"]})
            elif path == "/api/mock/delete":
                mock = conn.execute("SELECT * FROM mocks WHERE id = ? AND status != 'active'",
                                    (body.get("id"),)).fetchone()
                if not mock:
                    return self.send_json({"error": "no such finished mock"}, 404)
                discard_mock(conn, mock)
                self.send_json({"ok": True})
            elif path in ("/api/cram/start", "/api/cram/again"):
                if active_cram(conn):
                    return self.send_json({"error": "A cram is already running."}, 409)
                if active_mock(conn):
                    return self.send_json({"error": "Finish or stop the mock exam first."}, 409)
                if path.endswith("again"):
                    old = conn.execute("SELECT * FROM crams WHERE id = ?", (body.get("id"),)).fetchone()
                    if not old:
                        return self.send_json({"error": "no such cram"}, 404)
                    topic, size = old["topic"], old["size"]
                else:
                    topic, size = " ".join(str(body.get("topic", "")).split()), body.get("size")
                if not topic or len(topic) > TOPIC_MAX:
                    return self.send_json({"error": f"Type a topic (up to {TOPIC_MAX} characters)."}, 400)
                if size not in CRAM_SIZES:
                    return self.send_json({"error": "bad size"}, 400)
                conn.execute("INSERT INTO crams (level, topic, size) VALUES (?, ?, ?)", (level, topic, size))
                touch(conn)
                self.send_json({"ok": True})
            elif path == "/api/cram/retry":
                n = conn.execute("UPDATE crams SET status = 'planning', error = NULL WHERE status = 'failed'").rowcount
                self.send_json({"ok": bool(n)})
            elif path in ("/api/cram/finish", "/api/cram/discard"):
                cram = active_cram(conn)
                if not cram:
                    return self.send_json({"error": "no running cram"}, 404)
                end_cram(conn, cram, discard=path.endswith("discard"))
                self.send_json({"ok": True, "id": cram["id"]})
            elif path == "/api/cram/delete":
                cram = conn.execute("SELECT * FROM crams WHERE id = ? AND status = 'done'", (body.get("id"),)).fetchone()
                if not cram:
                    return self.send_json({"error": "no such finished cram"}, 404)
                end_cram(conn, cram, discard=True)
                self.send_json({"ok": True})
            elif path == "/api/profile":
                text = str(body.get("text", "")).strip()
                if len(text) > PROFILE_MAX:
                    return self.send_json({"error": f"Too long (max {PROFILE_MAX} characters)."}, 400)
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('learner_profile', ?)", (text,))
                self.send_json({"ok": True})
            elif path == "/api/settings":
                try:
                    self.send_json(store.save_settings(conn, body))
                except ValueError as exc:
                    return self.send_json({"error": str(exc)}, 400)
            elif path == "/api/goals":
                try:
                    store.save_goals(conn, body)
                except ValueError as exc:
                    return self.send_json({"error": str(exc)}, 400)
                self.send_json(goals_view(conn))
            elif path == "/api/ask":
                text = str(body.get("question", "")).strip()
                if not text:
                    return self.send_json({"error": "Write your question first."}, 400)
                if len(text) > ASK_MAX:
                    return self.send_json({"error": f"Too long (max {ASK_MAX} characters)."}, 400)
                row = conn.execute("SELECT data FROM sets WHERE id = ?", (body.get("set_id"),)).fetchone()
                item = int(body.get("item", 0) or 0)
                if not row or not 0 <= item < len(json.loads(row["data"])["items"]):
                    return self.send_json({"error": "no such question"}, 404)
                if conn.execute("SELECT COUNT(*) FROM asks WHERE status IN ('pending', 'running')").fetchone()[0] >= 3:
                    return self.send_json({"error": "Claude is still answering your earlier questions."}, 429)
                chosen = body.get("chosen")
                cur = conn.execute("INSERT INTO asks (set_id, item, chosen, question) VALUES (?, ?, ?, ?)",
                                   (body["set_id"], item, chosen if isinstance(chosen, int) else None, text))
                touch(conn)
                self.send_json({"id": cur.lastrowid})
            elif path == "/api/grammar/practice":
                # Practice recorded by another study tool: {point_id} or {form, level}, correct, optional
                # said / better / source. Counts in the grammar stats like an answer. Doesn't mark the app
                # as in use (no touch): it must not start question generation.
                pid = str(body.get("point_id") or "")
                if not store.grammar_point(pid):
                    form = str(body.get("form") or "")[:80]
                    lv = body.get("level") if body.get("level") in levels.LEVELS else None
                    pid = store.match_grammar(form, lv) if form else None
                if not pid:
                    return self.send_json({"error": "no matching grammar point"}, 404)
                clip = lambda k: (str(body[k])[:300] if body.get(k) else None)
                conn.execute("INSERT INTO grammar_practice (point_id, correct, said, better, source) VALUES (?, ?, ?, ?, ?)",
                             (pid, 1 if body.get("correct") else 0, clip("said"), clip("better"), clip("source")))
                self.send_json({"ok": True, "point_id": pid, "form": store.grammar_point(pid)["form"]})
            elif path == "/api/grammar/explain":
                # Queue the explanation page of a point (again, if it failed).
                pid = str(body.get("id", ""))
                if not store.grammar_point(pid):
                    return self.send_json({"error": "no such grammar point"}, 404)
                conn.execute("""INSERT INTO grammar_pages (point_id) VALUES (?) ON CONFLICT(point_id) DO UPDATE
                                SET status = 'pending', error = NULL WHERE status = 'failed'""", (pid,))
                self.send_json({"ok": True})
            elif path == "/api/grammar/rewrite":
                # Rewrite a written page: Claude gets the current text and the student's comment.
                pid, note = str(body.get("id", "")), str(body.get("note", "")).strip()[:NOTE_MAX]
                n = conn.execute("""UPDATE grammar_pages SET status = 'pending', error = NULL, note = ?, previous = content
                                    WHERE point_id = ? AND status = 'done'""", (note, pid)).rowcount
                if not n:
                    return self.send_json({"error": "This page is not written yet."}, 409)
                self.send_json({"ok": True})
            elif path == "/api/review/drop":
                # "Don't review again": the set leaves the review cycle for good (its answers stay in the stats).
                n = conn.execute("UPDATE sets SET no_review = 1 WHERE id = ?", (body.get("set_id"),)).rowcount
                self.send_json({"ok": bool(n)})
            elif path == "/api/review/drop_all":
                # Settings > "Clear all reviews": every set of the current level that is in the review
                # cycle leaves it for good, like "Don't review again" on each (answers stay in the stats).
                ids = list(review_state(conn, store.current_level(conn)))
                conn.executemany("UPDATE sets SET no_review = 1 WHERE id = ?", [(i,) for i in ids])
                self.send_json({"ok": True, "n": len(ids)})
            elif path == "/api/flag":
                conn.execute("UPDATE sets SET status = 'flagged', flag_note = ? WHERE id = ?",
                             (str(body.get("note", ""))[:500], body.get("set_id")))
                self.send_json({"ok": True})
            elif path == "/api/generate":
                cat = body.get("category")
                cats = CATEGORIES if cat == "mix" else [cat]
                if cat != "mix" and cat not in CATEGORIES:
                    return self.send_json({"error": "bad category"}, 400)
                count = max(1, min(30, int(body.get("count", 10))))
                focus = str(body.get("focus") or "").strip()[:500] or None
                gen_level = str(body.get("level") or level).upper()   # may differ from the level being studied
                if gen_level not in levels.LEVELS:
                    return self.send_json({"error": "bad level"}, 400)
                per = max(1, round(count / len(cats)))
                for c in cats:
                    conn.execute("INSERT INTO jobs (level, category, count, focus, origin) "
                                 "VALUES (?, ?, ?, ?, 'request')", (gen_level, c, per, focus))
                touch(conn)
                self.send_json({"ok": True})
            else:
                self.send_json({"error": "not found"}, 404)

    STATIC_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json"}

    def send_static(self, name):
        path = HERE / "static" / name
        ctype = self.STATIC_TYPES.get(path.suffix)
        if not re.fullmatch(r"[\w.-]+", name) or not ctype or not path.is_file():
            return self.send_json({"error": "not found"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "max-age=86400")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_audio(self, name):
        # iOS Safari only plays media served with Range support (206).
        if not re.fullmatch(r"[\w.-]+\.mp3", name) or not (AUDIO_DIR / name).is_file():
            return self.send_json({"error": "not found"}, 404)
        data = (AUDIO_DIR / name).read_bytes()
        size, start, end = len(data), 0, len(data) - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                start = int(m[1])
                end = min(int(m[2]), size - 1) if m[2] else size - 1
            else:
                start = max(0, size - int(m[2]))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "max-age=31536000, immutable")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(data[start:end + 1])


if __name__ == "__main__":
    store.init(DB_PATH)
    print(f"JStudy on :{PORT}")
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
