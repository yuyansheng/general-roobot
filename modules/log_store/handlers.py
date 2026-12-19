"""日志模块动作分发：把 ``log.*`` 动作绑定到 :class:`LogStore`。"""

from __future__ import annotations

import asyncio
from typing import Any

from common.hub_client import HubClient
from common.packet import action_ok

from .writer import LogStore, LogStoreError

WRITE_PARAMS = {
    "type": "object",
    "properties": {
        "level": {"type": "string", "enum": ["debug", "info", "warn", "error"]},
        "tags": {"type": "object"},
        "message": {"type": "string"},
    },
    "required": ["level", "tags", "message"],
    "additionalProperties": False,
}
WRITE_RETURNS = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "log_id": {"type": "string"}},
}


def register_actions(client: HubClient, store: LogStore) -> None:
    @client.register_action(
        "log.write",
        "写一条运行日志（tag 键必须已注册），返回日志标识。",
        params=WRITE_PARAMS,
        returns=WRITE_RETURNS,
    )
    async def _write(payload: dict[str, Any]) -> dict[str, Any]:
        tags = payload.get("tags", {})
        message = payload.get("message", "")
        level = payload.get("level", "")
        if not isinstance(tags, dict):
            raise LogStoreError("tags 必须是对象")
        result = await asyncio.to_thread(store.write, level, tags, message)
        return action_ok(**result)

    @client.register_action(
        "log.add_tag",
        "按日志标识追加/覆盖 tag。",
        params={
            "type": "object",
            "properties": {"log_id": {"type": "string"}, "tags": {"type": "object"}},
            "required": ["log_id", "tags"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
    )
    async def _add_tag(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(store.add_tag, payload.get("log_id", ""), payload.get("tags", {}))
        return {**result, "ok": True}

    @client.register_action(
        "log.query",
        "按 tag 组合交集、级别与时间范围查询日志。",
        params={
            "type": "object",
            "properties": {
                "tags": {"type": "object"},
                "level": {"type": "string"},
                "time_range": {"type": "object"},
                "limit": {"type": "integer"},
            },
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "items": {"type": "array"}}},
    )
    async def _query(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.query,
            payload.get("tags"),
            payload.get("level"),
            payload.get("time_range"),
            int(payload.get("limit", 200)),
        )
        return action_ok(**result)

    @client.register_action(
        "log.register_tag",
        "注册一个 tag 键（管理接口），可声明枚举值域。",
        params={
            "type": "object",
            "properties": {
                "tag_key": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
                "allowed_values": {"type": ["array", "null"], "items": {"type": "string"}},
            },
            "required": ["tag_key"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "tag_key": {"type": "string"}}},
        permission="admin",
    )
    async def _register_tag(payload: dict[str, Any]) -> dict[str, Any]:
        allowed = payload.get("allowed_values")
        result = await asyncio.to_thread(store.register_tag, payload.get("tag_key", ""), allowed)
        return action_ok(**result)

    @client.register_action(
        "log.list_tags",
        "列出已注册的 tag 键。",
        params={"type": "object", "properties": {}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "items": {"type": "array"}}},
    )
    async def _list_tags(payload: dict[str, Any]) -> dict[str, Any]:
        if payload:
            raise LogStoreError("log.list_tags 不接受入参")
        items = await asyncio.to_thread(store.list_tags)
        return action_ok(items=items)


__all__ = ["register_actions"]
