"""QQ 动作：动态暴露开关、高危参数拦截、同渠道顺序队列与节奏控制。"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from common.hub_client import HubClient
from common.packet import action_ok

from .onebot_ws import OneBotServer

LOGGER = logging.getLogger("qq_sdk.actions")

SEND_ACTIONS = ("say", "send_media", "send_emoji", "send_file")
LOW_RISK_ACTIONS = (
    "agree_friend_request",
    "add_friend",
    "agree_group_request",
    "delete_msg",
    "poke",
    "get_group_members",
    "get_group_info",
    "get_user_info",
)
HIGH_RISK_ACTIONS = ("kick_member", "mute_member", "mute_all", "set_admin", "leave_group")


class QQActions:
    def __init__(
        self,
        client: HubClient,
        server: OneBotServer,
        config: dict[str, Any],
    ) -> None:
        self.client = client
        self.server = server
        self.social = dict(config.get("social_action_config") or {})
        self.pacing = dict(config.get("pacing_config") or {})
        self._queues: dict[tuple[str, str], asyncio.Queue[dict[str, Any]]] = {}
        self._workers: dict[tuple[str, str], asyncio.Task[None]] = {}

    def _at_all_enabled(self) -> bool:
        return bool(self.social.get("at_all", False))

    def action_names(self) -> list[str]:
        names = list(SEND_ACTIONS) + list(LOW_RISK_ACTIONS)
        for name in HIGH_RISK_ACTIONS:
            if bool(self.social.get(name, False)):
                names.append(name)
        return names

    def register(self) -> None:
        self._register_say()
        self._register_find_contact()
        self._register_send_media()
        self._register_send_emoji()
        self._register_send_file()
        for name in LOW_RISK_ACTIONS:
            self._register_social(name)
        for name in HIGH_RISK_ACTIONS:
            if bool(self.social.get(name, False)):
                self._register_social(name)

    def _media_params(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "channel_ref": {"type": "string", "description": "目标会话：私聊填对方 QQ 号，群聊填群号；不能填机器人自己的号。"},
                "self_id": {"type": "string", "description": "机器人自己的 QQ 账号（当前人格运行的 QQ），不是用户 QQ；取当前人格同一人图里的 QQ 账号。"},
                "scene": {"type": "string", "enum": ["private", "group"], "description": "私聊填 private，群聊填 group。"},
            },
            "required": ["channel_ref", "self_id"],
        }

    def _register_say(self) -> None:
        properties: dict[str, Any] = {
            "channel_ref": {"type": "string", "description": "目标会话：私聊填对方 QQ 号，群聊填群号；不能填机器人自己的号。"},
            "self_id": {"type": "string", "description": "机器人自己的 QQ 账号（当前人格运行的 QQ），不是用户 QQ；取当前人格同一人图里的 QQ 账号。"},
            "text": {"type": "string", "description": "要发送的纯文本内容。"},
            "scene": {"type": "string", "enum": ["private", "group"], "description": "私聊填 private，群聊填 group。"},
            "at": {"type": "array", "items": {"type": "string"}, "description": "要 @ 的 QQ 号列表。"},
        }
        if self._at_all_enabled():
            properties["at_all"] = {"type": "boolean"}

        @self.client.register_action(
            "say",
            "向指定 QQ 会话发送文本。只有调用本动作才会真正把文本发出，直接输出正文不会送达；self_id 是机器人自己的 QQ 账号（当前人格运行的 QQ），channel_ref 是目标会话（私聊填对方 QQ、群聊填群号）；两者不能填成同一个用户。",
            params={"type": "object", "properties": properties, "required": ["channel_ref", "self_id", "text"]},
            returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "msg_id": {"type": "string"}}},
        )
        async def _say(payload: dict[str, Any]) -> dict[str, Any]:
            return await self._send_text(payload)

    def _register_find_contact(self) -> None:
        @self.client.register_action(
            "find_contact",
            "按昵称/备注/群名片/群名查找联系人、群或群成员；返回候选 user_id 或 group_id，供 say 的 channel_ref 使用。",
            params={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "要查找的昵称、备注、群名片或群名；留空列出全部候选。",
                    },
                    "group_ref": {"type": ["string", "null"], "description": "可选群号；填了查该群成员，不填查好友和群。"},
                    "kind": {
                        "type": "string",
                        "enum": ["all", "user", "group"],
                        "description": "不填 group_ref 时查好友和群，可用 user/group 限定。",
                    },
                    "self_id": {"type": ["string", "null"], "description": "可选机器人 QQ 账号。"},
                },
                "required": [],
            },
            returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "matches": {"type": "array"}}},
        )
        async def _find_contact(payload: dict[str, Any]) -> dict[str, Any]:
            name = str(payload.get("name", "")).strip()
            self_id = str(payload.get("self_id") or next(iter(self.server.active_bots), ""))
            if not self_id:
                return {"ok": False, "error_message": "没有在线 QQ 账号"}
            group_ref = str(payload.get("group_ref") or "").strip()
            kind = str(payload.get("kind") or "all").strip().lower()
            try:
                if group_ref:
                    rows = await self.server.call_api(
                        self_id, "get_group_member_list", {"group_id": group_ref}, timeout=20.0
                    )
                    source = "group"
                else:
                    rows: list[dict[str, Any]] = []
                    if kind in ("all", "user"):
                        friend_rows = await self.server.call_api(self_id, "get_friend_list", {}, timeout=20.0)
                        rows.extend(item for item in (friend_rows if isinstance(friend_rows, list) else []) if isinstance(item, dict))
                    if kind in ("all", "group"):
                        group_rows = await self.server.call_api(self_id, "get_group_list", {}, timeout=20.0)
                        rows.extend(item for item in (group_rows if isinstance(group_rows, list) else []) if isinstance(item, dict))
                    source = "all"
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error_message": f"查询失败: {exc}"}
            matches = []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                group_id = str(row.get("group_id") or "")
                group_name = str(row.get("group_name") or "")
                labels = [
                    str(row.get("nickname") or ""),
                    str(row.get("remark") or ""),
                    str(row.get("card") or ""),
                    group_name,
                ]
                if group_id or group_name:
                    matched = not name or any(
                        name.casefold() in label.casefold() for label in labels if label
                    )
                    if not matched:
                        continue
                    matches.append(
                        {
                            "kind": "group",
                            "group_id": group_id,
                            "name": group_name or group_id,
                            "member_count": row.get("member_count"),
                        }
                    )
                elif not name or any(name in label for label in labels if label):
                    matches.append(
                        {
                            "kind": "user",
                            "user_id": str(row.get("user_id") or ""),
                            "name": str(row.get("card") or row.get("remark") or row.get("nickname") or ""),
                            "source": source,
                        }
                    )
            return {"ok": True, "matches": matches}

    def _register_send_media(self) -> None:
        base = self._media_params()
        properties = base["properties"]
        properties.update({
            "media_type": {"type": "string", "enum": ["image", "video", "audio", "voice", "file"]},
            "media_ref": {"type": "object"},
            "audio_ref": {"type": "object"},
        })
        if self._at_all_enabled():
            properties["at_all"] = {"type": "boolean"}

        @self.client.register_action(
            "send_media",
            "发送图片/视频/音频（media_ref 传句柄，或传 audio_ref 使用 voice.synthesize 返回的 audio_ref 句柄）；发送语音必须显式填 media_type=voice 或 audio。",
            params={
                "type": "object",
                "properties": properties,
                "required": [*base.get("required", []), "media_type"],
                "anyOf": [{"required": ["media_ref"]}, {"required": ["audio_ref"]}],
            },
            returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "msg_id": {"type": "string"}}},
        )
        async def _media(payload: dict[str, Any]) -> dict[str, Any]:
            if payload.get("at_all") and not self._at_all_enabled():
                raise PermissionError("at_all 未开启，拒绝执行")
            media_ref = payload.get("media_ref") or payload.get("audio_ref") or {}
            if not isinstance(media_ref, dict):
                raise ValueError("media_ref/audio_ref 必须是对象")
            handle = media_ref.get("handle")
            if not handle and media_ref.get("type") in ("handle", "attachment"):
                handle = media_ref.get("ref")
            provided_audio_ref = bool(payload.get("audio_ref"))
            media_type = str(payload.get("media_type") or "").strip().lower()
            if media_type not in ("image", "video", "audio", "voice", "file"):
                raise ValueError("media_type 必填，且必须是 image/video/audio/voice/file 之一")
            LOGGER.info(
                "send_media media_type=%s ref_type=%s has_handle=%s audio_ref=%s ref=%s",
                media_type,
                media_ref.get("type") or "",
                bool(handle),
                provided_audio_ref,
                str(media_ref.get("ref") or "")[:160],
            )
            if not handle and media_ref.get("type") == "path":
                raw_path = Path(str(media_ref.get("ref") or ""))
                if not raw_path.is_absolute():
                    raw_path = Path.cwd() / raw_path
                temporary: Path | None = None
                if media_type in ("audio", "voice") and raw_path.suffix.lower() == ".wav":
                    ffmpeg = shutil.which("ffmpeg")
                    if not ffmpeg:
                        raise ValueError("QQ 发送 WAV 语音需要 ffmpeg 转码，但未找到 ffmpeg")
                    fd, temp_name = tempfile.mkstemp(suffix=".amr")
                    os.close(fd)
                    temporary = Path(temp_name)
                    completed = await asyncio.to_thread(
                        subprocess.run,
                        [
                            ffmpeg,
                            "-y",
                            "-i",
                            str(raw_path),
                            "-ar",
                            "8000",
                            "-ac",
                            "1",
                            "-codec:a",
                            "libopencore_amrnb",
                            "-b:a",
                            "12.2k",
                            str(temporary),
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if completed.returncode != 0:
                        temporary.unlink(missing_ok=True)
                        raise ValueError(f"WAV 转 AMR 失败: {completed.stderr[-300:]}")
                    raw_path = temporary
                try:
                    content = await asyncio.to_thread(raw_path.read_bytes)
                    stored = await self.client.call_action(
                        "file",
                        "file.store",
                        {"content": base64.b64encode(content).decode("ascii"), "type": "audio", "name": raw_path.name},
                        timeout=30.0,
                    )
                    handle = stored.get("handle") if isinstance(stored, dict) else None
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
            path = await self._file_uri(handle)
            segment_type = "image" if media_type == "image" else "record" if media_type in ("audio", "voice") else "file"
            return await self._enqueue_send(payload, [{"type": segment_type, "data": {"file": path}}])

    def _register_send_emoji(self) -> None:
        @self.client.register_action(
            "send_emoji",
            "发送表情（face 或 sticker 句柄）。",
            params={
                "type": "object",
                "properties": {
                    "channel_ref": {"type": "string"},
                    "self_id": {"type": "string"},
                    "scene": {"type": "string", "enum": ["private", "group"]},
                    "emoji_type": {"type": "string", "enum": ["face", "sticker"]},
                    "emoji_ref": {"type": "string"},
                },
                "required": ["channel_ref", "self_id", "emoji_type", "emoji_ref"],
            },
            returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "msg_id": {"type": "string"}}},
        )
        async def _emoji(payload: dict[str, Any]) -> dict[str, Any]:
            if payload.get("emoji_type") == "face":
                segment = {"type": "face", "data": {"id": str(payload.get("emoji_ref", ""))}}
            else:
                path = await self._file_uri(str(payload.get("emoji_ref", "")))
                segment = {"type": "image", "data": {"file": path}}
            return await self._enqueue_send(payload, [segment])

    def _register_send_file(self) -> None:
        @self.client.register_action(
            "send_file",
            "发送文件。file_ref 使用 {'handle': 'sha256:...'}；也兼容 "
            "{'type': 'attachment', 'ref': 'sha256:...'} 形式的文件引用。file_name 用于显示文件名。",
            params={
                "type": "object",
                "properties": {
                    "channel_ref": {"type": "string"},
                    "self_id": {"type": "string"},
                    "scene": {"type": "string", "enum": ["private", "group"]},
                    "file_ref": {
                        "type": "object",
                        "description": "文件引用；优先使用 {'handle': 'sha256:...'}，也兼容 type=attachment 的 ref 形式",
                    },
                    "file_name": {"type": "string"},
                },
                "required": ["channel_ref", "self_id", "file_ref", "file_name"],
            },
            returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "msg_id": {"type": "string"}}},
        )
        async def _file(payload: dict[str, Any]) -> dict[str, Any]:
            raw_ref = payload.get("file_ref")
            if isinstance(raw_ref, str):
                handle = raw_ref
            elif isinstance(raw_ref, dict):
                handle = raw_ref.get("handle")
                if not handle and raw_ref.get("type") in ("handle", "attachment"):
                    handle = raw_ref.get("ref")
                if not handle:
                    handle = raw_ref.get("ref")
            else:
                handle = None
            if not isinstance(handle, str) or handle == "":
                raise ValueError("缺少文件句柄")
            path = await self._file_uri(handle)
            return await self._enqueue_send(payload, [{"type": "file", "data": {"file": path, "name": payload.get("file_name", "")}}])

    def _register_social(self, name: str) -> None:
        schemas: dict[str, tuple[str, dict[str, Any], list[str]]] = {
            "agree_friend_request": (
                "同意/拒绝好友申请（request_id 来自事件）。",
                {
                    "self_id": {"type": "string"},
                    "request_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["agree", "decline"]},
                },
                ["self_id", "request_id", "action"],
            ),
            "add_friend": (
                "向指定 QQ 号发起好友申请（NapCat 侧按同意处理）。",
                {"self_id": {"type": "string"}, "user_id": {"type": "string"}},
                ["self_id", "user_id"],
            ),
            "agree_group_request": (
                "同意/拒绝入群邀请（request_id 来自事件）。",
                {
                    "self_id": {"type": "string"},
                    "request_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["agree", "decline"]},
                },
                ["self_id", "request_id", "action"],
            ),
            "delete_msg": (
                "撤回指定消息（msg_id 为 OneBot message_id）。",
                {"self_id": {"type": "string"}, "msg_id": {"type": "string"}},
                ["self_id", "msg_id"],
            ),
            "poke": (
                "戳一戳：user_id 为目标 QQ，群聊时 channel_ref 填群号。",
                {
                    "self_id": {"type": "string"},
                    "user_id": {"type": "string"},
                    "channel_ref": {"type": "string"},
                },
                ["self_id", "user_id"],
            ),
            "get_group_members": (
                "获取群成员列表。",
                {"self_id": {"type": "string"}, "group_id": {"type": "string"}},
                ["self_id", "group_id"],
            ),
            "get_group_info": (
                "获取群名称、人数、群主。",
                {"self_id": {"type": "string"}, "group_id": {"type": "string"}},
                ["self_id", "group_id"],
            ),
            "get_user_info": (
                "获取陌生人资料。",
                {"self_id": {"type": "string"}, "user_id": {"type": "string"}},
                ["self_id", "user_id"],
            ),
            "kick_member": (
                "踢出群成员。",
                {"self_id": {"type": "string"}, "group_id": {"type": "string"}, "user_id": {"type": "string"}},
                ["self_id", "group_id", "user_id"],
            ),
            "mute_member": (
                "禁言群成员（duration 秒）。",
                {
                    "self_id": {"type": "string"},
                    "group_id": {"type": "string"},
                    "user_id": {"type": "string"},
                    "duration": {"type": "integer"},
                },
                ["self_id", "group_id", "user_id"],
            ),
            "mute_all": (
                "全员禁言开关。",
                {"self_id": {"type": "string"}, "group_id": {"type": "string"}, "enable": {"type": "boolean"}},
                ["self_id", "group_id", "enable"],
            ),
            "set_admin": (
                "设置/取消群管理员。",
                {
                    "self_id": {"type": "string"},
                    "group_id": {"type": "string"},
                    "user_id": {"type": "string"},
                    "enable": {"type": "boolean"},
                },
                ["self_id", "group_id", "user_id", "enable"],
            ),
            "leave_group": (
                "退出群聊。",
                {"self_id": {"type": "string"}, "group_id": {"type": "string"}},
                ["self_id", "group_id"],
            ),
        }
        description, properties, required = schemas[name]

        @self.client.register_action(
            name,
            description,
            params={"type": "object", "properties": properties, "required": required},
            returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
        )
        async def _handler(payload: dict[str, Any]) -> dict[str, Any]:
            result = await self._call_social(name, payload)
            return action_ok(**result)

    async def _call_social(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        self_id = str(payload.get("self_id", ""))
        if name == "agree_friend_request":
            await self.server.call_api(self_id, "set_friend_add_request", {"flag": payload.get("request_id"), "approve": payload.get("action") == "agree"})
        elif name == "agree_group_request":
            await self.server.call_api(self_id, "set_group_add_request", {"flag": payload.get("request_id"), "sub_type": "invite", "approve": payload.get("action") == "agree"})
        elif name == "add_friend":
            await self.server.call_api(self_id, "set_friend_add_request", {"flag": payload.get("user_id"), "approve": True})
        elif name == "delete_msg":
            await self.server.call_api(self_id, "delete_msg", {"message_id": payload.get("msg_id")})
        elif name == "poke":
            params = {"user_id": payload.get("user_id")}
            if str(payload.get("channel_ref", "")).isdigit():
                params["group_id"] = payload.get("channel_ref")
            await self.server.call_api(self_id, "send_poke", params)
        elif name == "get_group_members":
            data = await self.server.call_api(self_id, "get_group_member_list", {"group_id": payload.get("group_id")})
            return {"members": data if isinstance(data, list) else []}
        elif name == "get_group_info":
            data = await self.server.call_api(self_id, "get_group_info", {"group_id": payload.get("group_id")})
            return {"group_name": data.get("group_name", ""), "member_count": data.get("member_count", 0), "owner_id": str(data.get("owner_id", ""))}
        elif name == "get_user_info":
            data = await self.server.call_api(self_id, "get_stranger_info", {"user_id": payload.get("user_id")})
            return {"nickname": data.get("nickname", ""), "avatar": data.get("avatar", "")}
        elif name == "kick_member":
            await self.server.call_api(self_id, "set_group_kick", {"group_id": payload.get("group_id"), "user_id": payload.get("user_id")})
        elif name == "mute_member":
            await self.server.call_api(self_id, "set_group_ban", {"group_id": payload.get("group_id"), "user_id": payload.get("user_id"), "duration": payload.get("duration", 60)})
        elif name == "mute_all":
            await self.server.call_api(self_id, "set_group_whole_ban", {"group_id": payload.get("group_id"), "enable": bool(payload.get("enable"))})
        elif name == "set_admin":
            await self.server.call_api(self_id, "set_group_admin", {"group_id": payload.get("group_id"), "user_id": payload.get("user_id"), "enable": bool(payload.get("enable"))})
        elif name == "leave_group":
            await self.server.call_api(self_id, "set_group_leave", {"group_id": payload.get("group_id")})
        return {"status": "ok"}

    async def _send_text(self, payload: dict[str, Any]) -> dict[str, Any]:
        at_all = bool(payload.get("at_all", False))
        if at_all and not self._at_all_enabled():
            raise PermissionError("at_all 未开启，拒绝执行")
        segments: list[dict[str, Any]] = []
        for target in payload.get("at") or []:
            segments.append({"type": "at", "data": {"qq": str(target)}})
        if at_all:
            segments.append({"type": "at", "data": {"qq": "all"}})
        segments.append({"type": "text", "data": {"text": str(payload.get("text", ""))}})
        return await self._enqueue_send(payload, segments)

    async def _file_uri(self, handle: Any) -> str:
        if not isinstance(handle, str) or handle == "":
            raise ValueError("缺少文件句柄")
        info = await self.client.call_action("file", "file.info", {"handle": handle}, timeout=15.0)
        if not isinstance(info, dict) or not info.get("ok", False):
            raise ValueError(f"文件句柄不可用: {handle}")
        return f"file:///{str(info.get('local_path', '')).replace(chr(92), '/')}"

    async def _enqueue_send(self, payload: dict[str, Any], segments: list[dict[str, Any]]) -> dict[str, Any]:
        self_id = str(payload.get("self_id", ""))
        channel = str(payload.get("channel_ref", ""))
        scene = str(payload.get("scene", ""))
        key = (self_id, channel, scene)
        queue = self._queues.get(key)
        if queue is None:
            queue = asyncio.Queue()
            self._queues[key] = queue
            self._workers[key] = asyncio.create_task(self._worker(key))
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        await queue.put({"segments": segments, "future": future, "scene": scene, "text": "".join(s.get("data", {}).get("text", "") for s in segments)})
        return await future

    async def _worker(self, key: tuple[str, str, str]) -> None:
        self_id, channel, scene = key
        queue = self._queues[key]
        while True:
            item = await queue.get()
            try:
                delay = min(2.5, float(self.pacing.get("base_delay_ms", 400)) / 1000.0 + len(item["text"]) * float(self.pacing.get("ms_per_char", 35)) / 1000.0)
                if delay > 0:
                    await asyncio.sleep(delay)
                params: dict[str, Any] = {"message": item["segments"]}
                is_group = item.get("scene") == "group"
                if is_group:
                    params["group_id"] = channel
                    params["message_type"] = "group"
                else:
                    params["user_id"] = channel
                    params["message_type"] = "private"
                data: dict[str, Any] | None = None
                for attempt in range(3):
                    try:
                        data = await self.server.call_api(self_id, "send_msg", params)
                        break
                    except Exception as exc:  # noqa: BLE001
                        has_record = any(seg.get("type") == "record" for seg in item["segments"])
                        if attempt < 2 and has_record and "rich media transfer failed" in str(exc):
                            LOGGER.warning("QQ 语音 rich media 上传失败，重试 %s/2", attempt + 1)
                            await asyncio.sleep(1.5)
                            continue
                        raise
                if data is None:
                    raise RuntimeError("send_msg 未返回结果")
                LOGGER.info(
                    "QQ 发送 self_id=%s channel=%s scene=%s msg_id=%s",
                    self_id,
                    channel,
                    "group" if is_group else "private",
                    data.get("message_id", ""),
                )
                item["future"].set_result({"ok": True, "msg_id": str(data.get("message_id", "")), "status": "sent"})
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("QQ 发送失败 self_id=%s channel=%s scene=%s: %s", self_id, channel, scene, exc)
                if not item["future"].done():
                    item["future"].set_result({"ok": False, "error_kind": "execution_failed", "error_message": str(exc)})
            finally:
                queue.task_done()


__all__ = ["HIGH_RISK_ACTIONS", "LOW_RISK_ACTIONS", "QQActions", "SEND_ACTIONS"]
