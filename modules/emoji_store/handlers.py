"""表情包库动作分发：识图打标、向量入库、分页浏览、语义检索与删除。"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import Any

import httpx

from common.hub_client import HubClient
from common.packet import action_ok
from common.path_utils import read_bytes

from .storage import EmojiStore, EmojiStoreError

LOGGER = logging.getLogger("emoji_store.handlers")

MAX_IMAGE_BYTES = 32 * 1024 * 1024
EMOJI_VISION_PROMPT = (
    "请描述这张表情包的画面神态、图中文字、角色动作，以及它适合表达的情绪与聊天场景。"
    "用一句到三句话概括，便于之后按语义检索。"
)


class LocalModelGateway:
    """本地小模型服务的 HTTP 网关（识图 + 向量）。"""

    def __init__(self, base_url: str, *, timeout: float = 240.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout))

    async def describe(self, image_b64: str) -> str:
        response = await self._http.post(
            f"{self.base_url}/v1/vision/recognize",
            json={"image_b64": image_b64, "ask": EMOJI_VISION_PROMPT},
        )
        if response.status_code != 200:
            raise EmojiStoreError(f"识图失败 {response.status_code}: {response.text[:300]}")
        payload = response.json()
        answer = payload.get("answer") if isinstance(payload, dict) else None
        if not isinstance(answer, str) or answer.strip() == "":
            raise EmojiStoreError("识图服务返回空描述")
        return answer.strip()

    async def embed(self, text: str) -> list[float]:
        response = await self._http.post(
            f"{self.base_url}/v1/embeddings",
            json={"texts": [text], "normalize": True},
        )
        if response.status_code != 200:
            raise EmojiStoreError(f"向量化失败 {response.status_code}: {response.text[:300]}")
        payload = response.json()
        embeddings = payload.get("embeddings") if isinstance(payload, dict) else None
        if not isinstance(embeddings, list) or len(embeddings) != 1:
            raise EmojiStoreError("向量服务返回结构非法")
        vector = embeddings[0]
        if not isinstance(vector, list) or len(vector) != 1024:
            raise EmojiStoreError("向量维度必须为 1024")
        return [float(value) for value in vector]

    async def aclose(self) -> None:
        await self._http.aclose()


def register_actions(client: HubClient, store: EmojiStore, gateway: LocalModelGateway) -> None:
    background: set[asyncio.Task[Any]] = set()

    @client.register_action(
        "emoji.add",
        "收录表情包：调识图生成描述与向量并按人格隔离入库，重复句柄幂等。",
        params={
            "type": "object",
            "properties": {
                "persona_id": {"type": "string"},
                "handle": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["persona_id", "handle"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "emoji_id": {"type": "string"},
                "description": {"type": "string"},
            },
        },
    )
    async def _add(payload: dict[str, Any]) -> dict[str, Any]:
        persona_id = payload.get("persona_id", "")
        handle = payload.get("handle", "")
        tags = payload.get("tags") or []
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise EmojiStoreError("tags 必须是字符串数组")
        existing = await asyncio.to_thread(store.get_existing, persona_id, handle)
        if existing is not None:
            return action_ok(**existing, created=False)

        file_info = await client.call_action("file", "file.info", {"handle": handle}, timeout=15.0)
        if not file_info or not file_info.get("ok", False):
            raise EmojiStoreError(f"文件句柄不可用: {handle}")
        if file_info.get("type") != "image":
            raise EmojiStoreError(f"表情包必须是图片类型，实际 {file_info.get('type')!r}")
        local_path = Path(str(file_info.get("local_path", "")))
        if not local_path.is_file():
            raise EmojiStoreError(f"文件模块返回的本地路径不存在: {local_path}")
        raw = await asyncio.to_thread(read_bytes, local_path)
        if len(raw) > MAX_IMAGE_BYTES:
            raise EmojiStoreError(f"图片超过大小上限 {MAX_IMAGE_BYTES} 字节")
        image_b64 = base64.b64encode(raw).decode("ascii")
        description = await gateway.describe(image_b64)
        vector = await gateway.embed(description)
        result = await asyncio.to_thread(store.add, persona_id, handle, description, tags, vector)
        return action_ok(emoji_id=result["emoji_id"], description=result["description"], created=result["created"])

    @client.register_action(
        "emoji.list",
        "分页列出某人格的表情包，可按 tag 过滤。",
        params={
            "type": "object",
            "properties": {
                "persona_id": {"type": "string"},
                "page": {"type": "integer"},
                "page_size": {"type": "integer"},
                "tag": {"type": ["string", "null"]},
            },
            "required": ["persona_id"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "items": {"type": "array"},
                "total": {"type": "integer"},
                "has_more": {"type": "boolean"},
            },
        },
    )
    async def _list(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.list,
            payload.get("persona_id", ""),
            int(payload.get("page", 1)),
            int(payload.get("page_size", 20)),
            payload.get("tag"),
        )
        return action_ok(**result)

    @client.register_action(
        "emoji.search",
        "按意图文本做 1024 维语义检索（按人格分区）。",
        params={
            "type": "object",
            "properties": {
                "persona_id": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["persona_id", "query"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "items": {"type": "array"}}},
    )
    async def _search(payload: dict[str, Any]) -> dict[str, Any]:
        query = payload.get("query", "")
        if not isinstance(query, str) or query.strip() == "":
            raise EmojiStoreError("query 必须是非空字符串")
        vector = await gateway.embed(query)
        result = await asyncio.to_thread(
            store.search, payload.get("persona_id", ""), vector, int(payload.get("limit", 5))
        )
        return action_ok(**result)

    @client.register_action(
        "emoji.get",
        "按标识取表情包详情与文件句柄。",
        params={
            "type": "object",
            "properties": {"persona_id": {"type": "string"}, "emoji_id": {"type": "string"}},
            "required": ["persona_id", "emoji_id"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "handle": {"type": "string"},
                "description": {"type": "string"},
                "tags": {"type": "array"},
            },
        },
    )
    async def _get(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(store.get, payload.get("persona_id", ""), payload.get("emoji_id", ""))
        return action_ok(**result)

    @client.register_action(
        "emoji.delete",
        "删除某人格的表情包并释放一次文件引用。",
        params={
            "type": "object",
            "properties": {"persona_id": {"type": "string"}, "emoji_id": {"type": "string"}},
            "required": ["persona_id", "emoji_id"],
        },
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
    )
    async def _delete(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(store.delete, payload.get("persona_id", ""), payload.get("emoji_id", ""))
        handle = result["handle"]

        async def _release() -> None:
            try:
                await client.call_action("file", "file.delete", {"handle": handle}, timeout=10.0)
            except Exception:  # noqa: BLE001 - 文件释放失败只记日志，不回滚已经完成的删除
                LOGGER.warning("表情包删除后释放文件引用失败: %s", handle)

        task = asyncio.create_task(_release(), name=f"emoji-release-{handle}")
        background.add(task)
        task.add_done_callback(background.discard)
        return action_ok(status=result["status"])


__all__ = ["EMOJI_VISION_PROMPT", "LocalModelGateway", "register_actions"]
