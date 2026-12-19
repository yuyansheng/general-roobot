"""数据存储模块 SQLite + sqlite-vec 建表语句与初始化。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlite_vec

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    ptype TEXT NOT NULL,
    from_module TEXT NOT NULL,
    to_module TEXT,
    packet_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_ts ON records(timestamp);
CREATE INDEX IF NOT EXISTS idx_records_type ON records(ptype, timestamp);
CREATE INDEX IF NOT EXISTS idx_records_modules ON records(from_module, to_module, timestamp);

CREATE TABLE IF NOT EXISTS messages (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id),
    timestamp REAL NOT NULL,
    platform TEXT NOT NULL,
    session TEXT NOT NULL,
    sender_platform TEXT NOT NULL,
    sender_ref TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    sender_kind TEXT NOT NULL,
    receiver_platform TEXT NOT NULL,
    receiver_ref TEXT NOT NULL,
    receiver_name TEXT NOT NULL,
    receiver_kind TEXT NOT NULL,
    plain_text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(platform, session, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_platform, sender_ref, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_receiver ON messages(receiver_platform, receiver_ref, timestamp);

CREATE VIRTUAL TABLE IF NOT EXISTS vec_messages USING vec0(
    record_id TEXT PRIMARY KEY,
    embedding float[1024]
);

CREATE TABLE IF NOT EXISTS actions (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id),
    timestamp REAL NOT NULL,
    action_name TEXT NOT NULL,
    call_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    caller TEXT NOT NULL,
    callee TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_call_id ON actions(call_id);
CREATE INDEX IF NOT EXISTS idx_actions_name_ts ON actions(action_name, timestamp);
CREATE INDEX IF NOT EXISTS idx_actions_caller_callee ON actions(caller, callee, timestamp);

CREATE TABLE IF NOT EXISTS users (
    platform TEXT NOT NULL,
    ref TEXT NOT NULL,
    name TEXT NOT NULL,
    is_persona INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL DEFAULT '{}',
    first_seen_ts REAL NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (platform, ref)
);

CREATE TABLE IF NOT EXISTS groups (
    platform TEXT NOT NULL,
    ref TEXT NOT NULL,
    name TEXT NOT NULL,
    is_group INTEGER NOT NULL DEFAULT 1,
    raw_json TEXT NOT NULL DEFAULT '{}',
    ts REAL NOT NULL,
    PRIMARY KEY (platform, ref)
);

CREATE TABLE IF NOT EXISTS memberships (
    platform TEXT NOT NULL,
    group_ref TEXT NOT NULL,
    user_ref TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    card TEXT NOT NULL DEFAULT '',
    joined_at REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    ts REAL NOT NULL,
    PRIMARY KEY (platform, group_ref, user_ref)
);

CREATE TABLE IF NOT EXISTS same_person_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_a_platform TEXT NOT NULL,
    account_a_ref TEXT NOT NULL,
    account_b_platform TEXT NOT NULL,
    account_b_ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_same_person_a ON same_person_edges(account_a_platform, account_a_ref, ts);
CREATE INDEX IF NOT EXISTS idx_same_person_b ON same_person_edges(account_b_platform, account_b_ref, ts);

CREATE TABLE IF NOT EXISTS _dataset_schemas (
    dataset TEXT PRIMARY KEY,
    owner_module TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    indexes_json TEXT NOT NULL,
    has_vector INTEGER NOT NULL DEFAULT 0,
    created_ts REAL NOT NULL
);
"""


def open_database(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    connection.enable_load_extension(False)
    return connection


def init_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA_SQL)
    connection.commit()


__all__ = ["SCHEMA_SQL", "init_schema", "open_database"]
