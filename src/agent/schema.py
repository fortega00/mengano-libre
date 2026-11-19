SCHEMA = """
CREATE TABLE IF NOT EXISTS trackings (
    sale_id TEXT PRIMARY KEY, product TEXT NOT NULL, status TEXT NOT NULL,
    location TEXT NOT NULL, delivered_at TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY, sale_id TEXT NOT NULL REFERENCES trackings,
    created_at REAL NOT NULL, summary TEXT, summary_through TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, idempotency_key TEXT UNIQUE NOT NULL,
    chat_id TEXT NOT NULL REFERENCES chats, sale_id TEXT NOT NULL REFERENCES trackings,
    kind TEXT NOT NULL, text TEXT NOT NULL, has_image INTEGER NOT NULL DEFAULT 0,
    action TEXT, proposal_id TEXT, review_id TEXT, verdict TEXT,
    received_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
    attempt INTEGER NOT NULL DEFAULT 0, first_failed_at REAL, next_retry_at REAL NOT NULL,
    lease_until REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS jobs_schedule ON jobs(status, next_retry_at);
CREATE INDEX IF NOT EXISTS jobs_chat ON jobs(chat_id, id);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, job_id INTEGER NOT NULL REFERENCES jobs,
    chat_id TEXT NOT NULL REFERENCES chats, role TEXT NOT NULL,
    text TEXT NOT NULL, created_at TEXT NOT NULL, has_image INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, id)
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat_id, seq);
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats,
    kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN', job_id INTEGER UNIQUE NOT NULL REFERENCES jobs
);
CREATE UNIQUE INDEX IF NOT EXISTS open_proposal ON proposals(chat_id) WHERE status = 'OPEN';
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats,
    sale_id TEXT NOT NULL REFERENCES trackings, job_id INTEGER UNIQUE NOT NULL REFERENCES jobs,
    sent INTEGER NOT NULL DEFAULT 0, verdict TEXT, processed_verdict TEXT
);
CREATE TABLE IF NOT EXISTS coupons (
    code TEXT PRIMARY KEY, job_id INTEGER UNIQUE NOT NULL REFERENCES jobs,
    chat_id TEXT NOT NULL REFERENCES chats, sale_id TEXT UNIQUE NOT NULL REFERENCES trackings,
    amount REAL NOT NULL CHECK(amount = 5.0)
);
CREATE TABLE IF NOT EXISTS returns (
    sale_id TEXT PRIMARY KEY REFERENCES trackings, job_id INTEGER UNIQUE NOT NULL REFERENCES jobs,
    chat_id TEXT NOT NULL REFERENCES chats, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    number TEXT PRIMARY KEY, job_id INTEGER UNIQUE NOT NULL REFERENCES jobs,
    chat_id TEXT UNIQUE NOT NULL REFERENCES chats, sale_id TEXT NOT NULL REFERENCES trackings,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING', attempt INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL, lease_until REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS outbox_schedule ON outbox(status, next_retry_at);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs, prompt_version TEXT NOT NULL,
    model_name TEXT NOT NULL, skills_version TEXT NOT NULL, seed INTEGER NOT NULL, input TEXT NOT NULL,
    output TEXT, error TEXT, started_at TEXT NOT NULL, finished_at TEXT,
    attempt INTEGER, context TEXT
);
CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id);
CREATE TABLE IF NOT EXISTS traces (
    run_id TEXT NOT NULL REFERENCES runs, step_number INTEGER NOT NULL, kind TEXT NOT NULL,
    latency_ms REAL, prompt_tokens INTEGER, completion_tokens INTEGER, cached_tokens INTEGER,
    cost_usd REAL, tool TEXT, args TEXT, result TEXT, error TEXT, status_code INTEGER,
    created_at TEXT, metadata TEXT,
    PRIMARY KEY(run_id, step_number)
);
CREATE TABLE IF NOT EXISTS eval_results (
    case_id TEXT PRIMARY KEY, trajectory_passed INTEGER NOT NULL, policy_score REAL NOT NULL,
    clarity_score REAL NOT NULL, tone_score REAL NOT NULL, passed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_suites (
    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, model TEXT NOT NULL,
    judge_model TEXT NOT NULL, prompt_version TEXT NOT NULL, dataset_version TEXT NOT NULL,
    expected_cases INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_attempts (
    suite_id TEXT NOT NULL REFERENCES eval_suites, case_id TEXT NOT NULL, status TEXT NOT NULL,
    report TEXT NOT NULL,
    PRIMARY KEY(suite_id, case_id)
);
CREATE TABLE IF NOT EXISTS worker_status (
    id INTEGER PRIMARY KEY CHECK(id = 1), heartbeat_at REAL NOT NULL
);
"""
