"""记忆私有库建表与幂等增量迁移。

按人格隔离的 facts / vec_facts / fts_facts / fact_edges / relations / attitudes /
user_profiles。旧库打开时自动补齐 U2 增量列（facts.event_time、
relations.from_role/to_role/roles_json）并迁移旧 roles_json 中的双端角色，
不删除任何已有记忆数据。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import sqlite_vec

PERSONA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS facts (
    fact_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    subject_json TEXT NOT NULL,
    topic TEXT,
    content TEXT NOT NULL,
    source TEXT NOT NULL,
    S REAL NOT NULL DEFAULT 3.0,
    last_reinforce REAL NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    timestamp REAL NOT NULL,
    event_time TEXT DEFAULT NULL,
    emb_version TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS vec_facts USING vec0(
    fact_id TEXT PRIMARY KEY,
    embedding float[1024]
);

CREATE VIRTUAL TABLE IF NOT EXISTS fts_facts USING fts5(
    fact_id UNINDEXED,
    tokenized_text
);

CREATE TABLE IF NOT EXISTS fact_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    from_fact TEXT NOT NULL REFERENCES facts(fact_id),
    to_fact TEXT NOT NULL REFERENCES facts(fact_id),
    relation TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS relations (
    relation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    from_subject TEXT NOT NULL,
    to_subject TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_role TEXT NOT NULL DEFAULT '',
    to_role TEXT NOT NULL DEFAULT '',
    roles_json TEXT NOT NULL DEFAULT '{}',
    event_time TEXT DEFAULT NULL,
    weight REAL NOT NULL,
    source TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS attitudes (
    attitude_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    attitude TEXT NOT NULL,
    weight REAL NOT NULL,
    source TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profiles (
    persona_id TEXT NOT NULL,
    group_key TEXT NOT NULL,
    content TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (persona_id, group_key)
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_facts_source_ts ON facts(source, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_facts_event_time ON facts(persona_id, event_time ASC);
CREATE INDEX IF NOT EXISTS idx_edges_from ON fact_edges(from_fact);
CREATE INDEX IF NOT EXISTS idx_edges_to ON fact_edges(to_fact);
CREATE INDEX IF NOT EXISTS idx_relations_pair ON relations(from_subject, to_subject, kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_relations_to ON relations(to_subject, from_subject, kind, ts DESC);
CREATE INDEX IF NOT EXISTS idx_attitudes_subj ON attitudes(subject, attitude, ts DESC);
"""


def validate_persona_id(persona_id: str) -> str:
    if not isinstance(persona_id, str) or not PERSONA_ID_PATTERN.match(persona_id):
        raise ValueError(f"persona_id 非法: {persona_id!r}")
    return persona_id


def persona_dir(root: Path, persona_id: str) -> Path:
    validate_persona_id(persona_id)
    return Path(root) / persona_id


def memory_db_path(root: Path, persona_id: str) -> Path:
    return persona_dir(root, persona_id) / "memory.db"


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _decode_roles(raw: object) -> dict[str, str]:
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
    else:
        return {}
    return {
        str(key): str(value).strip()
        for key, value in data.items()
        if value is not None and str(value).strip()
    }


def migrate(connection: sqlite3.Connection) -> None:
    """对已有 memory.db 执行幂等增量迁移（只加列/回填，不删数据）。"""

    tables = _table_names(connection)
    version = int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)
    changed = False

    if "facts" in tables:
        fact_columns = _table_columns(connection, "facts")
        if "event_time" not in fact_columns:
            connection.execute("ALTER TABLE facts ADD COLUMN event_time TEXT DEFAULT NULL")
            changed = True

    if "relations" in tables:
        relation_columns = _table_columns(connection, "relations")
        for column, ddl in (
            ("roles_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("from_role", "TEXT NOT NULL DEFAULT ''"),
            ("to_role", "TEXT NOT NULL DEFAULT ''"),
            ("event_time", "TEXT DEFAULT NULL"),
        ):
            if column not in relation_columns:
                connection.execute(f"ALTER TABLE relations ADD COLUMN {column} {ddl}")
                changed = True

        if changed or version < SCHEMA_VERSION:
            rows = connection.execute(
                "SELECT relation_id, from_subject, to_subject, kind, roles_json, from_role, to_role "
                "FROM relations"
            ).fetchall()
            for row in rows:
                relation_id, from_subject, to_subject, kind, raw_roles, from_role, to_role = row
                roles = _decode_roles(raw_roles)
                current_from = "" if from_role is None else str(from_role)
                current_to = "" if to_role is None else str(to_role)
                resolved_from = current_from.strip()
                resolved_to = current_to.strip()
                if not resolved_from:
                    resolved_from = roles.get(str(from_subject), "")
                if not resolved_to:
                    resolved_to = roles.get(str(to_subject), "")
                if not resolved_from:
                    resolved_from = str(kind or "")
                if not resolved_to:
                    resolved_to = str(kind or "")
                if resolved_from != current_from or resolved_to != current_to:
                    connection.execute(
                        "UPDATE relations SET from_role = ?, to_role = ? WHERE relation_id = ?",
                        (resolved_from, resolved_to, relation_id),
                    )

    tables = _table_names(connection)
    if {"facts", "fact_edges", "relations", "attitudes"} <= tables:
        index_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_facts_event_time'"
        ).fetchone()
        if index_row is not None and index_row[0]:
            index_sql = str(index_row[0]).lower()
            if "persona_id" not in index_sql or "desc" in index_sql:
                connection.execute("DROP INDEX idx_facts_event_time")
        connection.executescript(INDEX_SQL)

    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    connection.commit()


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
    migrate(connection)
    return connection


def init_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA_SQL)
    migrate(connection)


def initialize(root: Path, persona_id: str) -> Path:
    db_path = memory_db_path(root, persona_id)
    with open_database(db_path) as connection:
        init_schema(connection)
    return db_path


__all__ = [
    "INDEX_SQL",
    "SCHEMA_SQL",
    "SCHEMA_VERSION",
    "initialize",
    "init_schema",
    "memory_db_path",
    "migrate",
    "open_database",
    "persona_dir",
    "validate_persona_id",
]
