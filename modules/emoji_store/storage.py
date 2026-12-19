"""表情包库存储层：按人格隔离的 SQLite 元数据 + sqlite-vec 语义索引。"""

from __future__ import annotations

import json
import re
import sqlite3
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

import sqlite_vec

EMBEDDING_DIMENSION = 1024
PERSONA_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS emojis (
    emoji_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    handle TEXT NOT NULL,
    description TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_emojis_persona_ts ON emojis(persona_id, ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_emojis_persona_handle ON emojis(persona_id, handle);
CREATE VIRTUAL TABLE IF NOT EXISTS vec_emojis USING vec0(
    emoji_id TEXT PRIMARY KEY,
    persona_id TEXT PARTITION KEY,
    embedding float[1024]
);
"""


class EmojiStoreError(ValueError):
    """表情包库入参或状态错误。"""


def pack_vector(vector: Iterable[float]) -> bytes:
    values = [float(value) for value in vector]
    if len(values) != EMBEDDING_DIMENSION:
        raise EmojiStoreError(f"向量维度必须是 {EMBEDDING_DIMENSION}")
    return struct.pack(f"{EMBEDDING_DIMENSION}f", *values)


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


class EmojiStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    @staticmethod
    def _validate_persona(persona_id: str) -> str:
        if not isinstance(persona_id, str) or not PERSONA_PATTERN.match(persona_id):
            raise EmojiStoreError(f"persona_id 非法: {persona_id!r}")
        return persona_id

    def get_existing(self, persona_id: str, handle: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT emoji_id, description FROM emojis WHERE persona_id = ? AND handle = ?",
                (persona_id, handle),
            ).fetchone()
        if row is None:
            return None
        return {"emoji_id": row["emoji_id"], "description": row["description"]}

    def add(
        self,
        persona_id: str,
        handle: str,
        description: str,
        tags: list[str],
        vector: list[float],
    ) -> dict[str, Any]:
        self._validate_persona(persona_id)
        if not isinstance(handle, str) or not handle.startswith("sha256:"):
            raise EmojiStoreError(f"handle 必须是文件模块句柄: {handle!r}")
        if not isinstance(description, str) or description.strip() == "":
            raise EmojiStoreError("description 不能为空")
        existing = self.get_existing(persona_id, handle)
        if existing is not None:
            return {**existing, "created": False}
        emoji_id = uuid.uuid4().hex
        ts = time.time()
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO emojis(emoji_id, persona_id, handle, description, tags_json, ts) VALUES (?,?,?,?,?,?)",
                (emoji_id, persona_id, handle, description, json.dumps(tags, ensure_ascii=False), ts),
            )
            connection.execute(
                "INSERT INTO vec_emojis(emoji_id, persona_id, embedding) VALUES (?,?,?)",
                (emoji_id, persona_id, pack_vector(vector)),
            )
            connection.commit()
        return {"emoji_id": emoji_id, "description": description, "created": True}

    def list(self, persona_id: str, page: int, page_size: int, tag: str | None) -> dict[str, Any]:
        self._validate_persona(persona_id)
        if page < 1:
            raise EmojiStoreError("page 必须 >= 1")
        if page_size < 1 or page_size > 100:
            raise EmojiStoreError("page_size 必须在 1~100 之间")
        offset = (page - 1) * page_size
        where = "WHERE persona_id = ?"
        params: list[Any] = [persona_id]
        if tag is not None:
            if not isinstance(tag, str) or tag == "":
                raise EmojiStoreError("tag 必须是非空字符串")
            where += " AND EXISTS (SELECT 1 FROM json_each(emojis.tags_json) WHERE json_each.value = ?)"
            params.append(tag)
        with self._lock, self._connect() as connection:
            total = int(connection.execute(f"SELECT COUNT(*) FROM emojis {where}", params).fetchone()[0])
            rows = connection.execute(
                f"SELECT emoji_id, handle, description, tags_json, ts FROM emojis {where} "
                "ORDER BY ts DESC LIMIT ? OFFSET ?",
                [*params, page_size, offset],
            ).fetchall()
        items = [
            {
                "emoji_id": row["emoji_id"],
                "handle": row["handle"],
                "description": row["description"],
                "tags": json.loads(row["tags_json"]),
                "ts": row["ts"],
            }
            for row in rows
        ]
        return {
            "items": items,
            "total": total,
            "has_more": offset + len(items) < total,
        }

    def search(self, persona_id: str, vector: list[float], limit: int) -> dict[str, Any]:
        self._validate_persona(persona_id)
        if limit < 1 or limit > 100:
            raise EmojiStoreError("limit 必须在 1~100 之间")
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT e.emoji_id, e.handle, e.description, e.tags_json, v.distance "
                "FROM vec_emojis v JOIN emojis e ON e.emoji_id = v.emoji_id "
                "WHERE v.persona_id = ? AND v.embedding MATCH ? AND k = ? ORDER BY v.distance",
                (persona_id, pack_vector(vector), limit),
            ).fetchall()
        return {
            "items": [
                {
                    "emoji_id": row["emoji_id"],
                    "handle": row["handle"],
                    "description": row["description"],
                    "tags": json.loads(row["tags_json"]),
                    "distance": row["distance"],
                }
                for row in rows
            ]
        }

    def get(self, persona_id: str, emoji_id: str) -> dict[str, Any]:
        self._validate_persona(persona_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT emoji_id, handle, description, tags_json, ts FROM emojis WHERE persona_id = ? AND emoji_id = ?",
                (persona_id, emoji_id),
            ).fetchone()
        if row is None:
            raise EmojiStoreError(f"表情包不存在或不属于该人格: {emoji_id}")
        return {
            "emoji_id": row["emoji_id"],
            "handle": row["handle"],
            "description": row["description"],
            "tags": json.loads(row["tags_json"]),
            "ts": row["ts"],
        }

    def delete(self, persona_id: str, emoji_id: str) -> dict[str, Any]:
        item = self.get(persona_id, emoji_id)
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM vec_emojis WHERE emoji_id = ?", (emoji_id,))
            connection.execute("DELETE FROM emojis WHERE emoji_id = ? AND persona_id = ?", (emoji_id, persona_id))
            connection.commit()
        return {"status": "ok", "handle": item["handle"]}


__all__ = ["EMBEDDING_DIMENSION", "EmojiStore", "EmojiStoreError", "open_database"]
