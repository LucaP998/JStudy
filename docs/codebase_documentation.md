# JStudy: codebase documentation

This document is for whoever changes the code: how the pieces fit together, where things live, and how
to make common changes safely. For installing and using the app, see [README.md](../README.md).

Keep it up to date in the same commit as the code it describes.

---

## 1. The big picture

JStudy has three moving parts. They never call each other directly: everything goes through one
SQLite database.

```
 phone / browser
      │  HTTP (JSON API + one HTML page)
      ▼
 jstudy-web  (Docker container, app/server.py, port 8097)
      │  reads/writes
      ▼
 data/jstudy.db  (SQLite, WAL mode)    data/audio/set<ID>.mp3
      ▲                                       ▲
      │  reads/writes                         │ writes
 jstudy-worker  (host, systemd user service, worker/worker.py)
      ├─► claude -p      writes questions, answers "Ask Claude"
      └─► VOICEVOX       (Docker, started on demand) turns listening scripts into audio
```

| Part | Where it runs | Code | What it does |
|---|---|---|---|
| **Web app** | Docker container `jstudy-web` (`python:3.13-alpine`) | `app/` | Serves the page and the JSON API. Picks the next question, records answers, computes stats and reviews, queues jobs. Never calls Claude. |
| **Worker** | On the host, systemd user service `jstudy-worker` | `worker/` | Runs Claude to write questions and answer "Ask Claude" questions, keeps every category stocked, records listening audio. |
| **VOICEVOX** | Docker container `jstudy-voicevox` (compose profile `tts`) | none (upstream image) | Japanese text-to-speech. The worker starts it when needed and stops it after 10 idle minutes. |

**Why the worker is not in Docker:** it runs the Claude Code CLI with the host user's own login, so
generation counts against that user's Claude subscription. Putting it in a container would mean copying
the login into it.

**Why there is no build step or dependency:** the server is Python standard library only, and the page
is a single HTML file with inline CSS and JS. Nothing to install, nothing to compile.

### How a question gets from Claude to the screen

1. The page calls `GET /api/next` (also every time you press *Next*). The server writes the
   `last_active` timestamp to `meta`: this is the "the student is studying" heartbeat.
2. The worker loop (every 5 s) sees the heartbeat. For each category it counts the unseen questions.
   If a category is low, it inserts an `auto` row in `jobs`.
3. The worker runs the oldest job: it builds a prompt (`build_prompt`), calls `claude -p` with a JSON
   schema, validates each returned set, shuffles the options and inserts rows in `sets`.
4. Listening sets are inserted as `needs_audio`. The worker then voices them with VOICEVOX, writes
   `data/audio/set<ID>.mp3` and marks them `ready`.
5. The next `/api/next` call finds the new `ready` set and sends it to the page.
6. The page posts the answer to `/api/answer`, which stores it in `answers`. Wrong or unsure answers
   start the review cycle (section 6).

---

## 2. Files

```
app/                    mounted read-only into the web container at /app
  server.py             HTTP server + JSON API (stdlib only)
  index.html            the whole UI: HTML, CSS and JS in one file
  levels.py             JLPT structure per level: question types, mock plans, pass marks, scope text
  paper.py              paper mocks: booklets, time limits, instruction lines, listening playlist, furigana rule
  paper.html            the printable exam page (/paper) and the listening player
  kanji_levels.json     kanji per JLPT level ({"N5": "日一…", …}, each kanji at its lowest level)
  store.py              DB connection, schema upgrades, settings (shared with the worker)
  anki.py               optional, read-only Anki integration (ANKI_COLLECTION); off when unset
  schema.sql            SQLite schema
  static/               icons + web app manifest
worker/
  worker.py             the worker (generation, top-up, Ask Claude, audio)
  prompt.md             the general rules Claude follows for every question
  claude_cwd/           empty directory Claude runs in (so it loads no project instructions)
scripts/setup.sh        installer: checks, .env, compose up, systemd unit
compose.yaml            web + voicevox services
compose.override.yaml   (git-ignored, optional) local additions, e.g. the Anki mount + ANKI_COLLECTION
.env / .env.example     machine settings (port, bind address, uid/gid, claude path, VOICEVOX)
data/                   (git-ignored) jstudy.db + audio/
docs/                   this file
```

`app/levels.py`, `app/paper.py` and `app/store.py` are imported by **both** the server and the worker. The worker adds
`app/` to `sys.path` for that.

---

## 3. The database (`app/schema.sql`)

SQLite in WAL mode, so the web app and the worker can read and write at the same time.

- The web container sees it at `/data/jstudy.db` (env `DB_PATH`).
- The worker sees it at `data/jstudy.db` in the repo (env `JSTUDY_DB` overrides it).

Every time either side starts, `store.init()` runs `schema.sql` (all `CREATE ... IF NOT EXISTS`). It
then upgrades old databases: it adds missing columns from its `added` list and fills in the level for
rows written before levels existed.

### Tables

**`sets`**: one exam unit. A set is either a single question or a passage/dialogue with several items.

| Column | Meaning |
|---|---|
| `level` | `N5` … `N1` |
| `category` | `vocab`, `grammar`, `order`, `textgrammar`, `reading`, `listening` |
| `subtype` | Exact JLPT question-type name from `levels.py`, e.g. `漢字読み`, `即時応答` |
| `target` | The word or grammar point tested. Used to avoid repeats and to list mistakes |
| `grammar_id` | Grammar and sentence-order sets: the point in `app/grammar/points.json` they test. Given by Claude in a steered batch, otherwise matched from `target` (`store.match_grammar`; `store.tag_grammar` retries untagged sets at every start, so points added to the list also tag old sets) |
| `steered` | 1 = written for grammar points the worker picked. `assemble` never puts these in a mock |
| `data` | JSON payload, see below |
| `origin` | `auto` (top-up), `request` ("Generate more"), `mock` (written for a running mock), `cram` (written for a cram) |
| `job_id` | The job that produced it |
| `cram_id` | The cram it was written for (cram sets only) |
| `audio` | mp3 file name in `data/audio` (listening only) |
| `status` | `ready`, `needs_audio`, `audio_failed`, `flagged` (reported), `mock` (reserved by the active mock), `cram` (belongs to a cram: never a new question in study or mocks, but can come back as a review), `retired` |
| `flag_note` | Text of the report, or the audio error |
| `no_review` | 1 = "Don't review again" |

The `data` payload:

```json
{
  "passage": "optional, reading / text grammar",
  "script": [{"speaker": "N|M|F", "text": "..."}],
  "items": [{"question": "...", "options": ["...", "...", "...", "..."],
             "answer": 2, "explanation": "...", "audio_options": false,
             "option_times": [[6.75, 10.27], "..."]}],
  "audio_rate": 6.45
}
```

- **Options are stored already shuffled.** `answer` is the index in that stored order. The page shows
  them in the same order, and `answers.chosen` uses the same indices.
- **Text markup**, rendered by `jp()` in the page:
  - `[漢字|かんじ]` is furigana.
  - `【 】` is the underlined part of a question.
  - `（　）` is a blank.
- `audio_options: true` means the options are only heard, not shown before answering (即時応答,
  概要理解).

**`answers`**: one row per answer.

| Column | Meaning |
|---|---|
| `set_id`, `item` | The question. `item` is always the **original** item index in the set |
| `chosen` | Option index picked |
| `correct` | 1 if right |
| `unsure` | 1 if 🤔 was on (counts like a mistake for reviews; still counts as correct in the Profile stats) |
| `mock_id` | Set if answered inside a mock exam |
| `cram_id` | Set if answered inside a cram (the cram's score uses the first answer per question) |

**`jobs`**: the generation queue.

| Column | Meaning |
|---|---|
| `level`, `category`, `count` | What to write |
| `made` | How many have been written so far |
| `focus` | Free text added to the prompt ("Generate more" focus, or the mock's subtype) |
| `origin` | `auto`, `request`, `mock` or `cram` |
| `cram_id` | The cram it writes for (`cram` jobs) |
| `status` | `pending`, `running`, `done`, `failed` or `cancelled` |
| `error` | Error text when `failed` |

**`mocks`**: mock exams.

- `plan` is a JSON list of slots in exam order: `{category, subtype, count, items, set_ids}`.
- `status` is `active`, `done` or `abandoned`.
- `paper` is 1 for a paper mock (printed, answers typed in afterwards; see "Paper mocks").
- While a mock is active, its sets have status `mock` so normal study can't show them. They go back to
  `ready` when it ends.

**`crams`**: cram sessions (many questions on one topic).

- `topic` as typed, `title` a short name from the planner, `size` the questions asked for (10, 20, 30).
- `status`: `planning` (waiting for the worker), `active`, `failed` (planning failed, `error` says why), `done`.
- `plan`: JSON `[{category, subtype, sets, items, angle}]`, written by the worker's planner.

**`asks`**: "Ask Claude" questions.

| Column | Meaning |
|---|---|
| `set_id`, `item` | Which question it is about (original item index) |
| `chosen` | The option the student picked |
| `question` | What the student typed |
| `answer` | Claude's reply |
| `status` | `pending`, `running`, `done` or `failed` |
| `error` | Error text when `failed` |

**`grammar_pages`**: the grammar encyclopedia's explanation pages, one per point (`point_id` = id in
`app/grammar/points.json`). `status` `pending` → `running` → `done` or `failed`; `content` is plain text with
furigana markup, kept once written. "Rewrite this page" (with an optional comment) stores the old text in
`previous` and the comment in `note`, and queues the page again.

**`grammar_practice`**: grammar practice recorded by other study tools through `POST /api/grammar/practice`
(a point used correctly or wrongly outside JStudy's questions). `point_id`, `correct`, optional `said`, `better`,
`source`. `store.grammar_stats` adds these to the answers, so they count everywhere the stats are used (grammar
list, worker steering). Nothing else in the app shows them.

**`meta`**: key/value store for everything else.

| Key | Written by | Meaning |
|---|---|---|
| `level` | web | The level the student picked (`store.current_level`) |
| `settings` | web | JSON of the in-app preferences (section 7) |
| `weekly_goals` | web | JSON of the weekly goals, `{vocab, grammar, reading, listening}` (section 7) |
| `learner_profile` | web | The *About you* text, added to every generation prompt |
| `last_active` | web | Heartbeat: last time the page asked for a question or answered |
| `worker_seen` | worker | Last worker pass. The page shows "Worker offline" if it is old |
| `worker_note` | worker | What the worker is doing right now ("Claude is writing 6 N3 vocab sets…") |
| `worker_warning` | worker | Claude login problem, or "API key, billed per token" |
| `auto_paused` | worker | Why automatic generation is paused (usage limit), `""` if it isn't |
| `usage` | worker | JSON: `{five_hour: {used, resets_at, status}, seven_day: {...}, checked_at}` |
| `auth_checked` | worker | Time of the last `claude auth status` check |
| `engine`, `engine_used` | worker | VOICEVOX running or stopped, and when it was last used |

### Looking at the data

```sh
sqlite3 /opt/jlpt/data/jstudy.db
.mode box
select id, level, category, subtype, target, status from sets order by id desc limit 20;
select * from jobs order by id desc limit 10;
select key, substr(value,1,80) from meta;
select id, level, subtype, flag_note from sets where status = 'flagged';
```

---

## 4. The web server (`app/server.py`)

A `ThreadingHTTPServer` with one `Handler` class:

- `do_GET` and `do_POST` are plain `if/elif` chains on the path.
- Each request opens its own DB connection (`with db() as conn:` commits on success).
- Everything is scoped to the current level (`store.current_level`). Data of other levels stays in the
  database untouched.

### API

| Method + path | What it does |
|---|---|
| `GET /` | The page (`index.html`, read from disk on every request) |
| `GET /static/<file>`, `/favicon.ico` | Icons and manifest |
| `GET /audio/<file>.mp3` | Listening audio, with HTTP Range support (iOS Safari needs it) |
| `GET /api/next?mode=&exclude=` | Next set to show. `mode` is `mix`, `review` or a category. `exclude` is the recently shown set ids |
| `GET /api/anki/today` | Optional Anki integration: `{configured, reviews_today, cards_today, day_start, last_change}`, or `{configured: false}` / `{configured: true, error}`. Counts revlog rows since Anki's day start (`rollover` hour, default 4), leaving out manual reschedules (ease 0, type 4). Reads a copy of the collection + WAL in a temp folder, cached 30 s |
| `GET /api/goals?recap=` | Weekly goals (`goals_view`): `{goals, on, units, categories, now, day, this, last}`. `this`/`last` = `{start, end, goals: {goal: {done, answered, correct, target, met, pace?, behind?, suggest?}}}`; `pace` = `target × day ÷ 7` rounded down (day 1 = Monday), `suggest` = what catches up, rounded up to 5 questions. `recap=1` adds `last.anki` (`anki.period`: reviews, days, new, retention) when the Anki integration is on |
| `POST /api/goals` | `{vocab, grammar, reading, listening}` (whole numbers 0–1000, 0 = no goal) → saved in `meta.weekly_goals`, returns the new `/api/goals` |
| `POST /api/answer` | `{set_id, item, chosen, unsure, mock_id?, cram_id?}` → `{correct, answer, answer_id}` |
| `POST /api/undo` | `{answer_id}`: deletes the latest answer, only if under 10 minutes old |
| `POST /api/flag` | `{set_id, note}`: "Report a problem", sets status `flagged` |
| `POST /api/review/drop` | `{set_id}`: "Don't review again" (`no_review = 1`) |
| `POST /api/review/drop_all` | Settings > "Clear all reviews": `no_review = 1` on every set of the current level in the review cycle; returns `{n}` |
| `GET /api/stats` | Everything the header and the Profile/Settings pages show |
| `POST /api/level` | `{level}`: switch level. Cancels pending `auto` jobs of the old level |
| `POST /api/generate` | `{category or "mix", count, focus, level?}`: queues `request` jobs |
| `GET /api/profile`, `POST /api/profile` | *About you* text (max 4000 characters) |
| `GET /api/settings`, `POST /api/settings` | Preferences. Validation errors return 400 with a readable message |
| `GET /api/mock` | The active mock (filled from unseen sets as they arrive), or the history |
| `POST /api/mock/start` | `{size: half or full, paper: true/false}` |
| `GET /api/mock/paper?furi=exam\|all\|none&break=0\|1[&id=]` | The running paper mock, or with `id` a finished one (replay its listening or reprint it; nothing is assembled): `booklets` (title, minutes, 問題 `groups` with instruction lines and the printed question `numbers`), the listening `playlist`, `answered`, and `missing_sets`, `writing`, `missing_audio`, `ready` |
| `POST /api/mock/sheet` | `{answers: {"set_id:item": option or null}}`: the answer sheet of the running paper mock. Replaces earlier sheet answers; blanks aren't stored (they count as wrong) |
| `POST /api/mock/finish`, `/api/mock/abandon` | End it. `abandon` with `{discard: true}` deletes it and its answers |
| `POST /api/mock/delete` | `{id}`: delete a finished mock |
| `GET /api/mock/result?id=` | Scores per section and slot, plus the mistakes to review |
| `GET /api/cram` | The running cram (with the next unanswered question in `next`), or the start page data: history and `suggestions` (from recent mistakes) |
| `POST /api/cram/start` | `{topic, size}`. One cram at a time, and not during a mock (nor a mock during a cram) |
| `POST /api/cram/again` | `{id}`: a new cram with the same topic and size |
| `POST /api/cram/retry` | Plan a `failed` cram again |
| `POST /api/cram/finish`, `/api/cram/discard` | End the running cram (keeps answers) or delete it with its answers. Pending cram jobs are cancelled |
| `POST /api/cram/delete` | `{id}`: delete a finished cram and its answers |
| `GET /api/cram/result?id=` | Score, score per type, and the answered questions to review |
| `POST /api/ask` | `{set_id, item, chosen, question}` → `{id}`. At most 3 pending at a time (429 otherwise) |
| `GET /api/ask?id=` | Poll one ask: `{status, answer, error}` |
| `GET /api/asks?set_id=&item=` | Earlier asks about that question (chat history) |
| `GET /api/grammar?level=` | Grammar points of the level (default: the current one), each with `stats` (`{answered, correct, wrong, last}` or null) and `page` (an explanation exists) |
| `GET /api/grammar/point?id=` | One point: `point`, `stats`, `page` (`{status, content, error}` or null) and the 8 latest answers to questions on it |
| `POST /api/grammar/practice` | For other study tools: record that a grammar point was used correctly or wrongly outside JStudy (e.g. while speaking). `{point_id}` or `{form, level}` (matched with `store.match_grammar`), `correct`, optional `said`, `better`, `source`. Saved in `grammar_practice` and counted in `store.grammar_stats` like an answer, so it steers which points get practised. Doesn't count as using the app (no generation starts). 404 if no point matches |
| `POST /api/grammar/explain` | `{id}`: queue the point's explanation page (again, if it failed). The worker writes it in its "Ask Claude" thread |
| `POST /api/grammar/rewrite` | `{id, note}`: rewrite a written page. The current text moves to `previous`, the optional comment to `note`, and Claude writes a new version from both (`REWRITE_NOTE`). 409 if the page isn't written yet |

### Picking the next question (`pick_next`)

- **`review` mode:** the due set that has waited longest. If none is due, it explains how many are
  waiting.
- **Other modes:** if a review is due, it is shown 35% of the time (`REVIEW_SHARE`). Otherwise the page
  gets an unseen `ready` set:
  - **`mix`:** picks a category at random, weighted by `MIX_WEIGHTS` × the recent error rate in that
    category.
  - **Within the category:** `request` sets come first, then the oldest.
- Sets reserved by a running mock are never shown here. Cram sets (status `cram`) only appear here as
  reviews, never as new questions.

### Mock exams

1. `start_mock` copies the level's plan (`levels.mock_plan`) into `mocks.plan`.
2. `assemble` fills each slot with unseen sets of the right subtype and marks them `mock`.
3. For what's missing, `start_mock` queues `mock` jobs whose `focus` names the exact subtype.
4. `assemble` runs again every time the page loads the mock, so slots fill up as Claude writes.
5. `end_mock` puts unused sets back to `ready` and turns leftover `mock` jobs into normal `auto` ones.
6. Scores (`mock_scores`) use the sections and pass marks in `levels.SCORING`. The page turns them into an
   estimated real-exam score and 合格/不合格 (`examEstimate`).
7. `item_numbers` numbers every question in exam order (Q1, Q2…). Unwritten sets keep their places, so the
   numbers shown during the mock and on the results page match.

### Paper mocks (`app/paper.py`, `app/paper.html`)

A paper mock is a normal mock (`mocks.paper = 1`, same plan, `assemble` and scoring) that is printed
instead of answered on screen.

1. `paper_view` builds the booklets of the real exam (`paper.BOOKLETS`: N5–N3 three, N2/N1 two), each with
   its official minutes (a half mock gets the same share of time as of questions, `booklet_minutes`).
   Every slot is a 問題 with its printed instruction line (`INSTRUCTIONS`, simpler kana wording for N5/N4
   in `INSTRUCTIONS_EASY`). Written question numbers run on through a booklet; listening numbers restart
   in every 問題 (1番, 2番…).
2. Furigana: `furi=exam` keeps a reading only on words with a kanji above the level (`exam_furigana`, using
   `kanji_levels.json`), which is the rule of the real papers. `all` keeps them all; `none` is dropped by
   the page.
3. The listening section is a `playlist` of steps: `say` (a narrator line, recorded by the worker as
   `paper-<sha1 of CLIP_VERSION, level, text>.mp3`, slower than the conversations: `NARRATOR_RATE`), `sound` (`paper-chime.mp3` before each 問題, `paper-break.mp3` for the optional
   break), `audio` (a set's own mp3), `wait` (silence: `ANSWER_PAUSE`, `READING_PAUSE` for ポイント理解,
   whose question is read first) and `mark` (label on screen). The page plays it in one `<audio>` element
   (phones only let audio started by a tap keep playing) with timers for the silences, and asks for a
   screen wake lock where the browser allows it. The pause lengths are estimates.
4. The worker's `make_paper_audio` (every pass, for the running paper mock and the latest finished ones, whose
   listening can be replayed from the results page via `/paper?id=`) records the narrator lines
   the playlist needs and makes the chime and break music with `tone_frames` (generated, no files to license).
5. Printing (`renderPaper`): the chosen booklets (cover + questions), then optionally one 解答用紙 per
   booklet (`answerSheet`: name boxes, notes with marking examples, a row of ovals per question grouped by
   問題). The booklets exist in the page only for printing (hidden on screen). The page lays out every
   printed page itself (`layoutPages`, `.pg` boxes of a fixed content height, `PAGE_MM`), so the printer's
   page breaks are exactly ours and the page count is exact. Rules follow the real papers: a 問題 is a list
   of pieces that are never cut (one question, or a passage with its questions; the 問題 header belongs to
   the first piece), reading 問題 and every listening 問題 start a new page, the listening メモ fills the
   page. A piece taller than a page is split (passage, then each question); a part still too tall, and an
   answer sheet that doesn't fit, are shrunk with `zoom`. With "double-sided", a blank page (`.padpage`)
   follows each part with an odd number of pages except the last (browsers ignore `break-before: right`).
6. `ready` = no sets still being written (sets that couldn't be written are left out) and every audio file
   present. The page prints with the browser (A4 `@page` CSS); nothing is rendered on the server.
7. A paper mock can wait printed for days, so `one_pass` treats it as a running mock (no automatic
   top-ups) only while its sets are still being written.
8. The answer sheet (Mock exam page, `renderPaperMock`) keeps marks and 🤔 unsure flags in `localStorage` until saved, then
   `POST /api/mock/sheet` and the normal finish → results.

### Cram sessions

1. `POST /api/cram/start` inserts a `crams` row with status `planning`.
2. The worker's `plan_cram` (next pass) makes one Claude call (`cram_plan_prompt`, schema
   `CRAM_PLAN_SCHEMA`): which of the level's question types can test the topic in their authentic format,
   how many sets each, and an `angle` (what to practise). It keeps at most `CRAM_TYPES_MAX` types and about
   `size` questions, saves the plan and queues one `cram` job per category whose `focus` lists the subtypes
   and angles. If nothing fits, the cram becomes `failed`.
3. `run_job` writes the sets with `cram_id` and status `cram` (listening: `needs_audio` first, then
   `cram`). For cram jobs, `build_prompt` leaves out the recent-mistakes block, and the "targets already
   used" list only covers this cram.
4. `cram_view` hands the page the first unanswered question (sets in the order written). The page shows
   it with the normal question card, so answers and explanations appear right away.
5. Cram sets never count as stock for top-ups (`top_up_plan`) or as unseen questions, but wrong answers
   enter the review cycle (`review_state` includes status `cram`).

---

## 5. The worker (`worker/worker.py`)

### Main loop (`one_pass`, every 5 s)

1. Writes `worker_seen` and checks the Claude login once an hour (`check_auth`).
2. If the student is studying (heartbeat within 45 min, `ACTIVE_WINDOW`), or the *When* setting is
   "anytime":
   - Computes the top-up plan (`top_up_plan`): per category, if unseen + coming < `low`, queue enough
     to reach `fill`. `TOPUP` holds those numbers, multiplied by the *Questions kept ready* setting.
   - Refreshes the usage reading with a tiny Haiku call if it's older than 10 min (`refresh_usage`).
   - If usage is above a pause limit (`auto_paused`), it doesn't queue anything and writes the reason
     to `meta.auto_paused`.
   - During an active mock it doesn't queue top-ups either.
3. Runs **one** job (`run_job`):
   - Before that, a cram waiting to be planned is planned (`plan_cram`, see section 4).
   - Order: `request`, `mock` and `cram` jobs first, then the current level, then the oldest.
   - While paused or during a mock, only those run.
   - A `cram` job stops if its cram was finished or discarded.
4. Records pending listening audio. With no job to run, re-records a few listening sets recorded at another
   speed (`rerecord_audio`). Stops VOICEVOX if it has been idle 10 minutes.

`run_job` asks Claude for at most `BATCH[category]` sets per call (6 vocab, 1 text-grammar passage, …)
until the job's count is reached:

- After two consecutive failures it marks the job `failed`.
- An `auto` job stops if the level was switched, and goes back to `pending` if a mock starts.

A second thread, `ask_loop`, answers "Ask Claude" questions. It has its own DB connection and runs
independently, so a question doesn't wait behind a generation batch. On start it resets `running`
asks to `pending`, in case a restart interrupted them.

### Calling Claude (`claude_call`)

```
claude -p --model <opus|sonnet|haiku> <CLAUDE_LOCKDOWN flags> --output-format stream-json --verbose
       [--json-schema <SCHEMA_JSON>]      # for question generation
```

- **Lockdown flags:** no tools, no MCP servers, no slash commands or skills, no session saved. The cwd
  is the empty `worker/claude_cwd/`. Claude can only read the prompt and answer.
- **The prompt goes in on stdin.** The output is a stream of JSON lines:
  - `rate_limit_event` lines carry the subscription usage. `save_usage` stores them in `meta.usage`,
    and that's where the header's usage bars come from.
  - The `result` line carries `structured_output`, which follows `SCHEMA_JSON`.
- **The model** comes from the settings on every call, so a change in the app applies to the next
  batch with no restart.

### The generation prompt (`build_prompt`)

It is put together from these parts, in order:

1. `worker/prompt.md`, with `{LEVEL}` replaced. It holds the quality bar, the authenticity rules, the
   furigana markup and the field meanings.
2. `levels.SCOPE[level]`: vocabulary and kanji size, and typical grammar for the level.
3. `CATEGORY_RULES[category]`: the format of that category. For example, the sentence-ordering
   "one order only" rule lives here.
   For N2/N1, `UPPER_RULES` adds a text-style rule for reading (published-essay register, abstract
   themes, （注） notes for words above the level) and an option-design rule for grammar (classic,
   near-miss and clause/keigo-direction items, roughly evenly). They came from comparing JStudy's N2 sets
   with a prep book's practice tests: same lengths and formats, but plainer texts and easier options.
4. `levels.subtype_lines`: each subtype with its share of the real exam and a format description.
5. *About the student*: `meta.learner_profile`, if set.
6. The student's recent mistakes in this category (`recent_mistakes`): at most 8 distinct targets.
   A target stops appearing once 2 newer sets have practised it (`REPRACTICE`).
7. The last 150 targets of the category, which must not be reused (`AVOID_TARGETS`).
7b. Grammar and sentence-order batches of `auto` or `request` jobs without a focus (never mock or cram
   jobs) get `grammar_section`: about n + 4 points from `pick_grammar_points`, a weighted random draw of
   the level's points (never tested 3; tested 0.5 + 3 × smoothed error rate + up to 1 for 30 days unseen),
   leaving out points of unseen sets and of the latest 40 sets. Claude returns the point's id in
   `grammar_id`; such sets are saved with `steered = 1`. Exception: an `auto` batch is written neutral while
   fewer unseen neutral sets of the category are ready than a full mock needs (`mock_reserve_low`), so mocks
   never wait for these sections. `pick_next` shows steered sets before neutral ones for the same reason.
8. For reading, text grammar and listening, `variety_briefs`:
   - Gives each set a random topic area from `TOPICS`. Reading also gets a random kind of text from
     `TEXT_TYPES` (説明文, 随筆, 意見文, column); listening gets a scene from `LISTENING_SCENES` (work, school,
     home, shop, phone call, station, clinic…). Without this, Claude keeps writing the same few stories and
     sets most dialogues at the office.
   - Lists the last 15 passages or conversations (`RECENT_PASSAGES`) so their story, theme or conclusion
     isn't repeated.
   - Add entries to `TOPICS` or `LISTENING_SCENES` to widen the variety.
9. The focus of a "Generate more" request or mock job.
10. "Now write exactly N new set(s)".

After the call, each set goes through these steps:

- `canonical_subtype` maps Claude's subtype text to the exact name in `levels.py`. Mock slots match on
  it.
- `valid_set` checks the shape:
  - 4 distinct options (3 for 即時応答), and `answer` in range.
  - A `passage` for reading and text grammar.
  - A `script` for listening.
- `shuffle_options` shuffles the options, because LLMs favour certain answer positions. It also sets
  `audio_options` for 即時応答.

### Grammar points and pages

- `app/grammar/points.json`: one point per line, `{id, form, variants, kind, meaning, levels}`. IDs are
  permanent (answers are counted per id): never renumber or reuse one, only append. A point can have
  several levels (many N2 textbook points are also N3). Homonyms are separate points with a `（…）` note in the
  form, e.g. `〜と（条件）`.
- `store.py`: `grammar_points`, `grammar_for(level)`, `match_grammar(target, level)`, `tag_grammar`,
  `grammar_stats` (counts every level's answers, so a point practised at N3 shows at N2 too).
- Pages: table `grammar_pages`. Opening a point without a page queues one; `grammar_page_step` (in the
  ask thread, after pending asks) writes it with `GRAMMAR_PAGE_PROMPT` and it is kept. A rewrite adds
  `REWRITE_NOTE` with the previous text and the student's comment, so the same mistake isn't repeated.
- To add a point: append a line with the next id. To fix a wrong tag, add a variant or set `sets.grammar_id`.

### "Ask Claude" (`ask_loop`, `answer_ask`)

The prompt has four parts:

1. `ASK_PROMPT`: teacher persona, answer in the student's language, plain text, furigana markup.
2. `ask_context`: the passage or script, the question, the numbered options, the right answer, what
   the student chose, and the explanation the app showed.
3. Up to 6 earlier Q&As about the same question.
4. The new question.

No JSON schema is used: the plain-text `result` is stored as the answer. The page polls
`/api/ask?id=` every 1.5 s and gives up after 4 minutes.

### Audio (`make_pending_audio`, `make_audio`)

1. `ensure_engine` starts VOICEVOX with `docker compose --profile tts up -d voicevox` and waits until
   `/version` answers. It skips this with `JSTUDY_MANAGE_VOICEVOX=0`.
2. `audio_segments` turns the script into (voice, text, pause) segments:
   - Voices:
     - Narrator: style 30.
     - Man: one random voice from `MALE`.
     - Woman: one random voice from `FEMALE`.
   - Pauses: `PAUSE_LINE` (0.6 s) between lines, `PAUSE_BLOCK` (1.4 s) next to the narrator. Spoken options
     follow the official N2 sample audio: `BEFORE_OPTIONS` (3 s after a 即時応答 statement, else 2 s), then
     each number, `OPTION_AFTER_NUMBER` (1 s), the option, `OPTION_AFTER` (2 s). Changing pauses doesn't
     re-record anything: only sets recorded after the change get them.
   - Furigana markup is stripped (`plain`).
   - `fix_interjections` reshapes ううん ("no": two beats, pitch dip) in the audio query; VOICEVOX reads it
     like うん ("yes").
   - うーん is banned from listening scripts: VOICEVOX can't say it naturally (it sounds like "う、うん" =
     yes). The prompt says so, and `strip_hmm` removes any that slip through when sets are saved.
   - `AUDIO_FIX` is stored as `data.audio_fix`; bumping it re-records the sets that contain ううん
     (`rerecord_audio`).
   - When the options are only heard (`audio_options`), they're read out at the end ("いち … に …").
3. Each segment gets an `/audio_query`. The whole set is then slowed or sped up by one factor
   (`speedScale`) so the speakers talk at `LEVEL_RATE[level]` mora per second (the measured averages of
   the official JLPT audio + 5%; N3 = 6.45). Measured over the speakers' lines, pauses inside a line
   included (`speech_rate`), so natural differences between lines and voices stay. Then `/synthesis`, and
   the WAVs are joined with silence.
4. ffmpeg encodes the result to a 64 kbps mono mp3.
5. If any step fails, the set is marked `audio_failed` and the error goes into `flag_note`.
6. For spoken options, `make_audio` also saves `option_times` (`[[start, end], …]` in seconds) on the item.
   The page uses them for the ▶ next to each answer in the transcript (`optPlay`), which plays just that
   answer.
7. `data.audio_rate` records the speed used. `rerecord_audio` re-records sets whose rate doesn't match
   `LEVEL_RATE` (or that lack `option_times`), a few per idle pass, as `set<ID>-r<rate×100>.mp3`: a new
   name because browsers cache audio for a year. The old file stays in `data/audio` until removed by
   hand. A re-recording never reuses a file name (adds `-2`, `-3`…). `data.rerecord = true` forces one.
   So changing `LEVEL_RATE` re-records every set of that level by itself. Only sets the app can still show are
   redone (`reachable_sets`: unseen, still reviewable, or in a mock/cram); old answered ones keep their audio.

---

## 6. Reviews

Review logic lives in `server.py → review_state`. It is computed from `answers` on every request and
nothing extra is stored.

- Each **(set, item)** is tracked on its own: in a 4-question reading set, only the items you got wrong
  come back.
- An answer that is wrong, or marked 🤔 unsure, is a "bad" attempt. It restarts that item's steps.
- Steps come from the settings (`review_steps`, in minutes; default 10 min, 1 day, 3 days).
- After the last bad attempt, `goods_after` counts the correct answers. The item is due once
  `steps[goods_after]` has passed since its last answer.
- When `goods_after` reaches the number of steps, the item leaves the cycle.
- Only `ready` sets count, and not sets with `no_review = 1` ("Don't review again").
- **Partial sets:** `set_payload(row, "review", only_items)` sends only the due items, plus:
  - `item_map`: their original indices.
  - `item_count`: the full count.

  The page uses `item_map` to post answers under the original index. Always use the original index
  when storing anything about an item (`answers.item`, `asks.item`).

---

## 7. Settings

There are two kinds of settings.

**In the app** (☰ → Settings → Preferences). These are stored as JSON in `meta.settings`. Validation is
in `store.clean_settings`, defaults in `store.DEFAULT_SETTINGS`:

| Key | Default | Used by |
|---|---|---|
| `model` | `opus` | Worker, on every Claude call |
| `pause_5h`, `pause_week` | 85, 90 (%, or `null` = never) | Worker, `auto_paused` |
| `review_steps` | `[10, 1440, 4320]` (minutes, 1–5 steps) | Server, `review_state` |
| `stock` | `normal` (`small` ×0.5, `large` ×2) | Worker, `top_up_plan` |
| `schedule` | `studying` (or `always`) | Worker, `one_pass` |

Both processes read them fresh from the database, so changes apply right away.

**Weekly goals** (☰ → Settings → Weekly goals) are kept apart, in `meta.weekly_goals`
(`store.get_goals`/`save_goals`; all 0 = off, the default). `store.GOALS` maps each goal to the categories it
counts and its unit: `grammar` counts grammar, order and textgrammar questions; `reading` counts texts
(distinct sets), the others questions. `store.goal_counts` counts every answer in the time range, at any level
and from any page. The page shows them in `goalRow` (Study: a panel `.gC` on wide screens, one line of meters
`.gA` on phones ≤480 px, switched by CSS), `goalsCard` (Profile, live part `goals`) and `goalsSettingsCard`.

**Machine settings** go in `.env`: port, bind address, uid/gid, claude path, VOICEVOX URL and whether
to manage it. Docker Compose reads it for the web container. The worker reads it itself (`load_env`;
real environment variables win). A change needs `docker compose up -d` and a worker restart.

---

## 8. The page (`app/index.html`)

One file: `<style>`, a small static `<header>`, an empty `<main id="main">`, and one `<script>`. All
content is rendered as HTML strings into `#main`, then event handlers are bound.

### State

- **`st`**: the main state object.
  - `tab`: `study`, `mock`, `cram`, `grammar`, `profile` or `settings` (`QUESTION_TABS` = the first three).
  - `mode`: `mix`, `review` or a category (Study page chips).
  - `cards`: the question card state (`set`, `item`, `answered`…) of the page you left, so Study and
    Cram each keep their own question (`goTo` swaps them).
  - `set`, `item`: the set on screen and which of its items.
  - `answered`, `unsure`, `chosen`: the current answer.
  - `recent`: set ids not to repeat right away.
  - `stats`: the last `/api/stats` result.
  - `goals`: the last `/api/goals` result (fetched with the stats, `refreshGoals`); `goalsDraft`: unsaved goal inputs.
  - `speed`: audio playback speed.
  - `gen`: the "Generate more" form.
  - `ask`: the Ask Claude chat for the current question.
- **`mk`**: the mock exam state. **`cr`**: the cram state (`data` = last `/api/cram`, `result`, start form).
- **`gr`**: the Grammar page: `data` (the list), `point` (open point id, or null for the list), `view`
  (last `/api/grammar/point`), `q` and `filter` (search box and chips), `from` (the tab to go back to when
  the point was opened from a question's 📕 link: `grammarLink`, `openGrammar`). The open point polls every
  3 s while its page is being written. The Grammar tab is left out of the 10-second stats refresh.
- **`localStorage`**: remembers `mode`, `speed` and `furi` (the furigana mode).

### Helpers

- `$`: `querySelector`.
- `esc`: HTML-escape.
- `jp`: escape plus the markup: ruby, 【 】 underline, `**bold**`. `fixRuby` first repairs furigana slips
  (`漢字[|かんじ]`, `漢字[かんじ]`); the worker does the same before saving a set (`fix_ruby`).
- `api(path, body?)`: GET, or POST with a JSON body.
- `toast`: a short pop-up message.

### Flow

| Function | Role |
|---|---|
| `loadNext` → `render` | Fetches `/api/next` and draws the question card. With nothing to show, it retries every 8 s |
| `answer(i)`, `showResult` | `answer` posts the answer and keeps the reply in `st.result`; `showResult` colours the options and shows the explanation, transcript, Ask Claude, Undo, Report, Next. `render` calls it again for an answered card, e.g. after coming back from a grammar page |
| `next`, `undo`, `flag` | Next question, take the answer back, report a problem |
| `askButton`, `bindAsk`, `toggleAsk`, `sendAsk`, `pollAsk`, `loadAskHistory`, `renderAskLog`, `fmtAnswer` | The Ask Claude panel. `askButton(set_id, item, chosen)` makes a button + panel for any question (study card, mock results); one panel is open at a time and the chat lives in `st.ask`. `keepVisible` scrolls the text box just above the phone keyboard (a smooth `scrollIntoView` made phones jump to the page bottom) |
| `mtState`, `mtTick`, `mtHtml`, `mtBind`, `mtPaused` | Mock timer: total time and time on the current question, stored per mock in `localStorage.mockTimer` (browser only, not the database). Ticks once a second while the mock question screen is open; gaps over 5 minutes between ticks (closed tab, phone asleep) are not counted. While paused, options/Next/player/keys are blocked (`.paused` on the card). Hiding (`localStorage.mockTimerHidden`) also unpauses |
| `blanks`, `passageHtml`, `questionHtml` | 文章の文法 blanks （1）…（5） drawn as boxes; the one the current question asks about is filled |
| `dropBtn`, `bindDrop` | "Don't review again" (review cards only) |
| `loadMock`, `renderMock`, `mockSelect`, `mockConfirm`, `finishMock`, `stopMock`, `renderMockResult` | Mock exams. No feedback until the end |
| `loadCram`, `renderCram`, `cramHead`, `finishCram`, `discardCram`, `cramAgain`, `openCramResult`, `renderCramResult` | Cram page. A question is drawn by `render()` with `cramHead()` on top; the other screens (start, planning, waiting, stop, results) by `renderCram` |
| `reviewList`, `bindReviewList`, `reviewHtml` | Results review with the "Mistakes & unsure / All" switch (mock and cram). Passage and transcript sit above the question, collapsed in `<details>` |
| `refreshStats` → `renderModes`, `renderUsage` | Header: level badge, mode chips with counts, usage bars |
| `renderStats` | Draws the Profile or Settings page depending on `st.tab` |
| `bindProfile`, `bindGenerate`, `settingsCard`, `bindSettings` | Forms on those pages |
| `goTo(tab)`, `toggleNavMenu` | The ☰ menu (`PAGES` lists the pages; one-element entries are section labels or separators). The JStudy logo (`#homeBtn`) goes to Study |
| `toggleLevelMenu`, `setLevel`, `renderWelcome` | Level picker. The welcome screen appears before the first level is chosen |
| `applyFuri`, `toggleFuriMenu` | Furigana: off, tap to reveal, or always on. Done with a class on `<body>` |

### Timers and keys

- **Timers:**
  - `/api/stats` refreshes every 60 s on the Study page.
  - The Profile or Settings page fetches `/api/stats` every 10 s and swaps only its live parts
    (`liveParts`, `updateLive`: elements marked `data-live`, redrawn only when their HTML changed).
    Forms, the scroll position and open `<details>` are left alone.
- **Keyboard:** `1`–`4` answer, `Enter` next, `u` undo, `p` play.
- **Text boxes:** text fields carry `autocomplete="off"` and password-manager ignore attributes, so
  Firefox and browser extensions don't show suggestion dropdowns.
- **Mobile:** the layout is phone-first. Text boxes use a 16 px font so iOS doesn't zoom in.

---

## 9. Exam structure (`app/levels.py`)

Everything level-specific is data in this file:

- **`STRUCTURE[level]`:** a list of `(category, subtype, sets in a full mock, sets in a half mock, items
  per set)` in exam order. It drives:
  - the mock plans;
  - each subtype's share in the prompt;
  - the subtypes Claude may use.
- **`SCORING[level]`:** scored sections, max points and official pass marks:
  - N3, N2, N1: three sections of 0–60.
  - N4, N5: 言語知識・読解 0–120 plus 聴解 0–60.
- **`SCOPE[level]`:** the size of the level and its typical grammar. It goes into every prompt.
- **`_LEN`:** passage lengths and dialogue line counts per level.
- **`subtype_desc`, `_integrated`:** the format description of each subtype in the prompt.

---

## 10. Common changes

**Change how questions are written** (more of something, a new rule, a recurring mistake):
1. Rules for every category go in `worker/prompt.md`.
2. Rules for one category go in `CATEGORY_RULES` in `worker.py`.
3. A subtype's format goes in `subtype_desc` in `levels.py`.
4. Restart the worker only if you changed a `.py` file. `prompt.md` is read on every batch.
5. Look at the next batches in the log, then check them in the app.

**Fix a reported question at the source:**
1. Find it with `select id, data, flag_note from sets where status = 'flagged'`.
2. Work out which rule would have prevented it, and add that rule to the prompt (see above).
3. Reported sets are already out of circulation, so the database doesn't need fixing.

**Add an in-app setting:**
1. Add it to `DEFAULT_SETTINGS` and `clean_settings` in `store.py`.
2. Add a control in `settingsCard` and read it in `bindSettings` (`index.html`).
3. Use it via `store.get_settings(conn)` wherever it's needed.
4. Restart both the web container and the worker.

**Add a column or table:**
1. Add it to `schema.sql`.
2. For a new column in an existing table, also add it to the `added` list in `store.init`. Existing
   databases don't get it from `CREATE TABLE IF NOT EXISTS`.

**Add an API endpoint:** add a branch in `do_GET` or `do_POST` in `server.py`, then restart the web
container.

**Change the exam structure** (counts, a new subtype): edit `STRUCTURE`, and `subtype_desc` if it's a
new subtype. Restart both.

---

## 11. Running, restarting, testing

### What needs a restart after a change

| Changed | Do |
|---|---|
| `app/index.html` | Nothing: it's read from disk on every request. Just reload the page |
| `app/server.py` | `docker restart jstudy-web` |
| `worker/worker.py` | `systemctl --user restart jstudy-worker` |
| `worker/prompt.md` | Nothing: it's read on every batch |
| `app/paper.html` | Nothing: read from disk on every request |
| `app/store.py`, `app/levels.py`, `app/paper.py`, `app/schema.sql` | Restart **both** |
| `.env`, `compose.yaml` | `docker compose up -d` and restart the worker |

### Logs

```sh
journalctl --user -u jstudy-worker -f     # worker: jobs, Claude calls, audio, asks
docker logs jstudy-web                    # web server (request logging is off; only crashes show)
```

### Testing safely on a copy of the data

Never test against the live database. Copy it, then point a second server and/or worker at the copy:

```sh
sqlite3 /opt/jlpt/data/jstudy.db ".backup /tmp/test.db"

# second web server on another port, using the copy (needs Python 3.9+ on the host)
cd /opt/jlpt/app && DB_PATH=/tmp/test.db AUDIO_DIR=/opt/jlpt/data/audio PORT=8199 python3 server.py

# the worker reads JSTUDY_DB, NOT DB_PATH
JSTUDY_DB=/tmp/test.db python3 /opt/jlpt/worker/worker.py --once
```

> **Trap:** the server uses `DB_PATH` but the worker uses `JSTUDY_DB`. Running the worker with only
> `DB_PATH=...` set silently uses the **live** database.

- `--once` does a single pass and does **not** start the Ask Claude thread.
- A worker run uses real Claude usage if it has jobs to run.
- To stop the test server, find its process with `ss -tlnp | grep 8199` and kill that PID.

### Quick checks before committing

```sh
python3 -m pyflakes app/*.py worker/worker.py      # or: docker run --rm -v "$PWD":/s -w /s python:3.13-alpine sh -c "pip -q install pyflakes && pyflakes app worker"
# page JS syntax: copy the last <script> block into page.mjs, then
node --check page.mjs
```

---

## 12. Gotchas

- **Item indices:** in reviews, `st.item` is the index in the trimmed list. The original index is
  `st.set.item_map[st.item]`. Everything stored uses the original.
- **Option order is fixed at generation time.** Don't shuffle in the page: `chosen` and `answer` both
  refer to the stored order, and explanations quote option text, never numbers.
- **Mock sets have status `mock`.** Code that counts "ready" sets doesn't see them while a mock runs.
  This is intentional.
- **Switching level** cancels pending `auto` jobs of the old level. `request` and `mock` jobs still
  run.
- **Usage numbers** only arrive with Claude calls. When nothing is running, `refresh_usage` makes a
  tiny Haiku call at most every 10 min, and only while studying or when there's work queued.
- **Times** are local time strings (`YYYY-MM-DD HH:MM:SS`) everywhere. The web container mounts
  `/etc/localtime` so both sides agree.
- **The web app has no login.** Anyone who can reach port 8097 can spend your Claude usage. Keep it on
  the LAN or Tailscale.
- **File ownership:** the web container runs as `JSTUDY_UID:JSTUDY_GID`, the same user as the worker,
  so both can write `data/`.
