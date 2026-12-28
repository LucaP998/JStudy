#!/usr/bin/env python3
"""JStudy background worker (runs on the host, e.g. as a systemd user service,
because headless Claude needs the Claude Code login of the person running it).

Loop, every few seconds:
  1. Mock exam jobs and "Generate more" requests run first.
  2. While the student is studying (UI used in the last ACTIVE_WINDOW), or at
     any time if Settings say so, each category of the current JLPT level is
     topped up so there are always unseen questions. Every batch sees the student's recent mistakes, so new
     questions target exactly what went wrong.
  0. "Ask Claude" questions about an answered question are answered at once,
     in their own thread (they don't wait behind a batch of new questions).
  3. Listening sets get their audio from VOICEVOX (started on demand with
     docker compose, stopped again after ENGINE_IDLE of inactivity).

Claude runs with no tools, no MCP, no skills, from an empty directory. With a
Claude subscription login the calls count against that subscription's usage
limits; with an API key they are billed per token (the app shows a warning).

Machine settings come from the environment or the repo's .env file (see
.env.example); study settings (model, pause limits, ...) are edited in the app.

  worker.py            run forever (the service)
  worker.py --once     one pass, then exit (testing)
"""
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import math
import wave
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "app"))
import levels  # noqa: E402
import paper   # noqa: E402
import store   # noqa: E402


def load_env(path):
    """Minimal .env reader (KEY=value lines); real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.split(" #")[0].strip().strip('"').strip("'"))


load_env(ROOT / ".env")

DB_PATH = Path(os.environ.get("JSTUDY_DB", ROOT / "data" / "jstudy.db"))
AUDIO_DIR = DB_PATH.parent / "audio"
COMPOSE = ROOT / "compose.yaml"
CLAUDE_CWD = HERE / "claude_cwd"     # empty dir: no project files/instructions loaded
CLAUDE = (os.environ.get("JSTUDY_CLAUDE_BIN") or shutil.which("claude")
          or str(Path.home() / ".local" / "bin" / "claude"))
DOCKER = shutil.which("docker") or "docker"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
VOICEVOX = os.environ.get("JSTUDY_VOICEVOX_URL", "http://127.0.0.1:50021").rstrip("/")
MANAGE_VOICEVOX = os.environ.get("JSTUDY_MANAGE_VOICEVOX", "1") != "0"   # start/stop it with docker compose

CLAUDE_TIMEOUT = 600
CLAUDE_LOCKDOWN = [
    "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
    "--disallowedTools", "Bash,Edit,Write,Read,NotebookEdit,WebFetch,WebSearch,Agent,Skill",
    "--permission-mode", "default", "--no-session-persistence",
]

POLL = 5                                  # seconds between passes
MIN_PAUSE = 1                             # seconds between passes even when busy: a pass that keeps
                                          # finding "work" without doing any cannot become a busy loop
ACTIVE_WINDOW = timedelta(minutes=45)     # "studying" = UI used within this window
ENGINE_IDLE = timedelta(minutes=10)       # stop VOICEVOX after this long unused
AUTH_CHECK_EVERY = 3600                   # seconds between Claude login checks
# Per category: sets per Claude call, and auto top-up (refill to `fill` when
# fewer than `low` unseen + in-progress sets remain).
BATCH = {"vocab": 6, "grammar": 6, "order": 5, "textgrammar": 1, "reading": 2, "listening": 4}
TOPUP = {"vocab": (8, 14), "grammar": (5, 10), "order": (4, 8), "textgrammar": (1, 2),
         "reading": (2, 4), "listening": (5, 10)}
USAGE_MAX_AGE = timedelta(minutes=10)     # refresh the usage reading this often while studying
RECENT_MISTAKES = 8                       # mistakes shown to Claude per batch (distinct targets)
REPRACTICE = 2                            # newer sets per missed target before it stops being re-practised
AVOID_TARGETS = 150                       # recent targets Claude should not repeat
# Grammar point steering (app/grammar/points.json): ordinary grammar / sentence-order batches get a weighted
# random pick of the level's points (never tested > often missed > not seen for a while). Mock and cram jobs,
# and requests with a focus, are never steered; mocks also skip steered sets (server.assemble). An automatic
# batch is not steered either while fewer neutral sets are ready than a full mock needs (mock_reserve_low).
STEER_EXTRA = 4                           # candidates offered beyond the number of sets asked for
STEER_RECENT = 40                         # points of this many latest sets (and of unseen sets) are left out

# VOICEVOX voices (speaker style ids). Narrator: No.7 アナウンス.
NARRATOR = 30
MALE = [13, 11, 21]       # 青山龍星, 玄野武宏, 剣崎雌雄
FEMALE = [14, 20, 10]     # 冥鳴ひまり, もち子さん, 雨晴はう
PAUSE_LINE, PAUSE_BLOCK = 0.6, 1.4        # seconds of silence between lines / sections
# Spoken options (概要理解, 即時応答…), timed like the official N2 sample audio: the number, ~1 s, the option,
# ~2 s before the next number; ~2 s before the first number (~3 s after a 即時応答 statement).
OPTION_AFTER_NUMBER, OPTION_AFTER = 1.0, 2.0
BEFORE_OPTIONS = {"即時応答": 3.0}
BEFORE_OPTIONS_DEFAULT = 2.0
# Speaking speed per level, in mora per second from a speaker's first to last sound (short pauses inside
# a turn included). Measured means of the official JLPT practice audio (Yoshimura et al., JSiSE 2023:
# N1 7.07, N2 6.76, N3 6.15, N4 5.59, N5 5.05) plus 5%, so practice is a little harder than the exam.
# make_audio scales each set's speech to this (VOICEVOX at 1.0 is ~7 mora/s, i.e. N1 speed).
LEVEL_RATE = {"N1": 7.4, "N2": 7.1, "N3": 6.45, "N4": 5.85, "N5": 5.3}

# Format rules per category (the same at every level; the level's subtypes,
# lengths and shares are added from app/levels.py).
CATEGORY_RULES = {
    "vocab": """Category: 語彙 (vocabulary). Each set has exactly one item. Subtypes (use the exact name as the
subtype field):""",
    "grammar": """Category: 文法 (grammar form). Each set has exactly one item. Cover a wide range of the level's
grammar points. Subtypes (exact name as the subtype field):""",
    "order": """Category: 文の組み立て (sentence ordering). Each set has exactly one item.
The question is a sentence with four blanks written ＿＿＿ and one of them marked ★,
for example: 「この[店|みせ]は ＿＿＿ ＿＿＿ ★ ＿＿＿ [人気|にんき]がある。」 (the ★ may be any
of the four positions). The 4 options are the four chunks (in any order); `answer` is the
chunk that goes in the ★ position. The explanation must write out the full correct sentence
(do not refer to option numbers).
ONE order only: the four chunks must fit together in exactly one natural, grammatical order, as on
the real exam. Do not use a chunk that could also sit somewhere else, such as a free-floating adverb
(実際に, もっと, ちゃんと, ずっと…) or a time/place phrase that could modify more than one word:
「[料理|りょうり]が / [実際|じっさい]に / おいしい / かどうかは」 fails, because 実際に can go before おいしい or
before the verb that follows. Tie each chunk grammatically to its neighbours (particles, conjugated
endings, set patterns). Before finishing, try the other orders of the four chunks: if any other order
is also acceptable Japanese, or puts a different chunk in the ★ position, rewrite the item.
Subtypes (exact name as the subtype field):""",
    "textgrammar": """Category: 文章の文法 (text grammar). One set = a passage (a student's essay, a letter,
a blog post) put in `passage`, with blanks marked （1）（2）… in the text. One item per blank, in
order; each item's `question` is just the blank label, e.g. 「（1）」. Test connectives (しかし,
それで, つまり), demonstratives (この/その/あの/そういう), sentence-final forms and grammar in
context. Subtypes (exact name as the subtype field):""",
    "reading": """Category: 読解 (reading). Use \\n line breaks inside `passage`. Use realistic traps
(e.g. 〜そうになった = almost happened, negatives, conditions that only apply to some people).
Subtypes (exact name as the subtype field):""",
    "listening": """Category: 聴解 (listening). The student hears `script` as audio (VOICEVOX TTS) and does NOT
see it until after answering. Script lines: speaker "N" = exam narrator, "M" = man, "F" = woman.
Natural spoken Japanese for the level (casual forms between friends, polite forms at work and
shops, fillers like えっと, あのう, そうですね; never うーん, which the voice engine can't say naturally:
use えっと or そうだなあ instead), realistic distractors (plans that change during
the conversation, things mentioned but not the answer). Each set has ONE item; its `question` is
the question as the narrator says it (for 即時応答: 「[最|もっと]もよい[返事|へんじ]を[選|えら]んでください。」).
Subtypes (exact name as the subtype field):""",
}

# Extra rules for N2/N1, where the real papers are harder than plain everyday Japanese. Found by comparing
# JStudy's N2 sets with a commercial prep book's practice tests (2026-12-09): lengths and formats matched,
# but JStudy's essays were plain everyday texts and its grammar options four unrelated forms. Aim: the
# real exam (prep books run a little harder still).
UPPER_LEVELS = ("N2", "N1")
UPPER_RULES = {
    "reading": """# Text style at this level (important)
Medium and long texts (内容理解（中文）, 内容理解（長文）, 主張理解（長文）, 統合理解) read like excerpts from
published Japanese essays, critiques and newspaper columns (評論・随筆・コラム), as the real papers use: an
author developing an argument about an abstract or social theme (how people relate to each other, work,
language, technology, education, culture, the way society judges things), not a diary-like anecdote with a
moral at the end. Written register (だ・である), many Sino-Japanese words (漢語) and abstract nouns of the
level, some longer sentences with embedded clauses, a line of reasoning the student must follow
(claim, contrast, concession, conclusion). A personal episode may open the text but serves the argument.
Words clearly above the level that the text needs: mark them （注1）（注2） in the text and explain them
under it, separated by a line, e.g. 「（注1）[一概|いちがい]に：…」. At most 3 notes per text. You may end a long text
with an invented source line in parentheses (author, book title) like the real papers, never a real author.
Questions ask about the author's reasoning: why the author says something, what a 【 】-marked phrase
means in context, what the author thinks; wrong options repeat words of the text with a twisted meaning,
state a common-sense view the author doesn't hold, or overgeneralise. Short texts (notices, emails, memos)
and 情報検索 keep their practical forms.""",
    "grammar": """# Option design at this level (important)
Mix three kinds of items, roughly evenly:
1. Four different grammar forms, only one fits (the classic kind).
2. Near-miss options: variants of the same form or family that differ in one element, so the student must
   know the exact shape and nuance, e.g. 〜ないことには / 〜ないことはない / 〜ないものでもない / 〜ないではいられない,
   or the same expression with the particle or conjugation changed. Only one is correct here.
3. Whole-phrase options where the student picks the clause that fits a grammar point already in the
   sentence (e.g. the sentence has 〜からには and the options are four continuations, only one natural with
   it), or keigo items whose options combine 尊敬語/謙譲語 with a second element, so the direction (who does
   what for whom) decides the answer.
Every option must be real, grammatical Japanese on its own; only the fit with this sentence decides.""",
}

# Passages (reading, text grammar). Each Claude call starts fresh and drifts back to the same few
# stories ("I stopped looking at my phone", "a kind stranger showed me the way"), so every set gets
# a topic area and a kind of text picked here at random, like the variety of real JLPT papers.
PASSAGE_CATEGORIES = ("reading", "textgrammar")
RECENT_PASSAGES = 15                      # recent passages shown to Claude as "don't write these again"
RECENT_SEEN = 30                          # + passages/conversations the student answered lately, any level
TOPICS = [
    "animals or pets", "plants, trees or gardening", "weather, seasons or climate", "the human body or sleep",
    "food, cooking or eating habits", "a traditional Japanese custom or festival", "language or words",
    "a hobby (music, sport, crafts, games…)", "school, studying or exams", "a part-time job or the workplace",
    "a company, shop or product", "money, saving or prices", "housing, neighbours or the local community",
    "transport, roads or cycling", "travel or tourism", "health, exercise or a doctor's advice",
    "a research finding or survey result", "how something works or how it is made", "history of an everyday object",
    "children, parents or grandparents", "friendship or a misunderstanding between people", "shopping or advertising",
    "the environment, waste or recycling", "a town, village or region of Japan", "museums, libraries or public services",
    "rules, manners or etiquette", "time, schedules or being late", "colours, shapes or design",
    "memory, habits or how people learn", "jobs and careers", "volunteering or helping others",
    "an event, competition or club", "the news, media or a TV programme", "science in daily life",
]
TEXT_TYPES = [   # for 内容理解 (中文/長文) and similar essay-type passages; 説明文 twice = more often
    "説明文: explains a fact, custom, research result or how something works, in a neutral tone (no personal story)",
    "説明文: explains a fact, custom, research result or how something works, in a neutral tone (no personal story)",
    "随筆: the writer's own experience and what they came to think about it",
    "意見文: the writer argues an opinion with reasons and examples",
    "a column or letter written to readers of a magazine or newsletter, giving information or advice",
]
# Listening: a scene per set (who talks, where). Work and school are listed twice because real papers
# use them most, but not for every dialogue.
LISTENING_SCENES = [
    "at work: colleagues, or a boss and a staff member", "at work: colleagues, or a boss and a staff member",
    "at a university or school: students, or a teacher and a student",
    "at a university or school: students, or a teacher and a student",
    "at home: family members (couple, parent and child, siblings)", "two friends making plans or chatting",
    "a shop, restaurant or hair salon: staff and a customer", "a phone call (to a shop, clinic, hotel, office or friend)",
    "a station, airport or travel information desk", "a hospital, clinic or pharmacy",
    "a city office, post office, bank or library counter", "neighbours, or someone and their landlord",
    "a club, sports team, class or hobby group", "a hotel, inn or tourist spot",
    "a part-time job: the manager and a worker", "an announcement, radio or TV talk, guide or speech to a group",
]
VARIED_CATEGORIES = PASSAGE_CATEGORIES + ("listening",)

SCHEMA_JSON = {
    "type": "object",
    "properties": {"sets": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "subtype": {"type": "string"},
            "target": {"type": "string"},
            "grammar_id": {"type": "string"},
            "passage": {"type": "string"},
            "script": {"type": "array", "items": {
                "type": "object",
                "properties": {"speaker": {"type": "string", "enum": ["N", "M", "F"]},
                               "text": {"type": "string"}},
                "required": ["speaker", "text"]}},
            "items": {"type": "array", "minItems": 1, "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 4},
                    "answer": {"type": "integer"},
                    "audio_options": {"type": "boolean"},
                    "explanation": {"type": "string"}},
                "required": ["question", "options", "answer", "explanation"]}}},
        "required": ["subtype", "target", "items"]}}},
    "required": ["sets"],
}

# Cram planner: which question types can practise the student's topic, and how many sets of each.
CRAM_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "plan": {"type": "array", "items": {
            "type": "object",
            "properties": {"category": {"type": "string", "enum": list(levels.CATEGORIES)},
                           "subtype": {"type": "string"}, "sets": {"type": "integer", "minimum": 1},
                           "angle": {"type": "string"}},
            "required": ["category", "subtype", "sets", "angle"]}}},
    "required": ["title", "plan"],
}
CRAM_TYPES_MAX = 7                        # question types per cram

RUBY = re.compile(r"\[([^|\]]+)\|[^\]]+\]")
RUBY_PAIR = re.compile(r"\[([^|\]]+)\|([^\]]+)\]")
TIME_FMT = "%Y-%m-%d %H:%M:%S"


def plain(text):
    return RUBY.sub(r"\1", text)


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def db():
    return store.connect(DB_PATH)


def set_meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
    conn.commit()


def get_meta(conn, key):
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r[0] if r else None


def import_env_settings(conn):
    """Older installs set the model and the 5-hour pause in .env (JSTUDY_MODEL,
    JSTUDY_AUTO_PAUSE); the app now edits them. Carry them over once."""
    if get_meta(conn, "settings") is not None:
        return
    raw = {}
    if os.environ.get("JSTUDY_MODEL"):
        raw["model"] = os.environ["JSTUDY_MODEL"].strip().lower()
    if os.environ.get("JSTUDY_AUTO_PAUSE"):
        try:
            raw["pause_5h"] = round(float(os.environ["JSTUDY_AUTO_PAUSE"]) * 100)
        except ValueError:
            pass
    if raw:
        try:
            store.save_settings(conn, raw)
            conn.commit()
            log(f"imported settings from .env: {raw}")
        except ValueError as exc:
            log(f"ignored .env settings ({exc})")


def import_learner_file(conn):
    """Older installs kept the learner profile in worker/learner.md; the app now edits it
    (meta 'learner_profile'). Copy the file in once, if the app has no profile yet."""
    f = HERE / "learner.md"
    if get_meta(conn, "learner_profile") is None and f.is_file() and f.read_text().strip():
        text = f.read_text().strip()
        if text.startswith("# "):             # drop the template's "# About the student" title
            text = text.split("\n", 1)[-1].strip()
        set_meta(conn, "learner_profile", text)
        log("imported worker/learner.md into the app's learner profile")


# ---------------------------------------------------------------- claude

def claude_call(prompt, model, schema=None):
    """Headless Claude in stream-json mode, so the rate_limit_event (the
    subscription's 5-hour / weekly usage) comes back too. Returns the result
    message; the usage reading is saved to meta 'usage' for the dashboard."""
    cmd = [CLAUDE, "-p", "--model", model, *CLAUDE_LOCKDOWN, "--output-format", "stream-json", "--verbose"]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    CLAUDE_CWD.mkdir(exist_ok=True)
    proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                          timeout=CLAUDE_TIMEOUT, cwd=CLAUDE_CWD)
    result = None
    for line in proc.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") == "rate_limit_event":
            save_usage(msg.get("rate_limit_info") or {})
        elif msg.get("type") == "result":
            result = msg
    if result is None:
        raise RuntimeError(f"claude exit {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}")
    if proc.returncode != 0 or result.get("is_error"):
        raise RuntimeError(str(result.get("result") or proc.stderr)[:300])
    return result


def run_claude(prompt, model):
    result = claude_call(prompt, model, SCHEMA_JSON).get("structured_output")
    if not isinstance(result, dict) or not isinstance(result.get("sets"), list):
        raise RuntimeError("no structured output")
    return result["sets"]


def check_auth(conn):
    """Warn in the app when Claude Code is not logged in, or is logged in with
    an API key (every question is then billed per token)."""
    last = float(get_meta(conn, "auth_checked") or 0)
    if time.time() - last < AUTH_CHECK_EVERY:
        return
    set_meta(conn, "auth_checked", str(time.time()))
    warning = ""
    try:
        out = subprocess.run([CLAUDE, "auth", "status"], capture_output=True, text=True, timeout=60)
        info = json.loads(out.stdout or "{}")
        if not info.get("loggedIn"):
            warning = "Claude Code is not logged in on the server: run `claude` once and log in."
        elif info.get("authMethod") != "claude.ai" or os.environ.get("ANTHROPIC_API_KEY"):
            warning = ("Claude Code uses an API key here, so every generated question is billed per token. "
                       "Log in with a Claude subscription to use its usage limits instead.")
    except Exception as exc:  # old CLI without `auth status`, or not installed
        warning = f"Could not check the Claude login ({str(exc)[:120]})."
    if warning:
        log("warning: " + warning)
    set_meta(conn, "worker_warning", warning)


def save_usage(info):
    windows = info.get("unifiedWindows") or {}
    usage = {k: {"used": w.get("utilization"), "resets_at": w.get("resetsAt"), "status": w.get("status")}
             for k, w in windows.items()}
    if not usage and info.get("rateLimitType"):       # older event shape
        usage = {info["rateLimitType"]: {"used": info.get("utilization"), "resets_at": info.get("resetsAt"),
                                         "status": info.get("status")}}
    if usage:
        usage["checked_at"] = int(time.time())
        conn = db()
        set_meta(conn, "usage", json.dumps(usage))
        conn.close()


def usage_reading(conn):
    try:
        return json.loads(get_meta(conn, "usage") or "{}")
    except ValueError:
        return {}


def refresh_usage(conn):
    """While studying, keep the dashboard's usage reading fresh (it also moves
    with the user's other Claude sessions) with a tiny Haiku call. Only
    subscription logins report usage; with an API key this is skipped."""
    if get_meta(conn, "worker_warning"):
        return
    checked = usage_reading(conn).get("checked_at", 0)
    if time.time() - checked < USAGE_MAX_AGE.total_seconds():
        return
    try:
        claude_call("Reply with just: ok", "haiku")
    except Exception as exc:
        log(f"usage refresh failed: {exc}")
    u = usage_reading(conn)
    if time.time() - u.get("checked_at", 0) >= USAGE_MAX_AGE.total_seconds():
        u["checked_at"] = int(time.time())       # no reading came back: don't retry every pass
        set_meta(conn, "usage", json.dumps(u))


def auto_paused(conn, settings):
    """Why automatic questions are paused ("" = not paused): a usage window is above
    the limit chosen in Settings."""
    u = usage_reading(conn)
    for key, setting, name in (("five_hour", "pause_5h", "5-hour"), ("seven_day", "pause_week", "weekly")):
        limit, w = settings[setting], u.get(key) or {}
        used, resets = w.get("used"), w.get("resets_at") or 0
        if limit is not None and used is not None and used * 100 >= limit and time.time() < resets:
            at = datetime.fromtimestamp(resets).strftime("%a %H:%M" if key == "seven_day" else "%H:%M")
            return (f"Automatic questions paused: Claude {name} usage is {used:.0%}, above your "
                    f"{limit}% limit (resets {at}). Your own requests and mock exams still run.")
    return ""


# ------------------------------------------------------------- ask Claude

ASK_PROMPT = """You are a friendly, precise Japanese teacher. A student preparing for the JLPT {level} has just
answered the practice question below in a study app and asks you about it. Answer their question.

- Reply in the language the student writes in. Be concise: usually 3–8 sentences; longer only if they ask
  for a detailed explanation. Give the reading and meaning of the Japanese words you discuss.
- Plain text only: no markdown headings, bold, tables or code. Short paragraphs separated by a blank line;
  simple "- " lists are fine.
- Write furigana with the markup [漢字|かんじ], one word per bracket, okurigana outside: [食|た]べる.
- The options are numbered 1–4 in the order the student saw them; quote the option text as well.
- The question was written by an AI and can be wrong. If the student points out a problem (two correct
  options, a wrong answer key, unnatural Japanese), check it honestly. If they are right, say so plainly
  and suggest they use "Report a problem with this question".
- Stay on this question and on Japanese; politely decline anything unrelated."""


def ask_context(s, item, chosen):
    data = json.loads(s["data"])
    it = data["items"][item]
    lines = [f"Section: {s['category']} / {s['subtype']}"]
    if data.get("passage"):
        lines.append("Passage:\n" + data["passage"])
    if data.get("script"):
        who = {"N": "Narrator", "M": "Man", "F": "Woman"}
        lines.append("Listening script (the student heard this as audio):\n"
                     + "\n".join(f"{who.get(l['speaker'], l['speaker'])}: {l['text']}" for l in data["script"]))
    lines.append(f"Question: {it['question']}")
    lines.append("Options:\n" + "\n".join(f"{i + 1}. {o}" for i, o in enumerate(it["options"])))
    lines.append(f"Correct answer: {it['answer'] + 1}. {it['options'][it['answer']]}")
    if chosen is not None and 0 <= chosen < len(it["options"]):
        lines.append(f"The student chose: {chosen + 1}. {it['options'][chosen]}"
                     + (" (correct)" if chosen == it["answer"] else " (wrong)"))
    lines.append(f"Explanation the app showed: {it['explanation']}")
    return "\n\n".join(lines)


def answer_ask(conn, ask):
    s = conn.execute("SELECT * FROM sets WHERE id = ?", (ask["set_id"],)).fetchone()
    earlier = conn.execute("""SELECT question, answer FROM asks WHERE set_id = ? AND item = ? AND id < ?
                              AND status = 'done' ORDER BY id DESC LIMIT 6""",
                           (ask["set_id"], ask["item"], ask["id"])).fetchall()[::-1]
    parts = [ASK_PROMPT.replace("{level}", s["level"] or ""), "# The question\n" + ask_context(s, ask["item"], ask["chosen"])]
    if earlier:
        parts.append("# Earlier in this conversation\n" + "\n\n".join(f"Student: {e['question']}\nYou: {e['answer']}"
                                                                     for e in earlier))
    parts.append("# The student's question\n" + ask["question"])
    result = claude_call("\n\n".join(parts), store.get_settings(conn)["model"])
    text = str(result.get("result") or "").strip()
    if not text:
        raise RuntimeError("empty answer")
    return text


GRAMMAR_PAGE_PROMPT = """You are a precise, friendly Japanese teacher writing one entry of a grammar reference in a JLPT
study app, for a student preparing for the JLPT {levels}. The entry is about this grammar point:

{point}

Write the entry in English, with Japanese examples. Sections, each starting with its title alone on a line:
Meaning
How to form it (what it attaches to: verb form, noun, adjective…; a compact list)
Nuance and usage (register: spoken or written, formal or casual; typical situations; what it implies)
Examples (4–5 natural example sentences at the level, each followed by its English translation on the next line)
Similar grammar (the points students confuse it with, and exactly how each one differs)
On the exam (the traps JLPT questions use with this point: typical wrong options, what to look for)

- Plain text only: no markdown headings, bold, tables or code. Short paragraphs separated by a blank line;
  simple "- " lists are fine.
- Write furigana with the markup [漢字|かんじ], one word per bracket, okurigana outside: [食|た]べる. Give furigana
  to kanji above the level.
- Be accurate: if usage varies or a source disagrees, say so briefly rather than inventing a rule.
- About 250–450 words. Output only the entry."""


REWRITE_NOTE = """# Rewrite
This entry already exists (below). The student asked for a new version{why}. Write the whole entry again in
the same format: fix what the comment points out, check every rule, form and example sentence again, keep
what was right, and do not repeat the mistake.

## The current entry
{previous}"""


def write_grammar_page(conn, pid):
    p = store.grammar_point(pid)
    if not p:
        raise RuntimeError("unknown grammar point")
    point = (f"{p['form']}" + (f" (forms: {', '.join(p['variants'])})" if p["variants"] else "")
             + f"\nShort meaning in the app's list: {p['meaning']}")
    prompt = GRAMMAR_PAGE_PROMPT.replace("{levels}", "/".join(p["levels"])).replace("{point}", point)
    page = conn.execute("SELECT note, previous FROM grammar_pages WHERE point_id = ?", (pid,)).fetchone()
    if page and page["previous"]:
        why = f", with this comment: \"{page['note']}\"" if page["note"] else " (no comment given)"
        prompt += "\n\n" + REWRITE_NOTE.replace("{why}", why).replace("{previous}", page["previous"])
    text = str(claude_call(prompt, store.get_settings(conn)["model"]).get("result") or "").strip()
    if not text:
        raise RuntimeError("empty page")
    return text


def grammar_page_step(conn):
    """Write one pending grammar encyclopedia page, if any. Returns True if it did something."""
    page = conn.execute("SELECT point_id FROM grammar_pages WHERE status = 'pending' ORDER BY created_at LIMIT 1").fetchone()
    if not page:
        return False
    pid = page["point_id"]
    conn.execute("UPDATE grammar_pages SET status = 'running' WHERE point_id = ?", (pid,))
    conn.commit()
    t0 = time.time()
    try:
        text = write_grammar_page(conn, pid)
        conn.execute("""UPDATE grammar_pages SET status = 'done', content = ?, error = NULL,
                        written_at = datetime('now', 'localtime') WHERE point_id = ?""", (text, pid))
        log(f"grammar page {pid}: written in {time.time() - t0:.0f}s")
    except Exception as exc:
        conn.execute("UPDATE grammar_pages SET status = 'failed', error = ? WHERE point_id = ?", (str(exc)[:300], pid))
        log(f"grammar page {pid}: failed ({exc})")
    conn.commit()
    return True


def ask_loop():
    """Thread: answer pending "Ask Claude" questions, oldest first, then write requested grammar pages."""
    conn = db()
    conn.execute("UPDATE asks SET status = 'pending' WHERE status = 'running'")   # interrupted by a restart
    conn.execute("UPDATE grammar_pages SET status = 'pending' WHERE status = 'running'")
    conn.commit()
    while True:
        try:
            ask = conn.execute("SELECT * FROM asks WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
            if not ask:
                if not grammar_page_step(conn):
                    time.sleep(1)
                continue
            conn.execute("UPDATE asks SET status = 'running' WHERE id = ?", (ask["id"],))
            conn.commit()
            t0 = time.time()
            try:
                text = answer_ask(conn, ask)
                conn.execute("""UPDATE asks SET status = 'done', answer = ?, answered_at = datetime('now', 'localtime')
                                WHERE id = ?""", (text, ask["id"]))
                log(f"ask {ask['id']}: answered in {time.time() - t0:.0f}s")
            except Exception as exc:
                conn.execute("UPDATE asks SET status = 'failed', error = ? WHERE id = ?", (str(exc)[:300], ask["id"]))
                log(f"ask {ask['id']}: failed ({exc})")
            conn.commit()
        except Exception as exc:
            log(f"ask loop error: {exc}")
            time.sleep(5)


# ---------------------------------------------------------------- generation

def recent_mistakes(conn, level, category):
    """Recent wrong/unsure answers whose target has not yet been re-practised
    enough: once REPRACTICE newer sets test the same target, it is left out
    (otherwise every batch keeps re-testing the same few words)."""
    rows = conn.execute(
        """SELECT s.subtype, s.target, s.data, a.item, a.chosen, a.correct, a.unsure,
                  (SELECT COUNT(*) FROM sets s2 WHERE s2.target = s.target AND s2.id > a.set_id
                   AND s2.level = s.level AND s2.status != 'retired') AS newer
           FROM answers a JOIN sets s ON s.id = a.set_id
           WHERE s.level = ? AND s.category = ? AND (NOT a.correct OR a.unsure)
           ORDER BY a.id DESC LIMIT 60""", (level, category)).fetchall()
    seen, kept = set(), []
    for r in rows:
        if r["target"] in seen or r["newer"] >= REPRACTICE:
            continue
        seen.add(r["target"])
        kept.append(r)
    out = []
    for r in kept[:RECENT_MISTAKES]:
        it = json.loads(r["data"])["items"][r["item"]]
        chosen = it["options"][r["chosen"]] if r["chosen"] is not None and r["chosen"] < len(it["options"]) else "?"
        status = "correct but unsure" if r["correct"] else f"WRONG, chose 「{plain(chosen)}」"
        out.append(f"- [{r['subtype']}] target {r['target']}: 「{plain(it['question'])}」 "
                   f"answer 「{plain(it['options'][it['answer']])}」, {status}")
    return out


def variety_briefs(conn, level, category, n):
    """Prompt section that gives every passage or listening set its own random topic area (plus a kind of
    text, or a scene), and lists the recent ones so their stories, themes and lessons are not written again."""
    lines = []
    for i, topic in enumerate(random.sample(TOPICS, min(n, len(TOPICS))), 1):
        if category == "reading":
            extra = f"; if it is an essay-type passage (中文, 長文 and similar): {random.choice(TEXT_TYPES)}"
        elif category == "listening":
            extra = f"; scene: {random.choice(LISTENING_SCENES)}"
        else:
            extra = ""
        lines.append(f"- Set {i}: topic area 「{topic}」{extra}")
    if category == "listening":
        how = ("Set each conversation in its scene and let it be about its topic area (for 即時応答, the one line "
               "fits the scene). Vary the speakers' relationship and politeness the way real papers do.")
    else:
        how = ("Write each set about its topic area. Notices, emails, memos and information sheets keep their own "
               "forms, about that topic. Not every text needs a personal story or a life lesson.")
    out = ("# Topic of each set (required, for variety like real JLPT papers)\n" + "\n".join(lines) + "\n" + how
           + " Stay at the difficulty of the level and choose a concrete, fresh angle. Avoid overused stock plots: "
             "a kind stranger helping someone who is lost, \"I stopped looking at my smartphone and noticed the "
             "world\", paper vs digital, \"I started a new hobby last year\". Vary names of people, towns, shops and "
             "organisations too (not always the same みどり市, さくら区 or 田中さん).")
    # The latest sets of this level and category, plus the texts the student has answered lately at ANY
    # level and in any passage category (a story they met at N3 must not come back at N2).
    rows = conn.execute("SELECT id, target, data FROM sets WHERE level = ? AND category = ? ORDER BY id DESC LIMIT ?",
                        (level, category, RECENT_PASSAGES)).fetchall()
    marks = ",".join("?" * len(VARIED_CATEGORIES))
    rows += conn.execute(f"""SELECT s.id, s.target, s.data FROM sets s WHERE s.category IN ({marks})
                             AND s.id IN (SELECT set_id FROM answers ORDER BY id DESC LIMIT 400)
                             ORDER BY s.id DESC LIMIT ?""", (*VARIED_CATEGORIES, RECENT_SEEN)).fetchall()
    recent = []
    for r in {r["id"]: r for r in rows}.values():
        d = json.loads(r["data"])
        text = d.get("passage") or " / ".join(l["text"] for l in d.get("script") or [] if l.get("speaker") != "N")
        recent.append(f"- {r['target']}: {plain(text).replace(chr(10), ' ')[:90]}…")
    if recent:
        out += ("\n\n# Texts the student has already met or that exist already (do NOT write another one with a "
                "similar story, situation, theme, object or conclusion)\n" + "\n".join(recent))
    return out


def pick_grammar_points(conn, level, k):
    """k grammar points of the level, drawn at random with weights: never tested 3; tested ones
    0.5 + 3 × (smoothed) error rate + up to 1 for the time since last seen (full after 30 days).
    Points of unseen sets and of the latest sets are left out, so a batch brings new ones."""
    marks = ",".join("?" * len(store.GRAMMAR_CATEGORIES))
    busy = {r[0] for r in conn.execute(
        f"""SELECT grammar_id FROM sets WHERE grammar_id IS NOT NULL AND category IN ({marks}) AND (
              id IN (SELECT id FROM sets WHERE category IN ({marks}) ORDER BY id DESC LIMIT ?)
              OR (status IN ('ready', 'needs_audio') AND id NOT IN (SELECT set_id FROM answers)))""",
        (*store.GRAMMAR_CATEGORIES, *store.GRAMMAR_CATEGORIES, STEER_RECENT))}
    st, now = store.grammar_stats(conn), datetime.now()
    pool, weights = [], []
    for p in store.grammar_for(level):
        if p["kind"] == "word" or p["id"] in busy:
            continue
        g = st.get(p["id"])
        if not g:
            w = 3.0
        else:
            days = (now - datetime.strptime(g["last"], TIME_FMT)).days
            w = 0.5 + 3 * (g["wrong"] + 0.5) / (g["answered"] + 1) + min(days / 30, 1)
        pool.append(p)
        weights.append(w)
    picked = []
    while pool and len(picked) < k:
        i = random.choices(range(len(pool)), weights)[0]
        picked.append(pool.pop(i))
        weights.pop(i)
    return picked


def mock_reserve_low(conn, level, category):
    """True when fewer unseen neutral (not steered) sets of the category are ready than a full mock needs.
    Mocks only take neutral sets, so an automatic batch is then written without chosen grammar points."""
    need = sum(s["count"] for s in levels.mock_plan(level, "full") if s["category"] == category)
    have = conn.execute("""SELECT COUNT(*) FROM sets WHERE level = ? AND category = ? AND status = 'ready'
                           AND origin != 'cram' AND NOT steered AND id NOT IN (SELECT set_id FROM answers)""",
                        (level, category)).fetchone()[0]
    return have < need


def grammar_section(points):
    lines = [f"- {p['id']}: {p['form']}" + (f" (also {', '.join(p['variants'][:3])})" if p["variants"] else "")
             + f" = {p['meaning']}" for p in points]
    return ("# Grammar points for this batch\nBuild each new set around one of these grammar points, in this order "
            "(skip one only if it cannot make a natural question of the subtype; this list wins over the "
            "\"already used\" list below). The point is what the correct answer tests; the other options are other "
            "real grammar of the level, and the difficulty stays that of the real exam. Put the point's id in "
            "grammar_id and its form in target. A set that practises one of the student's mistakes instead "
            "leaves grammar_id empty.\n" + "\n".join(lines))


def build_prompt(conn, level, category, n, focus, cram_id=None, points=None):
    targets = [r[0] for r in conn.execute(
        "SELECT target FROM sets WHERE level = ? AND category = ? AND target IS NOT NULL ORDER BY id DESC LIMIT ?",
        (level, category, AVOID_TARGETS))]
    parts = [(HERE / "prompt.md").read_text().replace("{LEVEL}", level),
             "# Level\n" + levels.SCOPE[level],
             CATEGORY_RULES[category] + "\n" + levels.subtype_lines(level, category)]
    if level in UPPER_LEVELS and category in UPPER_RULES:
        parts.append(UPPER_RULES[category])
    profile = (get_meta(conn, "learner_profile") or "").strip()
    if profile:
        parts.append("# About the student (written by the student; adapt to it, but every question must "
                     "still look like a real JLPT " + level + " question)\n" + profile)
    # A cram practises one topic: no mixing in old mistakes, and targets may repeat across crams
    # (narrow topics have few), only not inside the same cram.
    mistakes = [] if cram_id else recent_mistakes(conn, level, category)
    if cram_id:
        targets = [r[0] for r in conn.execute(
            "SELECT target FROM sets WHERE cram_id = ? AND target IS NOT NULL", (cram_id,))]
    if mistakes:
        parts.append("# The student's most recent mistakes in this category (newest first)\n"
                     + "\n".join(mistakes)
                     + "\n\nAt most a quarter of the new sets (and at most ONE set per mistake) should practise "
                       "these points or the words they were confused with, in NEW sentences. Do not copy these questions.")
    if targets:
        parts.append(("# Targets already used in this cram session: test different points or words now. "
                      if cram_id else
                      "# Targets already used recently: do NOT use any of these as a target again (only exception: "
                      "a word from the mistakes list above, once). ")
                     + "Never use the same target twice in one batch.\n" + "、".join(dict.fromkeys(targets)))
    if points:
        parts.append(grammar_section(points))
    if category in VARIED_CATEGORIES:
        parts.append(variety_briefs(conn, level, category, n))
    if focus:
        parts.append(f"# The student asked for this focus (follow it)\n{focus}")
    parts.append(f"# Now write exactly {n} new set(s) for this category.")
    return "\n\n".join(parts)


def valid_set(category, s):
    items = s.get("items") or []
    if not items:
        return False
    if category in ("textgrammar", "reading") and not (s.get("passage") or "").strip():
        return False
    if category == "listening" and not s.get("script"):
        return False
    for it in items:
        opts = it.get("options") or []
        want = 3 if s.get("subtype") == "即時応答" else 4
        if len(opts) != want or len(set(opts)) != want or not 0 <= it.get("answer", -1) < want:
            return False
    return True


LABEL = re.compile(r"^\s*([①②③④⑤⑥⑦⑧⑨])")
SPOKEN_OPTIONS = ("即時応答", "概要理解")      # subtypes whose options are only heard, never printed


def shuffle_options(s):
    """LLMs favour some answer positions; shuffle so the key is uniform. Options that carry their own
    labels (①…④, e.g. entries of an information sheet) are put in label order instead, as on real
    papers: a shuffled 「1 ④…」 is confusing."""
    for it in s["items"]:
        order = list(range(len(it["options"])))
        labels = [LABEL.match(o) for o in it["options"]]
        if all(labels) and len({m[1] for m in labels}) == len(labels):
            order.sort(key=lambda i: labels[i][1])
        else:
            random.shuffle(order)
        it["answer"] = order.index(it["answer"])
        it["options"] = [it["options"][i] for i in order]
        if s.get("subtype") in SPOKEN_OPTIONS:
            it["audio_options"] = True
    return s


def mock_in_progress(conn):
    """True while a mock holds back normal (auto) writing. A paper mock can wait printed for days:
    once its own sets are all written, normal top-ups go on. one_pass and run_job must agree on
    this, or an auto job is picked and paused again in a tight loop."""
    return conn.execute("""SELECT 1 FROM mocks WHERE status = 'active' AND (paper = 0 OR EXISTS
                           (SELECT 1 FROM jobs WHERE origin = 'mock' AND status IN ('pending', 'running')))""").fetchone() is not None


def run_job(conn, job):
    cat, remaining = job["category"], job["count"] - job["made"]
    level = job["level"] or store.current_level(conn) or levels.LEGACY_LEVEL
    conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job["id"],))
    conn.commit()
    failures = 0
    while remaining > 0:
        if job["origin"] == "auto" and mock_in_progress(conn):
            log(f"job {job['id']}: mock exam started, pausing until it ends")
            conn.execute("UPDATE jobs SET status = 'pending' WHERE id = ?", (job["id"],))
            conn.commit()
            return
        if job["origin"] == "cram" and not conn.execute(
                "SELECT 1 FROM crams WHERE id = ? AND status = 'active'", (job["cram_id"],)).fetchone():
            log(f"job {job['id']}: its cram was finished or discarded, stopping")
            conn.execute("UPDATE jobs SET status = 'cancelled', finished_at = datetime('now','localtime') "
                         "WHERE id = ?", (job["id"],))
            conn.commit()
            return
        if job["origin"] == "auto" and store.current_level(conn) != level:
            log(f"job {job['id']}: level switched away from {level}, stopping")
            conn.execute("UPDATE jobs SET status = 'cancelled', finished_at = datetime('now','localtime') "
                         "WHERE id = ?", (job["id"],))
            conn.commit()
            return
        n = min(BATCH[cat], remaining)
        set_meta(conn, "worker_note", f"Claude is writing {n} {level} {cat} set(s)…")
        log(f"job {job['id']}: asking Claude for {n} {level} {cat} set(s)")
        t0 = time.time()
        steer = (cat in store.GRAMMAR_CATEGORIES and job["origin"] in ("auto", "request")
                 and not job["focus"] and not job["cram_id"]
                 and not (job["origin"] == "auto" and mock_reserve_low(conn, level, cat)))
        points = pick_grammar_points(conn, level, n + STEER_EXTRA) if steer else None
        try:
            sets = run_claude(build_prompt(conn, level, cat, n, job["focus"], job["cram_id"], points),
                              store.get_settings(conn)["model"])
        except Exception as exc:
            failures += 1
            log(f"job {job['id']}: Claude failed ({exc})")
            if failures >= 2:
                conn.execute("UPDATE jobs SET status = 'failed', error = ?, finished_at = datetime('now','localtime') "
                             "WHERE id = ?", (str(exc)[:500], job["id"]))
                conn.commit()
                return
            time.sleep(20)
            continue
        for s in sets:
            s["subtype"] = levels.canonical_subtype(level, cat, s.get("subtype"))
        good = [shuffle_options(s) for s in sets if valid_set(cat, s)]
        # Re-read: a mock that ended meanwhile turns its jobs into normal ones.
        origin = conn.execute("SELECT origin FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0]
        for s in good[:remaining]:
            if cat == "listening":
                for line in s["script"]:
                    line["text"] = strip_hmm(line["text"])
                if s["items"][0].get("audio_options"):
                    s["items"][0]["options"] = [strip_hmm(o) for o in s["items"][0]["options"]]
            data = fix_ruby({k: s.get(k) for k in ("passage", "script", "items") if s.get(k)})
            gid = None
            if cat in store.GRAMMAR_CATEGORIES:
                offered = {p["id"] for p in points or []}
                gid = s.get("grammar_id") if s.get("grammar_id") in offered else store.match_grammar(s["target"], level)
            conn.execute(
                "INSERT INTO sets (level, category, subtype, target, data, origin, job_id, cram_id, status, grammar_id, "
                "steered) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (level, cat, s["subtype"], s["target"], json.dumps(data, ensure_ascii=False), origin, job["id"],
                 job["cram_id"], "needs_audio" if cat == "listening" else "cram" if origin == "cram" else "ready",
                 gid, 1 if points else 0))
        made = min(len(good), remaining)
        remaining -= made
        conn.execute("UPDATE jobs SET made = made + ? WHERE id = ?", (made, job["id"]))
        conn.commit()
        log(f"job {job['id']}: got {len(sets)} set(s), {len(good)} valid, {time.time() - t0:.0f}s")
        if not good:
            failures += 1
            if failures >= 2:
                break
        if cat == "listening":
            make_pending_audio(conn)      # let the first listening sets be playable early
    conn.execute("UPDATE jobs SET status = ?, finished_at = datetime('now','localtime') WHERE id = ?",
                 ("done" if remaining <= 0 else "failed", job["id"]))
    conn.commit()


def studying(conn):
    last = get_meta(conn, "last_active")
    return bool(last) and datetime.now() - datetime.strptime(last, TIME_FMT) < ACTIVE_WINDOW


def top_up_plan(conn, level, settings):
    """{category: sets to queue} to bring each category back to its stock size."""
    k, plan = store.STOCK[settings["stock"]], {}
    for cat, (low, fill) in TOPUP.items():
        low, fill = max(1, round(low * k)), max(1, round(fill * k))
        unseen = conn.execute(
            """SELECT COUNT(*) FROM sets WHERE level = ? AND category = ? AND status IN ('ready', 'needs_audio')
               AND origin != 'cram' AND id NOT IN (SELECT set_id FROM answers)""", (level, cat)).fetchone()[0]
        coming = conn.execute("SELECT COALESCE(SUM(count - made), 0) FROM jobs WHERE level = ? AND category = ? "
                              "AND status IN ('pending', 'running') AND origin != 'cram'", (level, cat)).fetchone()[0]
        if unseen + coming < low:
            plan[cat] = fill - unseen - coming
    return plan


def top_up(conn, level, plan):
    for cat, n in plan.items():
        conn.execute("INSERT INTO jobs (level, category, count, origin) VALUES (?, ?, ?, 'auto')", (level, cat, n))
        conn.commit()
        log(f"top-up: queued {n} {level} {cat}")


# --------------------------------------------------------------------- audio

def compose(*args):
    subprocess.run([DOCKER, "compose", "-f", str(COMPOSE), "--profile", "tts", *args],
                   check=True, capture_output=True, timeout=300, cwd=ROOT)


def engine_up():
    try:
        urllib.request.urlopen(VOICEVOX + "/version", timeout=3).read()
        return True
    except OSError:
        return False


def ensure_engine(conn):
    if engine_up():
        return
    if not MANAGE_VOICEVOX:
        raise RuntimeError(f"VOICEVOX is not reachable at {VOICEVOX}")
    log("starting VOICEVOX")
    set_meta(conn, "worker_note", "Starting the voice engine…")
    compose("up", "-d", "voicevox")
    for _ in range(90):
        if engine_up():
            set_meta(conn, "engine", "running")
            return
        time.sleep(2)
    raise RuntimeError("VOICEVOX did not start")


def audio_query(text, speaker):
    q = urllib.parse.urlencode({"text": text, "speaker": speaker})
    req = urllib.request.Request(f"{VOICEVOX}/audio_query?{q}", method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=120).read())


def synth(query, speaker):
    req = urllib.request.Request(f"{VOICEVOX}/synthesis?speaker={speaker}", data=json.dumps(query).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    with wave.open(io.BytesIO(urllib.request.urlopen(req, timeout=300).read())) as w:
        return w.getparams(), w.readframes(w.getnframes())


UUN = re.compile("ううん")
AUDIO_FIX = 5     # bump when the pronunciation fixes change; rerecord_audio re-records the sets affected


def fix_interjections(query, text):
    """VOICEVOX reads ううん ("no") as one short flat sound, just like うん ("yes"). Give it its usual
    shape: two distinct beats, the pitch dipping on the second one."""
    words = UUN.findall(text)
    phrases = [p for p in query["accent_phrases"] if [m["text"] for m in p["moras"][:3]] == ["ウ", "ウ", "ン"]]
    for word, p in zip(words, phrases):
        if word != "ううん":
            continue
        u1, u2, n = p["moras"][:3]
        base = u1["pitch"] or 5.5
        for m, pitch, length in ((u1, base + 0.15, 0.14), (u2, base - 0.3, 0.14), (n, base - 0.05, 0.22)):
            m["pitch"], m["vowel_length"] = pitch, length
    return query


RUBY_SLIP = re.compile(r"([\u4e00-\u9fff々〆ヶ]+)\[\|?([ぁ-ゖー]+)\]")


def fix_ruby(x):
    """Repair furigana slips in every string of a set: 漢字[|かんじ] or 漢字[かんじ] -> [漢字|かんじ];
    a stray [|…] with no kanji before it is dropped. The page would show them as raw text."""
    if isinstance(x, str):
        return re.sub(r"\[\|[^\]]*\]", "", RUBY_SLIP.sub(r"[\1|\2]", x))
    if isinstance(x, list):
        return [fix_ruby(v) for v in x]
    if isinstance(x, dict):
        return {k: fix_ruby(v) for k, v in x.items()}
    return x


def strip_hmm(text):
    """Remove うーん (thinking) from a listening line: VOICEVOX can't say it naturally (it sounds like
    "う、うん" = yes), so listening scripts don't use it."""
    out = re.sub(r"う[ー〜～]+ん[とー]?[、。…,！!？?\s　]*", "", text)
    return out if re.search(r"\w", plain(out)) else "そうだなあ。"


def speech_rate(queries):
    """Mora per second of these audio queries at speed 1.0 (pauses inside a line included)."""
    moras = secs = 0
    for q in queries:
        for ph in q["accent_phrases"]:
            for m in ph["moras"]:
                moras += 1
                secs += (m.get("consonant_length") or 0) + m["vowel_length"]
            if ph.get("pause_mora"):
                secs += ph["pause_mora"]["vowel_length"]
    return moras / secs if secs else None


# --- furigana-aware speech: plain() drops the readings, so VOICEVOX guesses each kanji's reading
# itself (e.g. 方 as ほう where the furigana says かた). voice_query checks every furigana word against
# what VOICEVOX would say and spells the misread ones in kana.
_VOWEL_OF = {ch: row[0] for row in ("アカサタナハマヤラワガザダバパャァ", "イキシチニヒミリギジヂビピィ",
             "ウクスツヌフムユルグズヅブプュゥ", "エケセテネヘメレゲゼデベペェ", "オコソトノホモヨロゴゾドボポョォ") for ch in row}


def _katakana(s):
    s = "".join(chr(ord(c) + 96) if "ぁ" <= c <= "ゖ" else c for c in s)
    return s.replace("ヲ", "オ").replace("ヅ", "ズ").replace("ヂ", "ジ")


def spoken_kana(query):
    return _katakana("".join(m["text"] for p in query["accent_phrases"] for m in p["moras"]))


def kana_pattern(reading):
    """Regex over VOICEVOX's katakana accepting the usual spellings of `reading` (ギョウ/ギョオ/ギョー)."""
    out, prev = "", ""
    for ch in _katakana(reading):
        v = _VOWEL_OF.get(prev, "")
        if ch == "ー" or (v and ch == v):
            out += "[アイウエオー]"
        elif v == "オ" and ch == "ウ":
            out += "[ウオー]"
        elif v == "エ" and ch == "イ":
            out += "[イエー]"
        else:
            out += re.escape(ch)
        prev = ch
    return out


def misread_words(text, speaker, query):
    """Furigana words of `text` that VOICEVOX would not read as their furigana says: [(kanji, kana)]."""
    said, bad = spoken_kana(query), []
    for kanji, kana in dict.fromkeys(RUBY_PAIR.findall(text)):
        pat = kana_pattern(kana)
        if len(re.findall(pat, said)) >= text.count(f"[{kanji}|{kana}]"):
            continue
        # not found: confirm with the word spelled in kana (a different kana string = misread)
        alt = plain(text.replace(f"[{kanji}|{kana}]", kana))
        if spoken_kana(audio_query(alt, speaker)) != said:
            bad.append((kanji, kana))
    return bad


def voice_query(text, speaker):
    """(audio query, text actually spoken) for a line with [漢字|かんじ] furigana."""
    query = audio_query(plain(text), speaker)
    bad = misread_words(text, speaker, query)
    if not bad:
        return query, plain(text)
    for kanji, kana in bad:
        text = text.replace(f"[{kanji}|{kana}]", kana)
    return audio_query(plain(text), speaker), plain(text)


NUMBERS = ["いち", "に", "さん", "よん"]


def audio_segments(s):
    """[(speaker_id, text with furigana, pause_after, option_index or None)] for one listening set. Spoken options
    (audio_options) are tagged with their index, so make_audio can note where each one is."""
    male, female = random.choice(MALE), random.choice(FEMALE)
    voice = {"N": NARRATOR, "M": male, "F": female}
    segs, script = [], s["script"]
    for i, line in enumerate(script):
        nxt = script[i + 1]["speaker"] if i + 1 < len(script) else None
        pause = PAUSE_BLOCK if "N" in (line["speaker"], nxt) else PAUSE_LINE
        segs.append((voice[line["speaker"]], line["text"], pause, None))
    item = s["items"][0]
    if item.get("audio_options"):
        if s.get("subtype") == "即時応答":
            first = script[0]["speaker"]
            reply = female if first == "M" else male
        else:
            reply = NARRATOR
        segs[-1] = (*segs[-1][:2], BEFORE_OPTIONS.get(s.get("subtype"), BEFORE_OPTIONS_DEFAULT), None)
        for k, (n, opt) in enumerate(zip(NUMBERS, item["options"])):
            segs.append((NARRATOR, n, OPTION_AFTER_NUMBER, k))
            segs.append((reply, opt, OPTION_AFTER, k))
    return segs


def make_audio(set_row, name=None):
    """Record a listening set to data/audio at its level's speed (LEVEL_RATE). Returns (file name,
    option_times, rate): option_times are, for spoken options, [[start, end], ...] in seconds (from the
    number word to the end of the option), else None; rate is the target mora/s used."""
    s = {**json.loads(set_row["data"]), "subtype": set_row["subtype"]}
    segs = audio_segments(s)
    queries = [fix_interjections(*voice_query(text, speaker)) for speaker, text, _, _ in segs]
    # one speed factor for the whole set, from the speakers' lines (not the narrator's), so the
    # natural differences between lines and speakers stay
    rate = LEVEL_RATE.get(set_row["level"], LEVEL_RATE["N1"])
    natural = speech_rate([q for q, (spk, _, _, opt) in zip(queries, segs) if spk != NARRATOR and opt is None]) \
        or speech_rate(queries)
    scale = min(1.3, max(0.6, rate / natural)) if natural else 1.0
    params, frames, t, spans = None, [], 0.0, {}
    for (speaker, text, pause, opt), q in zip(segs, queries):
        q["speedScale"] = scale
        p, f = synth(q, speaker)
        params = params or p
        frames += [f, b"\0" * (int(p.framerate * pause) * p.sampwidth * p.nchannels)]
        length = len(f) / (p.framerate * p.sampwidth * p.nchannels)
        if opt is not None:
            spans.setdefault(opt, [round(t, 2), 0])[1] = round(t + length, 2)
        t += length + pause
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    name = name or f"set{set_row['id']}.mp3"
    wav = io.BytesIO()
    with wave.open(wav, "wb") as w:
        w.setparams(params)
        w.writeframes(b"".join(frames))
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
                    "-ac", "1", "-b:a", "64k", str(AUDIO_DIR / name)],
                   input=wav.getvalue(), check=True, timeout=120)
    return name, [spans[k] for k in sorted(spans)] or None, rate


def with_audio_info(data_json, times, rate):
    """The set's data JSON with option_times added to its item (spoken options only) and the
    speaking rate the audio was recorded at."""
    data = json.loads(data_json)
    if times:
        data["items"][0]["option_times"] = times
    else:
        data["items"][0].pop("option_times", None)
    data["audio_rate"] = rate
    data["audio_fix"] = AUDIO_FIX
    data.pop("rerecord", None)
    return json.dumps(data, ensure_ascii=False)


def make_pending_audio(conn):
    rows = conn.execute("SELECT * FROM sets WHERE status = 'needs_audio' ORDER BY id").fetchall()
    if not rows:
        return
    ensure_engine(conn)
    for r in rows:
        set_meta(conn, "worker_note", f"Recording listening audio ({len(rows)} left)…")
        try:
            name, times, rate = make_audio(r)
            conn.execute("UPDATE sets SET audio = ?, data = ?, "
                         "status = CASE origin WHEN 'cram' THEN 'cram' ELSE 'ready' END WHERE id = ?",
                         (name, with_audio_info(r["data"], times, rate), r["id"]))
            log(f"audio for set {r['id']} done")
        except Exception as exc:
            log(f"audio for set {r['id']} failed: {exc}")
            conn.execute("UPDATE sets SET status = 'audio_failed', flag_note = ? WHERE id = ?",
                         (str(exc)[:300], r["id"]))
        conn.commit()
    set_meta(conn, "engine_used", datetime.now().strftime(TIME_FMT))


# ------------------------------------------------------------- paper mocks

def write_mp3(name, frames, params):
    wav = io.BytesIO()
    with wave.open(wav, "wb") as w:
        w.setparams(params)
        w.writeframes(frames)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
                    "-ac", "1", "-b:a", "64k", str(AUDIO_DIR / name)],
                   input=wav.getvalue(), check=True, timeout=120)


def tone_frames(notes, rate=24000, length=None):
    """16-bit mono samples of soft bell-like notes: [(start s, frequency, duration s, volume)]."""
    end = length or max(t + d for t, _, d, _ in notes)
    buf = [0.0] * int(end * rate)
    for start, freq, dur, vol in notes:
        i0 = int(start * rate)
        for k in range(min(int(dur * rate), len(buf) - i0)):
            t = k / rate
            env = math.exp(-3.2 * t / dur) * min(1.0, t / 0.01)
            buf[i0 + k] += vol * env * (math.sin(2 * math.pi * freq * t) + 0.25 * math.sin(4 * math.pi * freq * t))
    return b"".join(int(max(-1, min(1, v)) * 32000).to_bytes(2, "little", signed=True) for v in buf)


def make_sounds():
    """The chime that opens each 問題 and the music of the optional break (made here, no files to license)."""
    params = (1, 2, 24000, 0, "NONE", "not compressed")
    if not (AUDIO_DIR / paper.SOUNDS["chime"]).is_file():
        write_mp3(paper.SOUNDS["chime"], tone_frames([(0, 659.3, 1.0, 0.35), (0.45, 523.3, 1.6, 0.35)]), params)
    if not (AUDIO_DIR / paper.SOUNDS["break"]).is_file():
        scale = [523.3, 587.3, 659.3, 784.0, 880.0, 1046.5]           # C major pentatonic
        rnd = random.Random(7)
        phrase = [rnd.choice(scale) for _ in range(16)]
        notes = []
        for bar in range(int(paper.BREAK_SECONDS / 8)):
            for k, f in enumerate(phrase):
                notes.append((bar * 8 + k * 0.5, f, 1.2, 0.12))
            notes.append((bar * 8, 261.6, 4.0, 0.08))
            notes.append((bar * 8 + 4, 196.0, 4.0, 0.08))
        write_mp3(paper.SOUNDS["break"], tone_frames(notes, length=paper.BREAK_SECONDS), params)


def paper_lines(conn, mock):
    """The narrator lines a paper mock's listening playlist needs (break lines included)."""
    groups = []
    for slot in json.loads(mock["plan"]):
        if slot["category"] != "listening" or not slot["set_ids"]:
            continue
        sets, n = [], 0
        for sid in slot["set_ids"]:
            r = conn.execute("SELECT data FROM sets WHERE id = ?", (sid,)).fetchone()
            if r:
                d = json.loads(r["data"])
                sets.append({**d, "id": sid, "audio": None, "numbers": list(range(n + 1, n + 1 + len(d["items"])))})
                n += len(d["items"])
        groups.append({"no": len(groups) + 1, "subtype": slot["subtype"], "sets": sets})
    return paper.narrator_lines(paper.playlist(mock["level"], groups, take_break=True))


def make_paper_audio(conn):
    """Record the narrator lines the listening section of a paper mock needs: the running one, and the
    latest finished ones (their listening can be replayed from the results page)."""
    mocks = conn.execute("""SELECT * FROM mocks WHERE paper = 1 AND status IN ('active', 'done')
                            ORDER BY status = 'active' DESC, id DESC LIMIT 4""").fetchall()
    todo = []
    for mock in mocks:
        todo += [(t, mock["level"]) for t in paper_lines(conn, mock)
                 if not (AUDIO_DIR / paper.clip_name(t, mock["level"])).is_file()]
    todo = list(dict.fromkeys(todo))
    if not mocks:
        return
    make_sounds()
    if not todo:
        return
    ensure_engine(conn)
    for k, (text, level) in enumerate(todo):
        set_meta(conn, "worker_note", f"Recording the paper exam's narrator lines ({len(todo) - k} left)…")
        try:
            q = audio_query(text, NARRATOR)
            natural = speech_rate([q])
            q["speedScale"] = min(1.2, max(0.6, paper.NARRATOR_RATE.get(level, 5.8) / natural)) if natural else 1.0
            p, f = synth(q, NARRATOR)
            write_mp3(paper.clip_name(text, level), f, p)
        except Exception as exc:
            log(f"narrator line failed ({text[:20]}…): {exc}")
            break
    log(f"paper mocks: {len(todo)} narrator line(s) recorded")
    set_meta(conn, "engine_used", datetime.now().strftime(TIME_FMT))


def reachable_sets(conn):
    """Ids of the listening sets the app can still show: not answered yet, able to come back as a
    review (missed and not dropped), or part of a mock or cram (their results pages play the audio)."""
    ids = {r[0] for r in conn.execute(
        """SELECT id FROM sets WHERE category = 'listening' AND (
               id NOT IN (SELECT set_id FROM answers) OR cram_id IS NOT NULL
               OR (NOT no_review AND id IN (SELECT set_id FROM answers WHERE NOT correct OR unsure)))""")}
    for (plan,) in conn.execute("SELECT plan FROM mocks"):
        for slot in json.loads(plan):
            ids.update(slot.get("set_ids", []))
    return ids


def rerecord_audio(conn, limit=3):
    """Listening sets recorded at another speed than their level's LEVEL_RATE (or before option_times
    existed): record them again, a few per idle pass. New file name with the rate in it, because browsers
    cache audio for a year. The old file stays in data/audio (unused) until removed by hand.
    Only sets the student can still reach are redone (reachable_sets); the rest keep their old audio."""
    todo = []
    reach = reachable_sets(conn)
    for r in conn.execute("SELECT * FROM sets WHERE audio IS NOT NULL AND category = 'listening' ORDER BY id"):
        if r["id"] not in reach:
            continue
        data = json.loads(r["data"])
        it = data["items"][0]
        if data.get("audio_rate") != LEVEL_RATE.get(r["level"]) or (it.get("audio_options") and not it.get("option_times")) \
                or (data.get("audio_fix", 1) < AUDIO_FIX and UUN.search(r["data"])) or data.get("rerecord"):
            todo.append(r)
    if not todo:
        return
    ensure_engine(conn)
    for r in todo[:limit]:
        set_meta(conn, "worker_note", f"Re-recording listening audio ({len(todo)} left)…")
        try:
            rate = LEVEL_RATE.get(r["level"], LEVEL_RATE["N1"])
            name, n = f"set{r['id']}-r{round(rate * 100)}-a{AUDIO_FIX}", 1
            while (AUDIO_DIR / f"{name}{f'-{n}' if n > 1 else ''}.mp3").exists():   # never reuse a name: browsers cache it
                n += 1
            name, times, rate = make_audio(r, f"{name}{f'-{n}' if n > 1 else ''}.mp3")
            conn.execute("UPDATE sets SET audio = ?, data = ? WHERE id = ?",
                         (name, with_audio_info(r["data"], times, rate), r["id"]))
            log(f"audio for set {r['id']} re-recorded at {rate} mora/s")
        except Exception as exc:
            log(f"re-recording set {r['id']} failed: {exc}")
        conn.commit()
    set_meta(conn, "engine_used", datetime.now().strftime(TIME_FMT))


def maybe_stop_engine(conn):
    used = get_meta(conn, "engine_used")
    if MANAGE_VOICEVOX and get_meta(conn, "engine") == "running" and used and \
            datetime.now() - datetime.strptime(used, TIME_FMT) > ENGINE_IDLE:
        log("stopping idle VOICEVOX")
        compose("stop", "voicevox")
        set_meta(conn, "engine", "stopped")


# ---------------------------------------------------------------------- main

def one_pass(conn):
    set_meta(conn, "worker_seen", datetime.now().strftime(TIME_FMT))
    check_auth(conn)
    paused = ""
    level = store.current_level(conn)      # None until the student picks a level in the app
    # During a mock exam only its questions (and explicit requests) are written: reserving
    # sets for the mock empties the normal pool, and refilling it can wait until the mock ends.
    # A paper mock can wait printed for days: once its sets are all written, normal top-ups go on.
    in_mock = mock_in_progress(conn)
    settings = store.get_settings(conn)
    if level and (studying(conn) or settings["schedule"] == "always"):
        plan = top_up_plan(conn, level, settings)
        if studying(conn) or plan:          # when away, only check usage if there is something to write
            refresh_usage(conn)
            paused = auto_paused(conn, settings)
            if plan and not paused and not in_mock:
                top_up(conn, level, plan)
    # Mock exam and "Generate more" jobs first (in order); above the usage
    # brake or during a mock only those run.
    cram = conn.execute("SELECT * FROM crams WHERE status = 'planning' ORDER BY id LIMIT 1").fetchone()
    if cram:
        plan_cram(conn, cram)
    job = conn.execute(f"""SELECT * FROM jobs WHERE status IN ('pending', 'running')
                           {"AND origin IN ('request', 'mock', 'cram')" if paused or in_mock else ""}
                           ORDER BY origin NOT IN ('request', 'mock', 'cram'), level IS NOT ?, id LIMIT 1""",
                       (level,)).fetchone()
    if job:
        run_job(conn, job)
    make_pending_audio(conn)
    make_paper_audio(conn)
    if not job:
        rerecord_audio(conn)
    maybe_stop_engine(conn)
    set_meta(conn, "auto_paused", paused)
    set_meta(conn, "worker_note", "")
    return bool(job or cram)


# ---------------------------------------------------------------------- cram

def cram_plan_prompt(level, topic, size):
    types = "\n".join(f"- {cat} / {name} ({items} question{'s' if items > 1 else ''} per set): "
                      + (levels._integrated(cat, level) if name == "統合理解" else levels.subtype_desc(level, name, items))
                      for cat, name, _, _, items in levels.subtypes(level))
    return f"""You plan a "cram" session for a student preparing for the JLPT {level}: about {size} exam-style
questions that all practise ONE topic the student chose, so they can work on a weak point.

Topic (typed by the student, may be in English, Japanese or a mix): {topic}

The real JLPT {level} question types (category / subtype):
{types}

Choose the question types that can test this topic NATURALLY in their authentic format, and how many
sets of each. Rules:
- Only types where the topic genuinely fits. Keigo, for example: 文法形式の判断, 文の組み立て, 文脈規定 (keigo verbs),
  即時応答 (polite replies), 文章の文法 or 内容理解 as a business letter or email. NOT 漢字読み just to fill
  the count. A vocabulary field (e.g. weather words) fits the vocabulary types and maybe reading/listening.
- Use several types (3 to {CRAM_TYPES_MAX}) when the topic allows, to practise it from different angles,
  mixing sections where it makes sense.
- Total questions (sets × questions per set) close to {size}, never more than {size + 4}.
  Passage types have several questions per set, so use at most 1–2 such sets.
- category and subtype exactly as written in the list above.
- angle: one or two sentences telling the question writer exactly what to practise in that type for
  this topic (which forms, contrasts or confusions), at real {level} difficulty, never harder.
- title: a short name for the session, e.g. "敬語 (keigo)" or "〜わけ / 〜はず / 〜べき".
If the topic is not something the JLPT {level} tests, interpret it as the closest {level} topic."""


def plan_cram(conn, cram):
    """Turn a new cram into question jobs (origin 'cram'), via one Claude call that picks the types."""
    set_meta(conn, "worker_note", f"Claude is planning the cram on 「{cram['topic']}」…")
    log(f"cram {cram['id']}: planning 「{cram['topic']}」")
    try:
        out = claude_call(cram_plan_prompt(cram["level"], cram["topic"], cram["size"]),
                          store.get_settings(conn)["model"], CRAM_PLAN_SCHEMA).get("structured_output") or {}
    except Exception as exc:
        log(f"cram {cram['id']}: planning failed ({exc})")
        conn.execute("UPDATE crams SET status = 'failed', error = ? WHERE id = ?", (str(exc)[:300], cram["id"]))
        conn.commit()
        return
    known = {(c, name): items for c, name, _, _, items in levels.subtypes(cram["level"])}
    plan, total = [], 0
    for p in (out.get("plan") or [])[:CRAM_TYPES_MAX]:
        sub = levels.canonical_subtype(cram["level"], p.get("category"), p.get("subtype"))
        items = known.get((p.get("category"), sub))
        if not items or any(x["subtype"] == sub and x["category"] == p["category"] for x in plan):
            continue
        sets = max(1, int(p.get("sets") or 1))
        sets = min(sets, max(1, (cram["size"] + 4 - total) // items))
        if total + sets * items > cram["size"] + 4:
            continue
        plan.append({"category": p["category"], "subtype": sub, "sets": sets, "items": items,
                     "angle": str(p.get("angle", ""))[:400]})
        total += sets * items
    if not plan:
        conn.execute("UPDATE crams SET status = 'failed', error = ? WHERE id = ?",
                     ("Claude found no JLPT question type for this topic. Try wording it differently.", cram["id"]))
        conn.commit()
        return
    plan.sort(key=lambda x: levels.CATEGORIES.index(x["category"]))
    # one job per category (fewer Claude calls), listing its subtypes
    by_cat = {}
    for x in plan:
        by_cat.setdefault(x["category"], []).append(x)
    for cat, xs in by_cat.items():
        lines = "\n".join(f"- {x['sets']} set(s) of 「{x['subtype']}」 (use exactly that text as the subtype field): {x['angle']}"
                          for x in xs)
        focus = (f"CRAM SESSION on the topic 「{cram['topic']}」: every set must practise this topic, while still looking "
                 f"exactly like a real JLPT {cram['level']} question of its type (same format and difficulty, never "
                 f"harder). Write:\n{lines}")
        conn.execute("INSERT INTO jobs (level, category, count, focus, origin, cram_id) VALUES (?, ?, ?, ?, 'cram', ?)",
                     (cram["level"], cat, sum(x["sets"] for x in xs), focus, cram["id"]))
    conn.execute("UPDATE crams SET status = 'active', plan = ?, title = ?, error = NULL WHERE id = ?",
                 (json.dumps(plan, ensure_ascii=False), str(out.get("title") or cram["topic"])[:80], cram["id"]))
    conn.commit()
    log(f"cram {cram['id']}: {total} questions in {len(plan)} types")


def main():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    store.init(DB_PATH)
    conn = db()
    set_meta(conn, "auth_checked", "0")
    import_learner_file(conn)
    import_env_settings(conn)
    if "--once" not in sys.argv:
        threading.Thread(target=ask_loop, name="ask", daemon=True).start()
    log(f"worker started (model {store.get_settings(conn)['model']}, claude at {CLAUDE}, database {DB_PATH})")
    while True:
        try:
            busy = one_pass(conn)
        except Exception as exc:
            log(f"error: {exc}")
            busy = False
        if "--once" in sys.argv:
            break
        time.sleep(MIN_PAUSE if busy else POLL)


if __name__ == "__main__":
    main()
