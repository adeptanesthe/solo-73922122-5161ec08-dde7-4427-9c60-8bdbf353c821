"""SQLite 连接与账本结构。"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS scenarios (
    code              TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    subtitle          TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    default_k         INTEGER NOT NULL,
    default_n         INTEGER NOT NULL,
    default_tip_label TEXT NOT NULL,
    sort_order        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS miners (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL REFERENCES scenarios(code) ON DELETE CASCADE,
    miner_no      INTEGER NOT NULL,
    name          TEXT NOT NULL,
    UNIQUE(scenario_code, miner_no)
);

CREATE TABLE IF NOT EXISTS shares (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    miner_id      INTEGER NOT NULL REFERENCES miners(id),
    UNIQUE(scenario_code, seq)
);
CREATE INDEX IF NOT EXISTS idx_shares_miner ON shares(miner_id);

CREATE TABLE IF NOT EXISTS blocks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    label         TEXT NOT NULL,
    parent_id     INTEGER REFERENCES blocks(id),
    height        INTEGER NOT NULL,
    reward_sats   INTEGER NOT NULL DEFAULT 0 CHECK (reward_sats >= 0),
    cutoff        INTEGER,
    note          TEXT NOT NULL DEFAULT '',
    UNIQUE(scenario_code, label)
);
CREATE INDEX IF NOT EXISTS idx_blocks_scenario ON blocks(scenario_code);

CREATE TABLE IF NOT EXISTS state (
    scenario_code TEXT PRIMARY KEY REFERENCES scenarios(code) ON DELETE CASCADE,
    tip_block_id INTEGER REFERENCES blocks(id),
    conf_k        INTEGER NOT NULL,
    window_n      INTEGER NOT NULL,
    round_no      INTEGER NOT NULL DEFAULT 1,   -- 演练轮次：每次重置 +1，挖矿任务按轮次绑定
    updated_at    TEXT NOT NULL
);

-- 所有写操作的全局先后顺序（自增 id 即串行次序）。
CREATE TABLE IF NOT EXISTS ops (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    kind          TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'applied',  -- applied / rejected
    message       TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_scenario ON ops(scenario_code, id);

-- 会计流水：amount 带符号。reward 为正，clawback / payment 为负。
CREATE TABLE IF NOT EXISTS journal (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    op_id         INTEGER REFERENCES ops(id),
    miner_id      INTEGER NOT NULL REFERENCES miners(id),
    kind          TEXT NOT NULL CHECK (kind IN ('reward', 'clawback', 'payment')),
    sats          INTEGER NOT NULL,
    block_id      INTEGER REFERENCES blocks(id),
    detail        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_scenario ON journal(scenario_code, id);
CREATE INDEX IF NOT EXISTS idx_journal_miner ON journal(scenario_code, miner_id);

-- 每个 (奖励块, 矿工) 的规范分成及其生命周期，保证重复切链不重复入账。
CREATE TABLE IF NOT EXISTS block_settlements (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code      TEXT NOT NULL,
    block_id           INTEGER NOT NULL REFERENCES blocks(id),
    miner_id           INTEGER NOT NULL REFERENCES miners(id),
    amount_sats        INTEGER NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('active', 'reversed')),
    credit_journal_id  INTEGER,
    reverse_journal_id INTEGER,
    updated_op_id      INTEGER,
    UNIQUE(scenario_code, block_id, miner_id)
);
CREATE INDEX IF NOT EXISTS idx_settlements_lookup
    ON block_settlements(scenario_code, status);

-- 付款流水：成功付款与被拒绝的付款尝试都记录，status 区分。
CREATE TABLE IF NOT EXISTS payments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code    TEXT NOT NULL,
    op_id            INTEGER REFERENCES ops(id),
    miner_id         INTEGER NOT NULL REFERENCES miners(id),
    requested_sats   INTEGER NOT NULL,
    paid_sats        INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('paid', 'rejected')),
    reason           TEXT NOT NULL DEFAULT '',
    balance_before   INTEGER NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_scenario ON payments(scenario_code, id);

-- 挖矿任务单：领单时绑定演练轮次 / 链尖父块 / 最新份额截止号；
-- 搜索进度与已找到的解都落库，服务重启后续算、可取回。
CREATE TABLE IF NOT EXISTS mining_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code   TEXT NOT NULL,
    task_no         INTEGER NOT NULL,            -- 场景内递增任务号
    round_no        INTEGER NOT NULL,            -- 领单时的演练轮次
    reward_sats     INTEGER NOT NULL CHECK (reward_sats > 0),
    parent_block_id INTEGER NOT NULL REFERENCES blocks(id),
    parent_label    TEXT NOT NULL,               -- 领单时父块标签（参与摘要，快照保存）
    parent_height   INTEGER NOT NULL,
    cutoff          INTEGER NOT NULL,            -- 领单时最新份额序号
    status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'solved')),
    progress_nonce  INTEGER NOT NULL DEFAULT 0,  -- 已保存的搜索进度（已检到该 nonce）
    best_nonce      INTEGER,                     -- 已找到的解
    best_digest     TEXT,
    block_id        INTEGER REFERENCES blocks(id), -- 解登记出的奖励块（每任务至多一个）
    created_at      TEXT NOT NULL,
    solved_at       TEXT,
    updated_at      TEXT NOT NULL,
    UNIQUE(scenario_code, task_no)
);
CREATE INDEX IF NOT EXISTS idx_mining_tasks_scenario
    ON mining_tasks(scenario_code, task_no);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    # WAL 让读写不互相阻塞；写事务仍由 BEGIN IMMEDIATE 串行化。
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        pass
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # 兼容旧库：state 表可能还没有 round_no 列。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(state)")}
    if "round_no" not in cols:
        conn.execute("ALTER TABLE state ADD COLUMN round_no INTEGER NOT NULL DEFAULT 1")
