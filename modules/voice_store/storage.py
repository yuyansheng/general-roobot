"""语音声学模块私有缓存表：只存确定性缓存键与文件句柄，不存音频正文。"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS voice_cache (
    cache_key TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    file_handle TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_voice_cache_persona_mode ON voice_cache(persona_id, mode, ts DESC);
"""


class VoiceStoreError(ValueError):
    """语音声学模块私有存储错误。"""


class VoiceStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            self._connection.executescript(SCHEMA_SQL)
            self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def get(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT cache_key, persona_id, mode, file_handle, duration_ms, ts "
                "FROM voice_cache WHERE cache_key = ?",
                (str(cache_key),),
            ).fetchone()
        return dict(row) if row is not None else None

    def put(
        self,
        cache_key: str,
        persona_id: str,
        mode: str,
        file_handle: str,
        duration_ms: int,
    ) -> None:
        if not cache_key or not persona_id or not mode or not file_handle:
            raise VoiceStoreError("缓存写入参数不能为空")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
            raise VoiceStoreError("duration_ms 必须是非负整数")
        with self._lock:
            self._connection.execute(
                "INSERT INTO voice_cache(cache_key, persona_id, mode, file_handle, duration_ms, ts) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET "
                "persona_id=excluded.persona_id, mode=excluded.mode, "
                "file_handle=excluded.file_handle, duration_ms=excluded.duration_ms, ts=excluded.ts",
                (cache_key, persona_id, mode, file_handle, duration_ms, time.time()),
            )
            self._connection.commit()

    def delete(self, cache_key: str) -> None:
        with self._lock:
            self._connection.execute("DELETE FROM voice_cache WHERE cache_key = ?", (str(cache_key),))
            self._connection.commit()

    def list(self, persona_id: str | None = None, mode: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if persona_id is not None:
            clauses.append("persona_id = ?")
            values.append(persona_id)
        if mode is not None:
            clauses.append("mode = ?")
            values.append(mode)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._connection.execute(
                f"SELECT cache_key, persona_id, mode, file_handle, duration_ms, ts "
                f"FROM voice_cache {where} ORDER BY ts DESC LIMIT ?",
                [*values, max(1, min(int(limit), 1000))],
            ).fetchall()
        return [dict(row) for row in rows]


__all__ = ["SCHEMA_SQL", "VoiceStore", "VoiceStoreError"]
