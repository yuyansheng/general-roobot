"""Token 费用计算与私有记账：按单价表计算、持久化与统计查询。"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCENES = {
    "external_message",
    "reflection",
    "spontaneous_thought",
    "profile_merge_split",
    "memory_extract",
    "session_compress",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cost_entries (
    cost_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL,
    scene TEXT NOT NULL,
    ref TEXT
);
CREATE INDEX IF NOT EXISTS idx_costs_ts_scene ON cost_entries(ts DESC, scene, model);
"""


class CostError(ValueError):
    """费用记录入参错误。"""


def open_database(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


class CostTracker:
    """单价表单位为“每 1000 token 的价格”，避免浮点单 token 价格失真。"""

    def __init__(self, db_path: Path, prices: dict[str, dict[str, float]]) -> None:
        if not isinstance(prices, dict):
            raise CostError("prices 必须是模型单价表")
        self.db_path = Path(db_path)
        self.prices = prices
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(cost_entries)")}
            for column in ("cache_hit_tokens", "cache_miss_tokens"):
                if column not in columns:
                    connection.execute(f"ALTER TABLE cost_entries ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    @staticmethod
    def _tokens(value: Any, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise CostError(f"{label} 必须是非负整数")
        return value

    def price_of(self, model: str) -> dict[str, float]:
        if not isinstance(model, str) or model == "":
            raise CostError("model 不能为空")
        price = self.prices.get(model)
        if not isinstance(price, dict):
            raise CostError(f"模型 {model!r} 没有配置单价")
        try:
            input_price = float(price["input"])
            output_price = float(price["output"])
        except (KeyError, TypeError, ValueError) as exc:
            raise CostError(f"模型 {model!r} 的单价配置非法") from exc
        if input_price < 0 or output_price < 0:
            raise CostError("单价不能为负数")
        return {
            "input": input_price,
            "output": output_price,
            "cache_hit_input": float(price.get("cache_hit_input", input_price)),
            "cache_miss_input": float(price.get("cache_miss_input", input_price)),
        }

    def compute(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int | None = None,
    ) -> float:
        price = self.price_of(model)
        hit = self._tokens(cache_hit_tokens, "cache_hit_tokens")
        miss = input_tokens - hit if cache_miss_tokens is None else self._tokens(cache_miss_tokens, "cache_miss_tokens")
        if hit > input_tokens:
            hit = input_tokens
        if miss < 0:
            miss = 0
        return (
            (hit / 1000.0) * price["cache_hit_input"]
            + (miss / 1000.0) * price["cache_miss_input"]
            + (output_tokens / 1000.0) * price["output"]
        )

    def record(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        scene: str,
        ref: str | None = None,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int | None = None,
    ) -> dict[str, Any]:
        input_count = self._tokens(input_tokens, "input_tokens")
        output_count = self._tokens(output_tokens, "output_tokens")
        hit_count = self._tokens(cache_hit_tokens, "cache_hit_tokens")
        if cache_miss_tokens is None:
            miss_count = max(0, input_count - hit_count)
        else:
            miss_count = self._tokens(cache_miss_tokens, "cache_miss_tokens")
        if scene not in SCENES:
            raise CostError(f"scene 必须是 {sorted(SCENES)} 之一: {scene!r}")
        if ref is not None and not isinstance(ref, str):
            raise CostError("ref 必须是字符串或 None")
        cost = self.compute(model, input_count, output_count, hit_count, miss_count)
        ts = time.time()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO cost_entries(ts, model, input_tokens, output_tokens, cache_hit_tokens, cache_miss_tokens, "
                "cost, scene, ref) VALUES (?,?,?,?,?,?,?,?,?)",
                (ts, model, input_count, output_count, hit_count, miss_count, cost, scene, ref),
            )
            connection.commit()
            cost_id = int(cursor.lastrowid)
        return {"cost_id": cost_id, "cost": cost, "ts": ts}

    def query(
        self,
        *,
        start_ts: float | None = None,
        end_ts: float | None = None,
        scene: str | None = None,
        model: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        if limit <= 0 or limit > 5000:
            raise CostError("limit 必须在 1~5000 之间")
        if scene is not None and scene not in SCENES:
            raise CostError(f"scene 非法: {scene!r}")
        clauses: list[str] = []
        values: list[Any] = []
        if start_ts is not None:
            clauses.append("ts >= ?")
            values.append(float(start_ts))
        if end_ts is not None:
            clauses.append("ts <= ?")
            values.append(float(end_ts))
        if scene is not None:
            clauses.append("scene = ?")
            values.append(scene)
        if model is not None:
            clauses.append("model = ?")
            values.append(model)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT cost_id, ts, model, input_tokens, output_tokens, cache_hit_tokens, cache_miss_tokens, cost, scene, ref FROM cost_entries {where} "
                "ORDER BY ts DESC LIMIT ?",
                [*values, limit],
            ).fetchall()
            totals = connection.execute(
                f"SELECT COUNT(*) AS count, COALESCE(SUM(cost), 0) AS total_cost, "
                f"COALESCE(SUM(input_tokens), 0) AS input_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens, "
                f"COALESCE(SUM(cache_hit_tokens), 0) AS cache_hit_tokens, COALESCE(SUM(cache_miss_tokens), 0) AS cache_miss_tokens "
                f"FROM cost_entries {where}",
                values,
            ).fetchone()
        items = [dict(row) for row in rows]
        return {
            "items": items,
            "summary": {
                "count": int(totals["count"]),
                "total_cost": float(totals["total_cost"]),
                "input_tokens": int(totals["input_tokens"]),
                "output_tokens": int(totals["output_tokens"]),
                "cache_hit_tokens": int(totals["cache_hit_tokens"]),
                "cache_miss_tokens": int(totals["cache_miss_tokens"]),
            },
        }


__all__ = ["SCENES", "CostError", "CostTracker", "open_database"]
