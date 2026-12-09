"""Paper mock exams: a mock printed like the real 問題用紙, with the listening section played
by the app as one continuous run, and the answers typed in afterwards on a マークシート screen.

Shared by the web server (booklets, playlist, furigana) and the worker (records the narrator
lines the playlist needs). Instruction lines follow the wording of the official papers, as close
as we can remember them; the listening pauses are estimates (see the TODO in the project notes:
check them against the official sample audio).
"""
import hashlib
import json
import re
from pathlib import Path

import levels

# Booklets in the order of the real exam: (title, official minutes, categories).
_KNOW_READ = ["vocab", "grammar", "order", "textgrammar", "reading"]
BOOKLETS = {
    "N5": [("言語知識（文字・語彙）", 20, ["vocab"]),
           ("言語知識（文法）・読解", 40, ["grammar", "order", "textgrammar", "reading"]),
           ("聴解", 30, ["listening"])],
    "N4": [("言語知識（文字・語彙）", 25, ["vocab"]),
           ("言語知識（文法）・読解", 55, ["grammar", "order", "textgrammar", "reading"]),
           ("聴解", 35, ["listening"])],
    "N3": [("言語知識（文字・語彙）", 30, ["vocab"]),
           ("言語知識（文法）・読解", 70, ["grammar", "order", "textgrammar", "reading"]),
           ("聴解", 40, ["listening"])],
    "N2": [("言語知識（文字・語彙・文法）・読解", 105, _KNOW_READ), ("聴解", 50, ["listening"])],
    "N1": [("言語知識（文字・語彙・文法）・読解", 110, _KNOW_READ), ("聴解", 55, ["listening"])],
}

_PICK = "最もよいものを、１・２・３・４から一つ選びなさい。"
_PICK_EASY = "１・２・３・４からいちばんいいものをひとつえらんでください。"

# Printed instruction line of each 問題 (written sections). {n} = number of items/passages.
INSTRUCTIONS = {
    "漢字読み": "＿＿＿の言葉の読み方として" + _PICK,
    "表記": "＿＿＿の言葉を漢字で書くとき、" + _PICK,
    "語形成": "（　　）に入れるのに" + _PICK,
    "文脈規定": "（　　）に入れるのに" + _PICK,
    "言い換え類義": "＿＿＿の言葉に意味が最も近いものを、１・２・３・４から一つ選びなさい。",
    "用法": "つぎの言葉の使い方として" + _PICK,
    "文法形式の判断": "つぎの文の（　　）に入れるのに" + _PICK,
    "文の組み立て": "つぎの文の　★　に入る" + _PICK,
    "文章の文法": "つぎの文章を読んで、文章全体の内容を考えて、{blanks}の中に入る" + _PICK,
    "内容理解（短文）": "つぎの{passages}の文章を読んで、後の問いに対する答えとして" + _PICK,
    "内容理解（中文）": "つぎの{passages}の文章を読んで、後の問いに対する答えとして" + _PICK,
    "内容理解（長文）": "つぎの文章を読んで、後の問いに対する答えとして" + _PICK,
    "主張理解（長文）": "つぎの文章を読んで、後の問いに対する答えとして" + _PICK,
    "統合理解": "つぎのＡとＢの文章を読んで、後の問いに対する答えとして" + _PICK,
    "情報検索": "右のページは、案内である。下の問いに対する答えとして" + _PICK,
}
INSTRUCTIONS_EASY = {   # N5/N4 papers are written in simpler, mostly kana Japanese
    "漢字読み": "＿＿＿のことばはひらがなでどうかきますか。" + _PICK_EASY,
    "表記": "＿＿＿のことばはどうかきますか。" + _PICK_EASY,
    "文脈規定": "（　　）になにをいれますか。" + _PICK_EASY,
    "言い換え類義": "＿＿＿のぶんとだいたいおなじいみのぶんがあります。" + _PICK_EASY,
    "用法": "つぎのことばのつかいかたでいちばんいいものを" + _PICK_EASY,
    "文法形式の判断": "（　　）になにをいれますか。" + _PICK_EASY,
    "文の組み立て": "★に入るものはどれですか。" + _PICK_EASY,
    "文章の文法": "{blanks}になにをいれますか。ぶんしょうのいみをかんがえて、" + _PICK_EASY,
    "内容理解（短文）": "つぎの{passages}のぶんしょうをよんで、しつもんにこたえてください。こたえは、" + _PICK_EASY,
    "内容理解（中文）": "つぎのぶんしょうをよんで、しつもんにこたえてください。こたえは、" + _PICK_EASY,
    "情報検索": "みぎのページをみて、しつもんにこたえてください。こたえは、" + _PICK_EASY,
}

# Listening: what the narrator says (and the paper prints) at the start of each 問題.
_ANY = "{choices}の中から、最もよいものを一つ選んでください。"
LISTEN_INSTRUCTIONS = {
    "課題理解": "{m}では、まず質問を聞いてください。それから話を聞いて、問題用紙の" + _ANY,
    "ポイント理解": "{m}では、まず質問を聞いてください。そのあと、問題用紙のせんたくしを読んでください。"
                "読む時間があります。それから話を聞いて、問題用紙の" + _ANY,
    "概要理解": "{m}では、問題用紙に何もいんさつされていません。この問題は、全体としてどんな内容かを聞く"
            "問題です。話の前に質問はありません。まず話を聞いてください。それから、質問とせんたくしを聞いて、"
            + _ANY,
    "即時応答": "{m}では、問題用紙に何もいんさつされていません。まず文を聞いてください。それから、"
            "それに対する返事を聞いて、" + _ANY,
    "統合理解": "{m}では、長めの話を聞きます。この問題には練習はありません。メモをとってもかまいません。"
            "問題用紙の" + _ANY,
}

# Seconds of silence (estimates, to check against the official audio).
ANSWER_PAUSE = {"即時応答": 8}
ANSWER_PAUSE_DEFAULT = 12
READING_PAUSE = 15            # ポイント理解: time to read the printed options
AFTER_MONDAI = 1.2            # after 「問題1」, before its instruction
AFTER_INSTRUCTION = 3
AFTER_NUMBER = 1.5            # after 「1番」, before the question
# Narrator speed of these lines, in mora per second: the official narrator reads instructions slowly
# and clearly, slower than the conversations (LEVEL_RATE in the worker is for the speakers).
NARRATOR_RATE = {"N1": 6.1, "N2": 5.8, "N3": 5.4, "N4": 5.0, "N5": 4.6}
CLIP_VERSION = 2              # bump when the way the narrator lines are recorded changes
BREAK_SECONDS = 60            # optional break halfway through the listening

START_LINE = "ただいまから、{level}の聴解試験を始めます。"
END_LINE = "これで聴解試験を終わります。"
BREAK_LINES = ("ここで少し休憩します。", "それでは、続けます。")
SOUNDS = {"chime": "paper-chime.mp3", "break": "paper-break.mp3"}

RUBY = re.compile(r"\[([^|\]]+)\|([^\]]+)\]")
KANJI = re.compile(r"[一-鿿々〆ヶ]")
_kanji_levels = None


def plain(text):
    return RUBY.sub(r"\1", text or "")


def clip_name(text, level):
    """File name (in data/audio) of a narrator line recorded for paper mocks (speed depends on the level)."""
    return "paper-" + hashlib.sha1(f"{CLIP_VERSION}|{level}|{text}".encode()).hexdigest()[:12] + ".mp3"


def kanji_rank():
    """{kanji: level number 5..1} from the JLPT kanji lists (app/kanji_levels.json)."""
    global _kanji_levels
    if _kanji_levels is None:
        data = json.loads((Path(__file__).resolve().parent / "kanji_levels.json").read_text())
        _kanji_levels = {k: int(lv[1]) for lv, ks in data.items() for k in ks}
    return _kanji_levels


def exam_furigana(text, level):
    """Keep a word's reading only if it has a kanji above the exam's level (or outside the lists),
    which is the rule the real papers follow."""
    rank, top = kanji_rank(), int(level[1])

    def keep(m):
        hard = any(rank.get(k, 0) < top for k in KANJI.findall(m[1]))
        return m[0] if hard else m[1]
    return RUBY.sub(keep, text)


def map_text(x, fn):
    if isinstance(x, str):
        return fn(x)
    if isinstance(x, list):
        return [map_text(v, fn) for v in x]
    if isinstance(x, dict):
        return {k: (map_text(v, fn) if k in ("passage", "question", "options", "script", "text", "items")
                    else v) for k, v in x.items()}
    return x


def booklet_minutes(level, size, cats):
    """Official minutes for the booklet; a half mock gets the same share of time as of questions."""
    title, minutes = next((t, m) for t, m, c in BOOKLETS[level] if c == cats)
    if size == "full":
        return minutes
    full = sum(s["count"] * s["items"] for s in levels.mock_plan(level, "full") if s["category"] in cats)
    half = sum(s["count"] * s["items"] for s in levels.mock_plan(level, "half") if s["category"] in cats)
    return max(5, round(minutes * half / full / 5) * 5)


def instruction(level, slot, sets):
    """Printed instruction line of a written 問題."""
    table = INSTRUCTIONS_EASY if level in ("N5", "N4") else INSTRUCTIONS
    text = table.get(slot["subtype"]) or INSTRUCTIONS.get(slot["subtype"], _PICK)
    items = sum(len(s["items"]) for s in sets)
    n = len(sets)
    return text.format(blanks=f"（{1}）から（{items}）" if items > 1 else "（1）",
                       passages=f"（1）から（{n}）" if n > 1 else "")


def listen_instruction(level, subtype, mondai, choices=4):
    text = LISTEN_INSTRUCTIONS.get(subtype, "{m}では、" + _ANY)
    return text.format(m=f"問題{mondai}", choices=f"1から{choices}")


def playlist(level, groups, take_break=False):
    """The listening section as steps for the page's player, from the listening 問題 groups
    (as built by the server: [{"no", "subtype", "sets": [set payloads with "numbers"]}]).
    Steps: {"say": text} narrator line, {"sound": chime|break}, {"audio": set mp3},
    {"wait": seconds}, {"mark": label} (shown on screen)."""
    steps = [{"sound": "chime"}, {"say": START_LINE.format(level=level)}, {"wait": 2}]
    total = sum(len(s["items"]) for g in groups for s in g["sets"])
    done, broke = 0, not take_break
    for g in groups:
        choices = 3 if g["subtype"] == "即時応答" else 4
        steps += [{"mark": f"問題{g['no']}"}, {"sound": "chime"}, {"say": f"問題{g['no']}"}, {"wait": AFTER_MONDAI},
                  {"say": listen_instruction(level, g["subtype"], g["no"], choices)}, {"wait": AFTER_INSTRUCTION}]
        for s in g["sets"]:
            no = s["numbers"][0]
            steps += [{"mark": f"問題{g['no']} · {no}番"}, {"say": f"{no}番"}, {"wait": AFTER_NUMBER}]
            if g["subtype"] == "ポイント理解":
                intro = next((l["text"] for l in s.get("script") or [] if l["speaker"] == "N"), "")
                if intro:
                    steps += [{"say": plain(intro)}]
                steps += [{"wait": READING_PAUSE}]
            steps += [{"audio": s["audio"], "set": s["id"]},
                      {"wait": ANSWER_PAUSE.get(g["subtype"], ANSWER_PAUSE_DEFAULT)}]
            done += len(s["items"])
        if not broke and done * 2 >= total and g is not groups[-1]:
            broke = True
            steps += [{"mark": "休憩"}, {"say": BREAK_LINES[0]}, {"sound": "break"}, {"say": BREAK_LINES[1]},
                      {"wait": 2}]
    steps += [{"mark": "終わり"}, {"say": END_LINE}, {"sound": "chime"}]
    return steps


def narrator_lines(steps):
    return [s["say"] for s in steps if "say" in s]
