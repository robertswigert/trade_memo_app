-- GMI Trade Memo database schema

CREATE TABLE IF NOT EXISTS teams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    section     TEXT NOT NULL,          -- e.g. 'B8213'
    team        TEXT NOT NULL,          -- e.g. 'MBA Juliett'
    access_code TEXT NOT NULL,          -- shared secret for the team's designated submitter
    UNIQUE(section, team)
);

CREATE TABLE IF NOT EXISTS trades (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    section                 TEXT NOT NULL,
    team                    TEXT NOT NULL,
    trade_no                INTEGER NOT NULL,           -- 1, 2, or 3 for the semester
    status                  TEXT NOT NULL DEFAULT 'draft',  -- 'draft' | 'submitted'

    submitter_last_name     TEXT,
    submitter_first_name    TEXT,
    submitter_email         TEXT,
    submitter_uni           TEXT,

    trade_title             TEXT,
    total_legs               INTEGER,             -- 1 or 2

    leg1_ticker             TEXT,
    leg1_direction          TEXT,                 -- 'Long' | 'Short'
    leg1_exposure_pct       REAL,

    leg2_ticker             TEXT,
    leg2_direction          TEXT,

    priced_assessment       TEXT,                 -- "Assess what is priced"
    thesis                  TEXT,                 -- "State your thesis"
    implementation          TEXT,                 -- "Explain trade implementation"
    objectives_scenarios    TEXT,                 -- "Set objectives, assess scenarios, set limits"

    single_leg_gain         REAL,
    single_leg_loss         REAL,

    joint_limit_flag        TEXT,                 -- 'Yes' | 'No'
    joint_gain              REAL,
    joint_loss              REAL,

    leg1_gain               REAL,
    leg1_loss                REAL,
    leg2_gain               REAL,
    leg2_loss                REAL,

    start_date               TEXT,                -- set automatically at final submission
    end_date                 TEXT,                -- only field editable after submission

    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL,
    submitted_at              TEXT,

    UNIQUE(section, team, trade_no)
);

-- Audit log for instructor-made corrections to an already-submitted trade.
-- Submitted trades are otherwise locked (only end_date is editable via the
-- normal student-facing flow); any other post-submission change to a
-- trade's fields must go through db.correct_trade(), which writes one row
-- here per correction, alongside the field-level diff and the stated
-- reason. This is intentionally instructor-only and never exposed to
-- students as a self-service edit.
CREATE TABLE IF NOT EXISTS trade_corrections (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id     INTEGER NOT NULL,
    corrected_at TEXT NOT NULL,
    reason       TEXT NOT NULL,
    changes      TEXT NOT NULL   -- JSON: {"field": {"old": ..., "new": ...}, ...}
);

-- ---------------------------------------------------------------------
-- P&L tracking (written weekly by update_pnl.py from the Bloomberg laptop;
-- read-only for the Streamlit app). The whole snapshot is replaced on every
-- update, inside one transaction, so students never see a half-written run.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pnl_daily (
    trade_id   INTEGER NOT NULL,
    pnl_date   TEXT    NOT NULL,       -- YYYY-MM-DD
    trade_ret  REAL    NOT NULL,       -- cumulative trade return since inception (decimal: 0.05 = +5%)
    leg1_ret   REAL,                   -- cumulative leg returns, direction-adjusted
    leg2_ret   REAL,
    PRIMARY KEY (trade_id, pnl_date)
);

CREATE TABLE IF NOT EXISTS pnl_trade_status (
    trade_id    INTEGER PRIMARY KEY,
    state       TEXT NOT NULL,         -- 'ok' | 'pending' | 'no_data'
    base_date   TEXT,                  -- entry-price date
    last_date   TEXT,                  -- last date with a P&L row (exit date if closed)
    exit_reason TEXT,                  -- 'open' | 'end_date' | 'take_profit' | 'stop_loss' | 'leg_limits'
    note        TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pnl_benchmark (
    bench_date TEXT PRIMARY KEY,
    gmp_ret    REAL NOT NULL           -- Global Market Portfolio daily return (decimal)
);

CREATE TABLE IF NOT EXISTS pnl_runs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at     TEXT NOT NULL,
    asof_date  TEXT,
    n_trades   INTEGER,
    n_priced   INTEGER,
    n_missing  INTEGER,
    note       TEXT
);

CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
