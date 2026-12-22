-- JStudy database (SQLite). Shared by app/server.py (container) and worker/worker.py (host).
-- A "set" is one exam unit: a single question, or a passage/dialogue with
-- several items. Payload format: see README.md. Older databases are upgraded
-- by store.init() (missing columns are added there).
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS sets (
    id          INTEGER PRIMARY KEY,
    level       TEXT,               -- N5 … N1
    category    TEXT NOT NULL,      -- vocab | grammar | order | textgrammar | reading | listening
    subtype     TEXT,               -- e.g. 漢字読み, 文脈規定, 即時応答 (exact names from levels.py)
    target      TEXT,               -- word / grammar point tested (dedup, stats)
    grammar_id  TEXT,               -- point in app/grammar/points.json (grammar / order sets), see store.tag_grammar
    steered     INTEGER NOT NULL DEFAULT 0,     -- 1 = written for chosen grammar points (never used in mocks)
    data        TEXT NOT NULL,      -- JSON payload
    origin      TEXT NOT NULL DEFAULT 'auto',   -- auto | request | mock | cram
    job_id      INTEGER,
    audio       TEXT,               -- mp3 file name in data/audio (listening)
    status      TEXT NOT NULL DEFAULT 'ready',  -- ready | needs_audio | audio_failed | flagged | mock | cram | retired
                                    -- (cram = written for a cram session: never in normal study or mocks)
    flag_note   TEXT,
    no_review   INTEGER NOT NULL DEFAULT 0,     -- 1 = "don't review again" (left the review cycle)
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS answers (
    id          INTEGER PRIMARY KEY,
    set_id      INTEGER NOT NULL REFERENCES sets(id),
    item        INTEGER NOT NULL DEFAULT 0,
    chosen      INTEGER,
    correct     INTEGER NOT NULL,
    unsure      INTEGER NOT NULL DEFAULT 0,
    mock_id     INTEGER,
    answered_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS answers_set ON answers(set_id);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    level       TEXT,
    category    TEXT NOT NULL,
    count       INTEGER NOT NULL,
    focus       TEXT,
    origin      TEXT NOT NULL,      -- auto | request | mock | cram
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed | cancelled
    made        INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    finished_at TEXT
);

-- Mock exams. plan = JSON list of slots in exam order:
-- [{category, subtype, count, items, set_ids: [...]}]. Sets taken by an active
-- mock have status 'mock'; they go back to 'ready' when it ends.
CREATE TABLE IF NOT EXISTS mocks (
    id          INTEGER PRIMARY KEY,
    level       TEXT,
    size        TEXT NOT NULL,          -- full | half
    paper       INTEGER NOT NULL DEFAULT 0,       -- 1 = printed paper mock (answers typed in afterwards)
    status      TEXT NOT NULL DEFAULT 'active',   -- active | done | abandoned
    plan        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    finished_at TEXT
);

-- Cram sessions: many questions on one topic (e.g. 敬語), with answers shown right away.
-- The worker plans them (status planning -> active: which question types fit the topic,
-- saved in plan as [{category, subtype, sets, items, angle}]) and writes their sets
-- (sets.cram_id, status 'cram'). Answers carry answers.cram_id.
CREATE TABLE IF NOT EXISTS crams (
    id          INTEGER PRIMARY KEY,
    level       TEXT NOT NULL,
    topic       TEXT NOT NULL,          -- as typed by the student
    title       TEXT,                   -- short name from the planner
    size        INTEGER NOT NULL,       -- questions asked for
    status      TEXT NOT NULL DEFAULT 'planning',  -- planning | active | done | failed
    plan        TEXT,
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- "Ask Claude" after answering: the web app queues the question, the worker answers it.
CREATE TABLE IF NOT EXISTS asks (
    id          INTEGER PRIMARY KEY,
    set_id      INTEGER NOT NULL REFERENCES sets(id),
    item        INTEGER NOT NULL DEFAULT 0,
    chosen      INTEGER,            -- the option the student picked (index in the stored order)
    question    TEXT NOT NULL,
    answer      TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | running | done | failed
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    answered_at TEXT
);
CREATE INDEX IF NOT EXISTS asks_set ON asks(set_id, item);

-- Grammar encyclopedia: one explanation page per grammar point, written by the worker the first
-- time someone opens the point (status pending -> running -> done | failed), then kept. "Rewrite" moves
-- the text to previous, with the student's note, and queues it again.
CREATE TABLE IF NOT EXISTS grammar_pages (
    point_id    TEXT PRIMARY KEY,   -- id in app/grammar/points.json
    status      TEXT NOT NULL DEFAULT 'pending',
    content     TEXT,               -- plain text with [漢字|かんじ] furigana, like "Ask Claude" answers
    error       TEXT,
    note        TEXT,               -- rewrite: the student's comment on what was wrong (may be empty)
    previous    TEXT,               -- rewrite: the text being replaced (shown to Claude with the note)
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    written_at  TEXT
);

-- Grammar practice recorded through the API by other study tools (POST /api/grammar/practice): a point
-- used correctly or wrongly outside JStudy's questions (e.g. while speaking or writing). Counted together
-- with quiz answers in store.grammar_stats, so it shapes which points get practised.
CREATE TABLE IF NOT EXISTS grammar_practice (
    id          INTEGER PRIMARY KEY,
    point_id    TEXT NOT NULL,      -- id in app/grammar/points.json
    correct     INTEGER NOT NULL,
    said        TEXT,               -- what the student produced (optional)
    better      TEXT,               -- the correction, if wrong (optional)
    source      TEXT,               -- free label from the client (optional)
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS grammar_practice_point ON grammar_practice(point_id);
