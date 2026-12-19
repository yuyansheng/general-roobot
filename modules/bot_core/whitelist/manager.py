"""按工具配置的内置工具白名单：无记录/空配置默认全开放，denied 优先。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

from common.hub_client import HubClient

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS whitelist (
    persona_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    allowed_json TEXT NOT NULL,
    denied_json TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (persona_id, tool_name)
);
"""


class WhitelistError(ValueError):
    """白名单入参错误。"""


def open_database(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


class DataLookup:
    """同一人组展开所需的数据模块最小客户端。"""

    def __init__(self, client: HubClient, *, timeout: float = 15.0) -> None:
        self._client = client
        self._timeout = timeout

    async def linked_accounts(self, account: str) -> list[str]:
        if not isinstance(account, str) or ":" not in account:
            raise WhitelistError(f"账号必须形如 platform:ref: {account!r}")
        platform, ref = account.split(":", 1)
        response = await self._client.call_action(
            "data", "data.query_user", {"platform": platform, "ref": ref}, timeout=self._timeout
        )
        if not isinstance(response, dict) or not response.get("ok", False):
            raise WhitelistError(f"查询同一人组失败: {response!r}")
        accounts = [
            str(item["account"])
            for item in response.get("linked_accounts") or []
            if isinstance(item, dict) and item.get("account")
        ]
        if account not in accounts:
            accounts.append(account)
        return accounts


class WhitelistManager:
    def __init__(self, db_path: Path, *, default_allowed: Sequence[str] | None = None) -> None:
        self.db_path = Path(db_path)
        self.default_allowed = list(default_allowed or [])
        self._lock = threading.RLock()
        with self._connect() as connection:
            columns = [row["name"] for row in connection.execute("PRAGMA table_info(whitelist)")]
            if columns and "tool_name" not in columns:
                connection.execute("DROP TABLE whitelist")
            connection.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    @staticmethod
    def _check_names(values: Any, label: str) -> list[str]:
        if not isinstance(values, list):
            raise WhitelistError(f"{label} 必须是字符串数组")
        result: list[str] = []
        for value in values:
            if not isinstance(value, str) or value.strip() == "":
                raise WhitelistError(f"{label} 含非法项: {value!r}")
            if value not in result:
                result.append(value)
        return result

    @staticmethod
    def _check_tool(persona_id: str, tool_name: str) -> None:
        if not isinstance(persona_id, str) or persona_id == "":
            raise WhitelistError("persona_id 不能为空")
        if not isinstance(tool_name, str) or tool_name == "":
            raise WhitelistError("tool_name 不能为空")

    def set(self, persona_id: str, tool_name: str, allowed: Any, denied: Any) -> dict[str, Any]:
        self._check_tool(persona_id, tool_name)
        allowed_list = self._check_names(allowed, "allowed")
        denied_list = self._check_names(denied, "denied")
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO whitelist(persona_id, tool_name, allowed_json, denied_json, ts) VALUES (?,?,?,?,?) "
                "ON CONFLICT(persona_id, tool_name) DO UPDATE SET allowed_json = excluded.allowed_json, "
                "denied_json = excluded.denied_json, ts = excluded.ts",
                (
                    persona_id,
                    tool_name,
                    json.dumps(allowed_list, ensure_ascii=False),
                    json.dumps(denied_list, ensure_ascii=False),
                    time.time(),
                ),
            )
            connection.commit()
        return {"status": "ok"}

    def get(self, persona_id: str, tool_name: str) -> dict[str, Any] | None:
        self._check_tool(persona_id, tool_name)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT allowed_json, denied_json, ts FROM whitelist WHERE persona_id = ? AND tool_name = ?",
                (persona_id, tool_name),
            ).fetchone()
        if row is None:
            return None
        return {
            "persona_id": persona_id,
            "tool_name": tool_name,
            "allowed": json.loads(row["allowed_json"]),
            "denied": json.loads(row["denied_json"]),
            "ts": row["ts"],
        }

    async def is_allowed(
        self,
        persona_id: str,
        tool_name: str,
        subject: str,
        lookup: DataLookup | None = None,
    ) -> bool:
        """无记录或 allowed/denied 均空 -> True；denied 优先；allowed 非空按交集。"""

        self._check_tool(persona_id, tool_name)
        accounts = await lookup.linked_accounts(subject) if lookup is not None else [subject]
        accounts_set = set(accounts)
        row = self.get(persona_id, tool_name)
        if row is None:
            return True
        allowed = set(row["allowed"])
        denied = set(row["denied"])
        if not allowed and not denied:
            return True
        if accounts_set & denied:
            return False
        if allowed:
            return bool(accounts_set & allowed)
        return True

    async def filter_allowed(
        self,
        persona_id: str,
        subject: str,
        tool_names: Iterable[str],
        lookup: DataLookup | None = None,
    ) -> set[str]:
        allowed: set[str] = set()
        for name in tool_names:
            if await self.is_allowed(persona_id, name, subject, lookup):
                allowed.add(name)
        return allowed

    @staticmethod
    def filter_tools(tools: Sequence[str], allowed: Sequence[str]) -> list[str]:
        allowed_set = set(allowed)
        return [tool for tool in tools if tool in allowed_set]


__all__ = ["DataLookup", "WhitelistError", "WhitelistManager", "open_database"]
