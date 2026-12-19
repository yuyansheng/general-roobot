"""OneBot v11 事件到 proto.message 负载的映射、附件转存与路由扇出。"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from common.hub_client import HubClient

LOGGER = logging.getLogger("qq_sdk.converter")

FILE_CATEGORY = {"image": "image", "record": "audio", "video": "video", "file": "document"}


class ConvertError(ValueError):
    """事件结构非法。"""


class MessageConverter:
    def __init__(
        self,
        client: HubClient,
        account_bindings: dict[str, str],
        group_bindings: dict[str, list[str]],
        onebot: Any = None,
    ) -> None:
        self.client = client
        self.account_bindings = {str(k): str(v) for k, v in account_bindings.items()}
        self.group_bindings = {str(k): [str(p) for p in v] for k, v in group_bindings.items()}
        self.onebot = onebot

    async def _resolve_attachment(
        self, event: dict[str, Any], data: dict[str, Any], self_id: str
    ) -> tuple[str, str]:
        """NapCat 的 file 段只带 file_id；返回 (下载地址, base64 内容)。"""

        existing = str(data.get("url") or "").strip()
        if existing.startswith(("http://", "https://")):
            return existing, ""
        file_id = str(data.get("file_id") or "").strip()
        if not file_id or self.onebot is None:
            return "", ""
        try:
            if event.get("message_type") == "group":
                result = await self.onebot.call_api(
                    self_id,
                    "get_group_file_url",
                    {"group_id": str(event.get("group_id", "")), "file_id": file_id},
                )
                url = str((result or {}).get("url") or (result or {}).get("file") or "").strip()
                if url:
                    return url, ""
        except Exception as exc:  # noqa: BLE001 - 群文件 URL 接口失败时走 get_file 兜底
            LOGGER.warning("解析文件下载地址失败: %s", exc)
        try:
            # 私聊 file_id 路径在 NapCat 中会卡在消息查询；文件名路径可直接下载。
            file_name = str(data.get("file") or data.get("name") or "").strip()
            params = {"file": file_name} if file_name else {"file_id": file_id}
            result = await self.onebot.call_api(self_id, "get_file", params, timeout=120.0)
            base64_content = str((result or {}).get("base64") or "")
            if base64_content:
                return "", base64_content
            local = str((result or {}).get("file") or (result or {}).get("url") or "")
            if local:
                import base64

                path = Path(local)
                if path.is_file():
                    return "", base64.b64encode(path.read_bytes()).decode("ascii")
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("get_file 获取附件失败: %s", exc)
        return "", ""

    async def _segments(self, event: dict[str, Any], self_id: str) -> list[dict[str, Any]]:
        raw_segments = event.get("message") or []
        if isinstance(raw_segments, str):
            raw_segments = [{"type": "text", "data": {"text": raw_segments}}]
        segments: list[dict[str, Any]] = []
        for segment in raw_segments:
            if not isinstance(segment, dict):
                continue
            segment_type = segment.get("type")
            data = segment.get("data") or {}
            if segment_type == "text":
                segments.append({"type": "text", "content": str(data.get("text", ""))})
            elif segment_type == "at":
                segments.append(
                    {
                        "type": "mention",
                        "user": {"platform": "qq", "ref": str(data.get("qq", ""))},
                        "display_name": str(data.get("name", "")),
                    }
                )
            elif segment_type == "reply":
                segments.append({"type": "quote", "quote_ref": str(data.get("id", ""))})
            elif segment_type in ("face", "mface"):
                label = data.get("summary") or data.get("name") or data.get("id") or data.get("face_id") or ""
                segments.append({"type": "text", "content": f"[QQ原生表情:{label}]"})
            elif segment_type in FILE_CATEGORY:
                url = data.get("url") or ""
                base64_content = ""
                if segment_type in ("file", "record"):
                    url, base64_content = await self._resolve_attachment(event, data, self_id)
                handle = None
                if url:
                    try:
                        result = await self.client.call_action(
                            "file", "file.fetch", {"url": str(url), "type": FILE_CATEGORY[segment_type]}, timeout=60.0
                        )
                        if isinstance(result, dict) and result.get("ok", False):
                            handle = result.get("handle")
                    except Exception as exc:  # noqa: BLE001 - 单个附件失败不丢弃整条消息
                        LOGGER.warning("附件转存失败: %s", exc)
                elif base64_content:
                    try:
                        result = await self.client.call_action(
                            "file",
                            "file.store",
                            {
                                "content": base64_content,
                                "type": FILE_CATEGORY[segment_type],
                                "name": str(data.get("name") or data.get("file") or "attachment"),
                            },
                            timeout=120.0,
                        )
                        if isinstance(result, dict) and result.get("ok", False):
                            handle = result.get("handle")
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("附件落盘失败: %s", exc)
                if handle:
                    segments.append(
                        {
                            "type": "file",
                            "file_ref": {
                                "category": FILE_CATEGORY[segment_type],
                                "handle": handle,
                                "name": str(data.get("name") or data.get("file") or "attachment"),
                            },
                        }
                    )
                else:
                    LOGGER.warning("附件缺少可用 URL，已跳过: %s", segment_type)
        return segments

    async def convert(self, event: dict[str, Any], self_id: str) -> list[dict[str, Any]]:
        post_type = event.get("post_type")
        if post_type == "message":
            message_type = event.get("message_type")
            sender = event.get("sender") or {}
            user_id = str(event.get("user_id", ""))
            nickname = str(sender.get("card") or sender.get("nickname") or user_id)
            scene = "group" if message_type == "group" else "private"
            session_id = str(event.get("group_id") if scene == "group" else user_id)
            segments = await self._segments(event, self_id)
            base = {
                "platform": "qq",
                "scene": scene,
                "session_id": session_id,
                "message_id": str(event.get("message_id") or uuid.uuid4().hex),
                "sender": {"platform": "qq", "ref": user_id, "name": nickname, "kind": "user"},
                "segments": segments,
                "raw": {**event, "self_id": self_id},
            }
            if scene == "group":
                personas = self.group_bindings.get(session_id) or []
                return [
                    {**base, "receiver": {"platform": "qq", "ref": persona, "name": persona, "kind": "persona"}}
                    for persona in dict.fromkeys(personas)
                ]
            persona = self.account_bindings.get(self_id)
            if not persona:
                return []
            return [
                {**base, "receiver": {"platform": "qq", "ref": persona, "name": persona, "kind": "persona"}}
            ]
        if post_type == "request":
            request_type = event.get("request_type")
            if request_type not in ("friend", "group"):
                return []
            persona = self.account_bindings.get(self_id)
            if not persona:
                return []
            scene = "friend_request" if request_type == "friend" else "group_request"
            user_id = str(event.get("user_id", ""))
            flag = str(event.get("flag", ""))
            segments = [
                {
                    "type": "text",
                    "content": str(event.get("comment") or ""),
                },
                {"type": "text", "content": f"request_id={flag}"},
            ]
            return [
                {
                    "platform": "qq",
                    "scene": scene,
                    "session_id": str(event.get("group_id") or user_id),
                    "message_id": uuid.uuid4().hex,
                    "sender": {"platform": "qq", "ref": user_id, "name": user_id, "kind": "user"},
                    "receiver": {"platform": "qq", "ref": persona, "name": persona, "kind": "persona"},
                    "segments": segments,
                    "raw": {**event, "self_id": self_id, "request_id": flag},
                }
            ]
        return []


__all__ = ["MessageConverter"]
