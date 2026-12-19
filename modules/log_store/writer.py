"""日志模块存储层：SQLite 索引 + 按日期与级别滚动落盘。

tag 采用注册制：``tag_key`` 必须先登记（可声明枚举值域），否则写入被拒绝。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("log_store.writer")

LOG_LEVELS = ("debug", "info", "warn", "error")
TAG_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_ROLL_BYTES = 64 * 1024 * 1024

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS registered_tag_keys (
    tag_key TEXT PRIMARY KEY,
    allowed_values_json TEXT,
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS logs (
    log_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_level_ts ON logs(level, ts DESC);
CREATE TABLE IF NOT EXISTS log_tags (
    log_id TEXT NOT NULL REFERENCES logs(log_id) ON DELETE CASCADE,
    tag_key TEXT NOT NULL,
    tag_value TEXT NOT NULL,
    PRIMARY KEY (log_id, tag_key)
);
CREATE INDEX IF NOT EXISTS idx_log_tags_kv ON log_tags(tag_key, tag_value);
"""


class LogStoreError(ValueError):
    """日志写入/查询入参不合法。"""


def open_database(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


class LogStore:
    def __init__(self, db_path: Path, log_dir: Path) -> None:
        self.db_path = Path(db_path)
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    # ------------------------------------------------------------------
    # tag 注册
    # ------------------------------------------------------------------

    def register_tag(self, tag_key: str, allowed_values: list[str] | None = None) -> dict[str, Any]:
        self._check_tag_key(tag_key)
        if allowed_values is not None:
            if not isinstance(allowed_values, list) or not allowed_values:
                raise LogStoreError("allowed_values 必须是非空字符串数组或 None")
            for value in allowed_values:
                if not isinstance(value, str) or value == "":
                    raise LogStoreError(f"allowed_values 含非法值: {value!r}")
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT tag_key, allowed_values_json FROM registered_tag_keys WHERE tag_key = ?", (tag_key,)
            ).fetchone()
            if existing is not None:
                existing_values = json.loads(existing["allowed_values_json"]) if existing["allowed_values_json"] else None
                if existing_values == allowed_values:
                    return {"tag_key": tag_key, "allowed_values": existing_values, "created": False}
                raise LogStoreError(f"tag 键 {tag_key} 已注册且值域不同，拒绝覆盖")
            connection.execute(
                "INSERT INTO registered_tag_keys(tag_key, allowed_values_json, created_ts) VALUES (?,?,?)",
                (tag_key, None if allowed_values is None else json.dumps(allowed_values, ensure_ascii=False), time.time()),
            )
            connection.commit()
        return {"tag_key": tag_key, "allowed_values": allowed_values, "created": True}

    def list_tags(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT tag_key, allowed_values_json, created_ts FROM registered_tag_keys ORDER BY tag_key"
            ).fetchall()
        return [
            {
                "tag_key": row["tag_key"],
                "allowed_values": json.loads(row["allowed_values_json"]) if row["allowed_values_json"] else None,
                "created_ts": row["created_ts"],
            }
            for row in rows
        ]

    @staticmethod
    def _check_tag_key(tag_key: str) -> None:
        if not isinstance(tag_key, str) or not TAG_KEY_PATTERN.match(tag_key):
            raise LogStoreError(f"tag 键必须匹配 {TAG_KEY_PATTERN.pattern}: {tag_key!r}")

    def _validate_tags(self, connection: sqlite3.Connection, tags: dict[str, Any]) -> dict[str, str]:
        if not isinstance(tags, dict):
            raise LogStoreError("tags 必须是键值对象")
        normalized: dict[str, str] = {}
        for key, value in tags.items():
            self._check_tag_key(key)
            row = connection.execute(
                "SELECT allowed_values_json FROM registered_tag_keys WHERE tag_key = ?", (key,)
            ).fetchone()
            if row is None:
                raise LogStoreError(f"tag 键未注册: {key}")
            text = "" if value is None else str(value)
            allowed = json.loads(row["allowed_values_json"]) if row["allowed_values_json"] else None
            if allowed is not None and text not in allowed:
                raise LogStoreError(f"tag {key}={text!r} 不在允许值域 {allowed} 内")
            normalized[key] = text
        return normalized

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def write(self, level: str, tags: dict[str, Any], message: str) -> dict[str, Any]:
        normalized_level = str(level).lower()
        if normalized_level not in LOG_LEVELS:
            raise LogStoreError(f"level 必须是 {LOG_LEVELS} 之一: {level!r}")
        if not isinstance(message, str) or message == "":
            raise LogStoreError("message 不能为空")
        log_id = uuid.uuid4().hex
        ts = time.time()
        with self._lock, self._connect() as connection:
            normalized_tags = self._validate_tags(connection, tags or {})
            connection.execute(
                "INSERT INTO logs(log_id, ts, level, tags_json, message) VALUES (?,?,?,?,?)",
                (log_id, ts, normalized_level, json.dumps(normalized_tags, ensure_ascii=False), message),
            )
            connection.executemany(
                "INSERT INTO log_tags(log_id, tag_key, tag_value) VALUES (?,?,?)",
                [(log_id, key, value) for key, value in normalized_tags.items()],
            )
            connection.commit()
        self._append_file(ts, normalized_level, normalized_tags, message)
        return {"log_id": log_id}

    def add_tag(self, log_id: str, tags: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(log_id, str) or log_id == "":
            raise LogStoreError("log_id 不能为空")
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT tags_json FROM logs WHERE log_id = ?", (log_id,)).fetchone()
            if row is None:
                raise LogStoreError(f"日志不存在: {log_id}")
            normalized = self._validate_tags(connection, tags or {})
            merged = json.loads(row["tags_json"])
            merged.update(normalized)
            connection.execute(
                "UPDATE logs SET tags_json = ? WHERE log_id = ?",
                (json.dumps(merged, ensure_ascii=False), log_id),
            )
            connection.executemany(
                "INSERT INTO log_tags(log_id, tag_key, tag_value) VALUES (?,?,?) "
                "ON CONFLICT(log_id, tag_key) DO UPDATE SET tag_value = excluded.tag_value",
                [(log_id, key, value) for key, value in normalized.items()],
            )
            connection.commit()
        return {"status": "ok", "tags": merged}

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def query(
        self,
        tags: dict[str, Any] | None = None,
        level: str | None = None,
        time_range: dict[str, Any] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        if limit <= 0 or limit > 2000:
            raise LogStoreError("limit 必须在 1~2000 之间")
        clauses: list[str] = []
        params: list[Any] = []
        if level is not None:
            normalized_level = str(level).lower()
            if normalized_level not in LOG_LEVELS:
                raise LogStoreError(f"level 非法: {level!r}")
            clauses.append("l.level = ?")
            params.append(normalized_level)
        if tags:
            if not isinstance(tags, dict):
                raise LogStoreError("tags 必须是键值对象")
            for key, value in tags.items():
                self._check_tag_key(key)
                clauses.append(
                    "EXISTS (SELECT 1 FROM log_tags t WHERE t.log_id = l.log_id AND t.tag_key = ? AND t.tag_value = ?)"
                )
                params.extend([key, "" if value is None else str(value)])
        if time_range is not None:
            if not isinstance(time_range, dict):
                raise LogStoreError("time_range 必须是对象")
            start = time_range.get("start")
            end = time_range.get("end")
            if start is not None:
                clauses.append("l.ts >= ?")
                params.append(float(start))
            if end is not None:
                clauses.append("l.ts <= ?")
                params.append(float(end))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT l.log_id, l.ts, l.level, l.tags_json, l.message FROM logs l {where} "
                "ORDER BY l.ts DESC LIMIT ?",
                params,
            ).fetchall()
        items = [
            {
                "log_id": row["log_id"],
                "ts": row["ts"],
                "level": row["level"],
                "tags": json.loads(row["tags_json"]),
                "message": row["message"],
            }
            for row in rows
        ]
        return {"items": items}

    # ------------------------------------------------------------------
    # 文件落盘（按日期 + 级别，单文件 64MB 滚动）
    # ------------------------------------------------------------------

    def _append_file(self, ts: float, level: str, tags: dict[str, str], message: str) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        directory = self.log_dir / day
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{level}.log"
        line = json.dumps(
            {"ts": ts, "level": level, "tags": tags, "message": message},
            ensure_ascii=False,
        )
        try:
            if target.exists() and target.stat().st_size >= MAX_ROLL_BYTES:
                rotated = target.with_suffix(".log.1")
                if rotated.exists():
                    rotated.unlink()
                target.rename(rotated)
            with open(target, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            # 文件落盘失败不影响 SQLite 索引查询，但必须留下明确错误。
            LOGGER.error("日志文件写入失败: %s", exc)


__all__ = ["LOG_LEVELS", "LogStore", "LogStoreError", "open_database"]
