"""数据存储模块动作分发：统一查询、动态数据集与同一人关联。"""

from __future__ import annotations

import asyncio
from typing import Any

from common.hub_client import HubClient
from common.packet import action_ok

from .repository import DataStoreRepository


def register_actions(client: HubClient, repository: DataStoreRepository) -> None:
    @client.register_action(
        "data.query",
        "统一查询入口：type=packet|message|action|dataset。",
        params={
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["packet", "message", "action", "dataset"]},
            },
            "required": ["type"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "items": {"type": "array"}}},
    )
    async def _query(payload: dict[str, Any]) -> dict[str, Any]:
        result = await repository.query(payload)
        return action_ok(**result)

    @client.register_action(
        "data.define_dataset",
        "为动态协议注册数据集：建表、建索引、可选 1024 维向量列。",
        params={
            "type": "object",
            "properties": {
                "dataset": {"type": "string"},
                "fields": {"type": "array", "items": {"type": "object"}},
                "indexes": {"type": "array"},
                "vector_field": {"type": ["string", "null"]},
            },
            "required": ["dataset", "fields"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "dataset": {"type": "string"},
                "table": {"type": "string"},
                "has_vector": {"type": "boolean"},
            },
        },
    )
    async def _define_dataset(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            repository.define_dataset,
            payload.get("dataset", ""),
            payload.get("fields", []),
            payload.get("indexes"),
            payload.get("vector_field"),
            client.module_name,
        )
        return action_ok(**result)

    @client.register_action(
        "data.store",
        "向已注册的动态数据集写入一行或一批数据，开启向量列时同步写入向量。",
        params={
            "type": "object",
            "properties": {
                "dataset": {"type": "string"},
                "record_id": {"type": ["string", "null"]},
                "data": {"type": ["object", "array"]},
            },
            "required": ["dataset", "data"],
        },
        returns={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}, "record_id": {"type": "string"}},
        },
    )
    async def _store(payload: dict[str, Any]) -> dict[str, Any]:
        result = await repository.store_dataset(
            payload.get("dataset", ""),
            payload.get("data", {}),
            payload.get("record_id"),
        )
        return action_ok(record_id=result["record_id"])

    @client.register_action(
        "data.query_user",
        "查询用户 / 群 / 成员 / 同一人连通账号列表。",
        params={
            "type": "object",
            "properties": {
                "platform": {"type": ["string", "null"]},
                "ref": {"type": ["string", "null"]},
                "group_ref": {"type": ["string", "null"]},
            },
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "user": {"type": ["object", "null"]},
                "group": {"type": ["object", "null"]},
                "memberships": {"type": "array"},
                "group_key": {"type": ["string", "null"]},
                "linked_accounts": {"type": "array"},
            },
        },
    )
    async def _query_user(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(repository.query_user, payload)
        return action_ok(**result)

    @client.register_action(
        "data.link_identity",
        "建立同一人关联（追加 link 边）。",
        params={
            "type": "object",
            "properties": {
                "account_a": {"type": "string"},
                "account_b": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["account_a", "account_b", "reason"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
    )
    async def _link(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            repository.link_identity,
            payload.get("account_a", ""),
            payload.get("account_b", ""),
            payload.get("reason", ""),
        )
        return action_ok(**result)

    @client.register_action(
        "data.unlink_identity",
        "撤销同一人关联（追加 unlink 边）。",
        params={
            "type": "object",
            "properties": {
                "account_a": {"type": "string"},
                "account_b": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["account_a", "account_b", "reason"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
    )
    async def _unlink(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            repository.unlink_identity,
            payload.get("account_a", ""),
            payload.get("account_b", ""),
            payload.get("reason", ""),
        )
        return action_ok(**result)

    @client.register_action(
        "data.write_back_transcript",
        "把语音转写结果写回消息留痕的 plain_text 并重算语义向量。",
        params={
            "type": "object",
            "properties": {"record_id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["record_id", "text"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
    )
    async def _write_back(payload: dict[str, Any]) -> dict[str, Any]:
        result = await repository.write_back_transcript(payload.get("record_id", ""), payload.get("text", ""))
        return action_ok(**result)


__all__ = ["register_actions"]
