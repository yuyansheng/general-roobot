"""用户画像读写与归并/拆分策略。

画像按同一人组（``group_key``）存一份；组的计算归数据存储模块，本模块只做
内容长度控制与“认知整合”钩子。归并/拆分需要大模型做认知整合，钩子由组装层注入，
本模块不自行编造整合结果。
"""

from __future__ import annotations

import sqlite3
import time
from typing import Awaitable, Callable, Sequence

ProfileCompressor = Callable[[str], Awaitable[str]]
ProfileMerger = Callable[[Sequence[str]], Awaitable[str]]
ProfileSplitter = Callable[[str, Sequence[str], Sequence[str]], Awaitable[tuple[str, str]]]


class ProfileError(ValueError):
    """画像内容或整合钩子不合法。"""


class ProfileIntegrationUnavailable(RuntimeError):
    """需要大模型整合，但组装层尚未注入对应钩子。"""


class ProfileManager:
    def __init__(
        self,
        *,
        max_chars: int = 1500,
        compressor: ProfileCompressor | None = None,
        merger: ProfileMerger | None = None,
        splitter: ProfileSplitter | None = None,
    ) -> None:
        if max_chars <= 0:
            raise ValueError("max_chars 必须为正整数")
        self.max_chars = max_chars
        self._compressor = compressor
        self._merger = merger
        self._splitter = splitter

    # ------------------------------------------------------------------
    # DB
    # ------------------------------------------------------------------

    @staticmethod
    def get(connection: sqlite3.Connection, persona_id: str, group_key: str) -> str | None:
        row = connection.execute(
            "SELECT content FROM user_profiles WHERE persona_id = ? AND group_key = ?",
            (persona_id, group_key),
        ).fetchone()
        return row["content"] if row is not None else None

    @staticmethod
    def upsert(connection: sqlite3.Connection, persona_id: str, group_key: str, content: str) -> None:
        connection.execute(
            "INSERT INTO user_profiles(persona_id, group_key, content, ts) VALUES (?,?,?,?) "
            "ON CONFLICT(persona_id, group_key) DO UPDATE SET content = excluded.content, ts = excluded.ts",
            (persona_id, group_key, content, time.time()),
        )

    @staticmethod
    def fetch_many(
        connection: sqlite3.Connection, persona_id: str, keys: Sequence[str]
    ) -> dict[str, str]:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        rows = connection.execute(
            f"SELECT group_key, content FROM user_profiles WHERE persona_id = ? AND group_key IN ({placeholders})",
            [persona_id, *keys],
        ).fetchall()
        return {row["group_key"]: row["content"] for row in rows}

    @staticmethod
    def delete_many(connection: sqlite3.Connection, persona_id: str, keys: Sequence[str]) -> None:
        if not keys:
            return
        placeholders = ",".join("?" for _ in keys)
        connection.execute(
            f"DELETE FROM user_profiles WHERE persona_id = ? AND group_key IN ({placeholders})",
            [persona_id, *keys],
        )


    def bind(
        self,
        *,
        compressor: ProfileCompressor | None = None,
        merger: ProfileMerger | None = None,
        splitter: ProfileSplitter | None = None,
    ) -> None:
        """由组装层注入真实大模型钩子（覆盖构造时的占位）。"""

        if compressor is not None:
            self._compressor = compressor
        if merger is not None:
            self._merger = merger
        if splitter is not None:
            self._splitter = splitter

    # ------------------------------------------------------------------
    # 长度控制
    # ------------------------------------------------------------------

    async def prepare_content(self, content: str) -> str:
        if not isinstance(content, str):
            raise ProfileError("content 必须是字符串")
        if len(content) <= self.max_chars:
            return content
        if self._compressor is None:
            raise ProfileIntegrationUnavailable(
                f"画像长度 {len(content)} 超过上限 {self.max_chars}，但组装层未注入压缩钩子"
            )
        compressed = await self._compressor(content)
        if not isinstance(compressed, str) or compressed.strip() == "":
            raise ProfileIntegrationUnavailable("画像压缩钩子返回了空内容")
        if len(compressed) > self.max_chars:
            raise ProfileError(f"压缩后画像仍超过上限 {self.max_chars} 字符")
        return compressed

    # ------------------------------------------------------------------
    # 归并 / 拆分
    # ------------------------------------------------------------------

    async def merge_contents(self, contents: Sequence[str]) -> str:
        if self._merger is None:
            raise ProfileIntegrationUnavailable("画像归并需要组装层注入大模型整合钩子")
        merged = await self._merger([content for content in contents if content.strip()])
        if not isinstance(merged, str) or merged.strip() == "":
            raise ProfileIntegrationUnavailable("画像归并钩子返回了空内容")
        return await self.prepare_content(merged)

    async def split_content(self, content: str, facts_a: Sequence[str], facts_b: Sequence[str]) -> tuple[str, str]:
        if self._splitter is None:
            raise ProfileIntegrationUnavailable("画像拆分需要组装层注入大模型整合钩子")
        result = await self._splitter(content, list(facts_a), list(facts_b))
        if (
            not isinstance(result, tuple)
            or len(result) != 2
            or not all(isinstance(item, str) and item.strip() for item in result)
        ):
            raise ProfileIntegrationUnavailable("画像拆分钩子必须返回两份非空画像")
        first = await self.prepare_content(result[0])
        second = await self.prepare_content(result[1])
        return first, second


__all__ = [
    "ProfileCompressor",
    "ProfileError",
    "ProfileIntegrationUnavailable",
    "ProfileManager",
    "ProfileMerger",
    "ProfileSplitter",
]
