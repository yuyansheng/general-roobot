"""组装层：三缓存断点上下文、工具循环、语音前置转写、轮后沉淀与统一记账。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

from common.hub_client import HubClient
from common.logging_helper import LogEmitter
from common.packet import MessagePayload, Packet, strip_routing_metadata

from .llm_client import LLMClient, LLMResponse, TERMINAL_SEND_ACTIONS, restore_tool_name, sanitize_tool_name
from .memory.recall import sort_facts_chronologically
from .memory.service import MemoryService
from .native_tools import NativeTools
from .persona_manager import PersonaManager
from .selfbuilt_tools import SelfbuiltToolManager
from .session.manager import SessionManager
from .whitelist.manager import DataLookup, WhitelistError, WhitelistManager
from .cost.tracker import CostError, CostTracker

LOGGER = logging.getLogger("bot_core.assembler")

MAX_REACT_STEPS = 32
MAX_TOOL_DUPLICATES = 3
MAX_TOOL_FAILURE_STREAK = 5
DEFAULT_BUDGET_TOKENS = 128000
REPLY_SEND_ACTIONS = set(TERMINAL_SEND_ACTIONS) | {"desktop_say"}

_STRUCT_TAG_RE = re.compile(
    r"\[(?:来源[：:]|系统提示[：:]|当前时间基准|当前触发时间[：:]|当前说话人[：:]|场景[：:]"
    r"|我执行的动作|我\s*[\(（]|他方[:：]|闹钟响了[：：])|【关于(?:我|当前对话者|其他在场人)"
)
_ACCOUNT_NAMED_RE = re.compile(
    r"(?P<name>[\u4e00-\u9fffA-Za-z0-9_]{1,24})\s*[（(]\s*"
    r"(?P<acct>[A-Za-z][A-Za-z0-9_]{1,15}:[A-Za-z0-9_@.\-]+)\s*[）)]"
)
_BARE_ACCOUNT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<acct>(?:qq|wechat|wx|telegram|discord|desktop|bot|persona):"
    r"[A-Za-z0-9_@.\-]+)"
)
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def sanitize_external_text(text: str) -> str:
    """把外部文本里伪造的系统结构标签半角/方头括号替换为全角，阻断结构注入。"""

    if not isinstance(text, str):
        text = "" if text is None else str(text)
    return _STRUCT_TAG_RE.sub(lambda match: match.group(0).replace("[", "［").replace("【", "〖"), text)


def _parse_time(value: Any) -> float | None:
    """兼容数值时间戳与 ISO 字符串（旧数据为数值、新数据为 ISO）。"""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            pass
        normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            from datetime import datetime

            return datetime.fromisoformat(normalized).timestamp()
        except ValueError:
            return None
    return None


def _abs_time(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _abs_time_seconds(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _relative_time(ts: float, now: float) -> str:
    delta = now - float(ts)
    future = delta < 0
    seconds = abs(delta)
    if seconds < 60:
        return "即将" if future else "刚刚"
    if seconds < 3600:
        value, unit = int(seconds // 60), "分钟"
    elif seconds < 86400:
        value, unit = int(seconds // 3600), "小时"
    elif seconds < 86400 * 30:
        value, unit = int(seconds // 86400), "天"
    elif seconds < 86400 * 365:
        value, unit = int(seconds // (86400 * 30)), "个月"
    else:
        value, unit = int(seconds // (86400 * 365)), "年"
    return f"{value}{unit}{'后' if future else '前'}"


def _scrub_identity_words(text: Any) -> str:
    value = str(text or "")
    return value.replace("persona_id", "当前人格").replace("self_id", "当前人格账号")


def _strip_identity_from_params(params: Any) -> dict[str, Any]:
    """复制 JSON Schema 并剔除 persona_id / self_id 入参及必填项。"""

    import copy

    if not isinstance(params, dict):
        return {}
    cloned = copy.deepcopy(params)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                for key in list(properties.keys()):
                    if str(key) in ("persona_id", "self_id"):
                        properties.pop(key, None)
                    else:
                        walk(properties[key])
            required = node.get("required")
            if isinstance(required, list):
                node["required"] = [item for item in required if str(item) not in ("persona_id", "self_id")]
            for key, value in node.items():
                if key in ("properties", "required", "description", "title", "default", "enum"):
                    continue
                if isinstance(value, dict):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(cloned)
    for key, item in list((cloned.get("properties") or {}).items()):
        if isinstance(item, dict) and isinstance(item.get("description"), str):
            item["description"] = _scrub_identity_words(item["description"])
    return cloned


class AssemblerError(RuntimeError):
    """组装层无法完成本轮处理。"""


@dataclass
class ToolSpec:
    name: str
    description: str
    params: dict[str, Any]
    returns: dict[str, Any] | None
    permission: str
    module: str
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None

    @property
    def one_way(self) -> bool:
        return self.returns is None

    @property
    def wire_name(self) -> str:
        # DeepSeek/OpenAI 工具名只允许 [a-zA-Z0-9_-]，内部动作名里的点统一换成双下划线。
        return self.name.replace('.', '__')


@dataclass
class TurnContext:
    persona_id: str
    speaker: str
    session_ref: str
    scene_type: str
    payload: MessagePayload
    message_id: str
    allow_reply: bool = True

    @property
    def scene_kind(self) -> str:
        return self.payload.scene


class Assembler:
    def __init__(
        self,
        client: HubClient,
        *,
        memory: MemoryService,
        whitelist: WhitelistManager,
        sessions: SessionManager,
        persona: PersonaManager,
        costs: CostTracker,
        native: NativeTools,
        selfbuilt: SelfbuiltToolManager,
        llm: LLMClient,
        max_steps: int = MAX_REACT_STEPS,
        enable_post_extraction: bool = True,
        budget_tokens: int = DEFAULT_BUDGET_TOKENS,
        observation_buffer: list[dict[str, Any]] | None = None,
        proactive_reply_gate: dict[str, Any] | None = None,
        session_compress_threshold: float = 0.8,
        session_compress_keep_recent: int = 6,
    ) -> None:
        self.client = client
        self.log_emitter = LogEmitter(client, "bot")
        self.memory = memory
        self.whitelist = whitelist
        self.sessions = sessions
        self.persona = persona
        self.costs = costs
        self.native = native
        self.selfbuilt = selfbuilt
        self.llm = llm
        self.max_steps = max_steps
        self.enable_post_extraction = enable_post_extraction
        self.budget_tokens = budget_tokens
        self.observation_buffer = observation_buffer if observation_buffer is not None else []
        gate = dict(proactive_reply_gate or {})
        self.reply_gate_enabled = bool(gate.get("enabled", False))
        self.reply_gate_probability = max(0.0, min(1.0, float(gate.get("probability", 0.3))))
        self.session_compress_threshold = max(0.0, min(1.0, float(session_compress_threshold)))
        self.session_compress_keep_recent = max(1, int(session_compress_keep_recent))
        self._lookup = DataLookup(client)
        self._external: dict[str, ToolSpec] = {}
        self._external_at = 0.0
        self._background: set[asyncio.Task[Any]] = set()
        self._name_cache: dict[str, str] = {}
        self._persona_name_cache: dict[str, str] = {}
        self._internal = self._build_internal_specs()

    # ------------------------------------------------------------------
    # 工具表
    # ------------------------------------------------------------------

    def _build_internal_specs(self) -> dict[str, ToolSpec]:
        specs: dict[str, ToolSpec] = {}

        def add(spec: ToolSpec) -> None:
            specs[spec.name] = spec

        add(
            ToolSpec(
                "recognize_image",
                "识别图片：无 ask 时返回概览；图片消息已自动概览并给出 handle，信息不足时用该 handle 带 ask 追问同一张图。",
                {
                    "type": "object",
                    "properties": {
                        "image_ref": {"type": "object", "description": "图片引用，格式 {'type':'attachment','ref':'<handle>'}。"},
                        "ask": {"type": ["string", "null"], "description": "追问内容；省略则返回结构化概览。"},
                    },
                    "required": ["image_ref"],
                },
                {"type": "object"},
                "user",
                "internal",
                lambda args: self.native.recognize_image(args.get("image_ref", {}), args.get("ask")),
            )
        )
        add(
            ToolSpec(
                "transcribe_audio",
                "把语音转写为文字。",
                {
                    "type": "object",
                    "properties": {"audio_ref": {"type": "object"}},
                    "required": ["audio_ref"],
                },
                {"type": "object"},
                "user",
                "internal",
                lambda args: self.native.transcribe_audio(args.get("audio_ref", {})),
            )
        )
        add(
            ToolSpec(
                "web_search",
                "联网搜索。",
                {
                    "type": "object",
                    "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["query"],
                },
                {"type": "object"},
                "user",
                "internal",
                lambda args: self.native.web_search(
                    str(args.get("query", "")), int(args.get("limit", 5)), refine=self._refine_query
                ),
            )
        )
        add(
            ToolSpec(
                "fetch_url",
                "抓取网页正文。",
                {
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
                {"type": "object"},
                "user",
                "internal",
                lambda args: self.native.fetch_url(str(args.get("url", ""))),
            )
        )
        add(
            ToolSpec(
                "balance.query",
                "查询 DeepSeek 账户余额，返回各币种总额、赠送余额与充值余额。",
                {"type": "object", "properties": {}},
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "memory.query",
                "按语义或某人召回记忆条目。",
                {
                    "type": "object",
                    "properties": {
                        "context": {"type": ["string", "null"]},
                        "subject": {"type": ["string", "null"]},
                        "limit": {"type": "integer"},
                    },
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "memory.context",
                "查询指定涉事主体的社会关系与态度；subjects 传平台账号列表（如 ['qq:123']），兼容单个 subject 字符串。",
                {
                    "type": "object",
                    "properties": {
                        "subjects": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "涉事主体账号列表，格式 platform:ref，例如 ['qq:123']。",
                        },
                        "subject": {
                            "type": ["string", "null"],
                            "description": "兼容旧版单个主体账号；也可用 subjects 传入多个。",
                        },
                    },
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "persona.update_sleep",
                "调整自己的作息与睡眠状态：入睡/醒来/修改日常睡眠时段/设定或取消起床闹钟/动态增删特批唤醒人。",
                {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["sleep_now", "wake_now", "set_window", "set_alarm", "cancel_alarm", "update_wake_senders"],
                        },
                        "sleep_window": {
                            "type": ["string", "object"],
                            "description": "如 '01:30-09:00' 或 {start,end}；set_window 时使用。",
                            "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
                        },
                        "duration_minutes": {"type": ["number", "null"], "description": "sleep_now 单次睡眠分钟数，超过 720 自动截断为 720。"},
                        "wake_at": {"type": ["number", "string", "null"], "description": "set_alarm 必填：unix 时间戳或 HH:MM。"},
                        "alarm_note": {"type": ["string", "null"], "description": "闹钟唤醒事由备忘。"},
                        "auto_resleep": {"type": ["boolean", "null"], "description": "闹钟办完后是否继续睡，默认 true。"},
                        "alarm_id": {"type": ["string", "null"], "description": "指定/取消闹钟 ID；cancel_alarm 不传则清空全部。"},
                        "add_senders": {"type": "array", "items": {"type": "string"}},
                        "remove_senders": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["action"],
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "profile.query",
                "查询某人的用户画像。",
                {"type": "object", "properties": {"subject": {"type": "string"}}, "required": ["subject"]},
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "profile.update",
                "更新某人的用户画像。",
                {
                    "type": "object",
                    "properties": {"subject": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["subject", "content"],
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "list_actions",
                "所有外部交互的唯一入口：先调用本工具取得指定模块当前可用的动作契约，再把动作加入本轮工具列表。任何要送达外部模块的文本、媒体、文件或操作都必须继续调用具体动作；直接输出回复正文不会送达任何会话。若本轮不需要对外说话或执行动作，可以直接结束并保持沉默，不要为了使用动作而强行接话。",
                {
                    "type": "object",
                    "properties": {"module": {"type": "string"}},
                    "required": ["module"],
                },
                {"type": "object"},
                "public",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "create_tool",
                "创建一个临时自建工具：描述用途，由代码生成器生成代码与契约，注册后可直接调用。"
                "若工具需要生成文件，代码应把产物写入当前目录下的 artifacts/（例如 open('artifacts/result.pdf','wb')）；"
                "执行后系统会把 artifacts/ 中的文件登记为文件句柄，并在结果 artifacts 中返回。",
                {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string", "description": "工具用途描述。"},
                        "expire_at": {"type": ["number", "null"], "description": "可选过期时间戳。"},
                    },
                    "required": ["description"],
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "exec_code",
                "执行一段一次性 Python 代码，不注册成持久工具，返回执行结果。"
                "可导入 os/pathlib/shutil 等标准库；文件写入仅限当前工作目录，"
                "读取仅限工作目录、file_store 和已安装库；禁止 ctypes、注册表访问、创建子进程。"
                "代码可定义 run(params) 或设置 result。产物写入当前目录下的 artifacts/，"
                "执行后会自动登记为文件句柄并在结果 artifacts 中返回。"
                "Word 格式化/转换优先使用 file.format_docx、file.convert。",
                {
                    "type": "object",
                    "properties": {"code": {"type": "string", "description": "要执行的 Python 代码。"}},
                    "required": ["code"],
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "list_my_tools",
                "列出当前人格自己已注册的自建工具。",
                {
                    "type": "object",
                    "properties": {"status": {"type": "string", "enum": ["active", "retired"]}},
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        add(
            ToolSpec(
                "retire_tool",
                "停用并清理一个自建工具。",
                {
                    "type": "object",
                    "properties": {"tool_id": {"type": "string", "description": "要停用的工具 ID。"}},
                    "required": ["tool_id"],
                },
                {"type": "object"},
                "user",
                "internal",
                None,
            )
        )
        session_specs: dict[str, tuple[str, dict[str, Any], list[str]]] = {
            "session.create": (
                "创建长会话。需要跨多轮持续推进、后续还要交付或跟进、用户要求记住并继续处理某事，"
                "或当前任务明显不是单轮问答时，应先调用本动作；普通一问一答不要创建。"
                "kind=long_task 用于有明确目标、需要多轮完成的持续任务；"
                "kind=continuous_watch 用于持续关注某个对象或话题；"
                "kind=open_collab 用于多人协作。创建后调用 session.activate 把长会话上下文注入本轮。",
                {
                    "kind": {
                        "type": "string",
                        "enum": ["long_task", "continuous_watch", "open_collab"],
                        "description": "long_task 长任务、continuous_watch 持续关注、open_collab 多人协作。",
                    },
                    "title": {"type": "string", "description": "会话标题，便于后续识别。"},
                    "scene": {"type": "string", "description": "创建场景，如 qq:private:123。"},
                    "scene_type": {"type": "string", "description": "private 或 public。"},
                },
                ["title"],
            ),
            "session.activate": (
                "激活一个长会话，把完整上下文注入本轮。",
                {
                    "session_id": {"type": "string", "description": "要激活的长会话 ID。"},
                    "force_cross_scene": {"type": "boolean", "description": "私人会话跨到公开场景时必须显式置 true。"},
                },
                ["session_id"],
            ),
            "session.deactivate": (
                "退出当前激活的长会话。",
                {"session_id": {"type": "string", "description": "要退出的长会话 ID。"}},
                ["session_id"],
            ),
            "session.add_participant": (
                "给长会话增加参与人账号。",
                {
                    "session_id": {"type": "string", "description": "长会话 ID。"},
                    "account": {"type": "string", "description": "参与人账号，如 qq:123。"},
                },
                ["session_id", "account"],
            ),
            "session.get_messages": (
                "读取长会话关联的原始消息回溯。",
                {"session_id": {"type": "string", "description": "长会话 ID。"}},
                ["session_id"],
            ),
            "session.update_context": (
                "更新长会话的持续上下文或任务状态。",
                {
                    "session_id": {"type": "string", "description": "长会话 ID。"},
                    "context": {"type": "object", "description": "新的持续上下文对象。"},
                    "state": {"type": "object", "description": "新的任务状态对象。"},
                },
                ["session_id"],
            ),
            "session.list": (
                "列出当前说话人可见的长会话。",
                {},
                [],
            ),
            "session.view": (
                "查看某个长会话的详情。",
                {"session_id": {"type": "string", "description": "长会话 ID。"}},
                ["session_id"],
            ),
            "session.export": (
                "导出长会话全文。",
                {"session_id": {"type": "string", "description": "长会话 ID。"}},
                ["session_id"],
            ),
        }
        for action, (description, properties, required) in session_specs.items():
            add(
                ToolSpec(
                    action,
                    description,
                    {"type": "object", "properties": properties, "required": required},
                    {"type": "object"},
                    "user",
                    "internal",
                    None,
                )
            )
        return specs

    async def _refine_query(self, text: str) -> str:
        response = await self.llm.chat(
            [
                {"role": "system", "content": "把用户问题提炼为不超过 20 字的搜索关键词，只输出关键词。"},
                {"role": "user", "content": text},
            ],
            temperature=0.0,
            max_tokens=64,
            scene="external_message",
        )
        return response.content.strip()

    async def _discover_external(self) -> dict[str, ToolSpec]:
        if time.time() - self._external_at < 10.0 and self._external:
            return self._external
        discovered: dict[str, ToolSpec] = {}
        try:
            modules = await self.client.list_modules(timeout=10.0)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("发现外部模块失败: %s", exc)
            return self._external
        for module in modules:
            name = module.get("module_name")
            if not name or name in ("bot", "hub"):
                continue
            try:
                actions = await self.client.list_actions(name, timeout=10.0)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("查询模块 %s 动作失败: %s", name, exc)
                continue
            for contract in actions:
                action_name = contract.get("action_name")
                if not isinstance(action_name, str) or action_name in discovered or action_name in self._internal:
                    continue
                discovered[action_name] = ToolSpec(
                    action_name,
                    str(contract.get("description", "")),
                    dict(contract.get("params") or {}),
                    contract.get("returns"),
                    str(contract.get("permission", "user")),
                    name,
                )
        self._external = discovered
        self._external_at = time.time()
        return discovered

    def tool_schema(self, specs: list[ToolSpec]) -> list[dict[str, Any]]:
        """生成完整 OpenAI Function Schema；任何裸工具在这里补齐或被拒绝。"""

        import copy

        schema: list[dict[str, Any]] = []
        for spec in specs:
            name = sanitize_tool_name(spec.wire_name)
            if not name or not re.match(r"^[a-zA-Z0-9_-]+$", name):
                raise AssemblerError(f"工具名非法，拒绝注入: {spec.name!r}")
            description = _scrub_identity_words(str(spec.description or "").strip())
            if len(description) < 6:
                description = f"{spec.name} 工具：用于处理与 {spec.name} 相关的操作。"
            # 对模型隐藏内部身份参数：persona_id 与当前人格默认 self_id 一律由组装层代填。
            params = _strip_identity_from_params(spec.params) if isinstance(spec.params, dict) else {}
            params["type"] = "object"
            properties = params.get("properties")
            if not isinstance(properties, dict):
                properties = {}
            normalized: dict[str, Any] = {}
            for key, value in properties.items():
                if str(key) in ("persona_id", "self_id"):
                    continue
                item = copy.deepcopy(value) if isinstance(value, dict) else {}
                if not item.get("type"):
                    item["type"] = "string"
                item["description"] = _scrub_identity_words(item.get("description", ""))
                if len(str(item.get("description", "")).strip()) < 2:
                    item["description"] = f"{key} 参数的取值说明。"
                normalized[str(key)] = item
            params["properties"] = normalized
            if not isinstance(params.get("required"), list):
                params.pop("required", None)
            else:
                params["required"] = [
                    item for item in params["required"] if str(item) in normalized
                ]
                if not params["required"]:
                    params.pop("required", None)
            schema.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": description,
                        "parameters": params,
                    },
                }
            )
        return schema

    # ------------------------------------------------------------------
    # 上下文组装
    # ------------------------------------------------------------------

    def _active_sessions_text(self, active_titles: list[dict[str, Any]]) -> str:
        lines = ["[活跃长会话标题]（可调用 session.activate 激活）"]
        if not active_titles:
            lines.append("（暂无活跃长会话）")
        for item in active_titles:
            lines.append(
                f"- {sanitize_external_text(str(item.get('title', '')))}"
                f"（{item['session_id']}，{item['kind']}，{item['scene_type']}）"
            )
        return "\n".join(lines)

    def _activated_session_text(self, activated: dict[str, Any] | None) -> str:
        if activated is None:
            return ""
        context = activated.get("context") or {}
        return sanitize_external_text(
            "[来源：激活长会话上下文]\n"
            f"标题：{activated.get('title')}\n"
            f"摘要：{context.get('summary', '')}\n"
            f"最近：{json.dumps(context.get('recent', []), ensure_ascii=False)}\n"
            f"状态：{json.dumps(activated.get('state', {}), ensure_ascii=False)}"
        )

    async def _compress_session_if_needed(self, activated: dict[str, Any]) -> dict[str, Any]:
        session_id = str(activated.get("session_id") or "")
        context = activated.get("context") or {}
        summary = str(context.get("summary") or "")
        recent = list(context.get("recent") or [])
        context_tokens = self._estimate_tokens(summary, json.dumps(recent, ensure_ascii=False))
        if context_tokens / max(1, self.budget_tokens) <= self.session_compress_threshold:
            return activated
        if summary == "" and not recent:
            return activated
        keep = self.session_compress_keep_recent
        if len(recent) > keep:
            older = recent[:-keep]
            tail = recent[-keep:]
        else:
            older = recent
            tail = recent
        payload = {"summary": summary, "recent": older}
        try:
            new_summary = await self._chat_and_record(
                [
                    {
                        "role": "system",
                        "content": (
                            "你在压缩长会话上下文。把旧摘要和较早的对话整理成新的摘要，"
                            "保留目标、进展、决定、待办和未解决的问题。只输出摘要正文。"
                        ),
                    },
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                "session_compress",
            )
            if not new_summary.strip():
                raise AssemblerError("长会话压缩返回空摘要")
            new_context = {"summary": new_summary.strip(), "recent": tail}
            await self.sessions.update_context(session_id, new_context, activated.get("state"))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("长会话上下文压缩失败: %s", exc)
            return activated
        updated = dict(activated)
        updated["context"] = new_context
        LOGGER.info(
            "长会话上下文已压缩: session=%s summary_chars=%s recent=%s",
            session_id,
            len(new_context["summary"]),
            len(tail),
        )
        return updated

    # ------------------------------------------------------------------
    # 身份隐藏、主体名称与时间线辅助
    # ------------------------------------------------------------------

    def _persona_name(self, persona_id: str) -> str:
        cache = getattr(self, "_persona_name_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._persona_name_cache = cache
        if persona_id in cache:
            return cache[persona_id]
        name = ""
        persona = getattr(self, "persona", None)
        if persona is not None:
            config: dict[str, Any] = {}
            try:
                config = persona.persona_config(persona_id)
            except Exception:  # noqa: BLE001
                try:
                    config = persona.load_config(persona_id)
                except Exception:  # noqa: BLE001
                    config = {}
            if isinstance(config, dict):
                for key in ("display_name", "name"):
                    candidate = config.get(key)
                    if isinstance(candidate, str) and candidate.strip() and candidate.strip() != persona_id:
                        name = candidate.strip()
                        break
            if not name:
                try:
                    files = persona.read_files(persona_id)
                    identity = str(files.get("identity.md", ""))
                    match = re.search(r"名字\s*[：:]\s*([^\n\r]+)", identity)
                    if match:
                        candidate = match.group(1).strip().strip("#*` ")
                        if candidate and candidate != persona_id:
                            name = candidate
                except Exception:  # noqa: BLE001
                    pass
        if not name:
            name = "当前人格"
        cache[persona_id] = name
        return name

    def _self_accounts(self, persona_id: str) -> set[str]:
        accounts: set[str] = set()
        persona = getattr(self, "persona", None)
        raw: dict[str, Any] = {}
        if persona is not None:
            try:
                raw = persona.accounts(persona_id)
            except Exception:  # noqa: BLE001
                raw = {}
        if isinstance(raw, dict):
            for platform, value in raw.items():
                if isinstance(value, str) and value.strip():
                    accounts.add(f"{platform}:{value.strip()}")
                elif isinstance(value, (list, tuple)):
                    for item in value:
                        if isinstance(item, str) and item.strip():
                            accounts.add(f"{platform}:{item.strip()}")
                        elif isinstance(item, dict) and item.get("ref"):
                            accounts.add(f"{item.get('platform') or platform}:{item['ref']}")
        return accounts

    @staticmethod
    def _is_self_subject(subject: Any, persona_id: str, self_accounts: set[str]) -> bool:
        if not isinstance(subject, str) or not subject:
            return False
        if subject in (persona_id, f"bot:{persona_id}", f"persona:{persona_id}", "self", "bot:self"):
            return True
        return subject in self_accounts

    def _conceal_persona_id(self, text: Any, persona_id: str, persona_name: str) -> str:
        value = "" if text is None else str(text)
        if not persona_id or not value:
            return value
        replacement = f"我（{persona_name}）"
        escaped = re.escape(persona_id)
        value = re.sub(rf"bot:{escaped}(?![A-Za-z0-9_])", replacement, value)
        value = re.sub(rf"persona:{escaped}(?![A-Za-z0-9_])", replacement, value)
        value = re.sub(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", replacement, value)
        return value

    def _sanitize_result_for_prompt(self, value: Any, persona_id: str, persona_name: str) -> Any:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, item in value.items():
                if str(key) in ("persona_id", "personaId"):
                    continue
                result[key] = self._sanitize_result_for_prompt(item, persona_id, persona_name)
            return result
        if isinstance(value, list):
            return [self._sanitize_result_for_prompt(item, persona_id, persona_name) for item in value]
        if isinstance(value, str):
            return sanitize_external_text(self._conceal_persona_id(value, persona_id, persona_name))
        return value

    def _display_subject(
        self,
        subject: Any,
        persona_id: str,
        persona_name: str,
        names: dict[str, str],
        self_accounts: set[str],
    ) -> str:
        value = "" if subject is None else str(subject)
        if not value:
            return "无特定对象"
        if value in (persona_id, f"bot:{persona_id}", f"persona:{persona_id}", "self", "bot:self"):
            return f"我（{persona_name}）"
        if value in self_accounts:
            return f"我（{persona_name}）({value})"
        name = names.get(value)
        if name:
            safe_name = sanitize_external_text(self._conceal_persona_id(name, persona_id, persona_name))
            return f"{safe_name}({value})"
        return sanitize_external_text(self._conceal_persona_id(value, persona_id, persona_name))

    async def _resolve_names(
        self,
        accounts: list[str] | set[str],
        names: dict[str, str],
        persona_id: str,
        self_accounts: set[str],
    ) -> None:
        cache = getattr(self, "_name_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._name_cache = cache
        client = getattr(self, "client", None)
        for account in sorted({str(item) for item in accounts if isinstance(item, str) and ":" in item}):
            if account in names and names[account]:
                continue
            if self._is_self_subject(account, persona_id, self_accounts):
                continue
            if account in cache:
                if cache[account]:
                    names[account] = cache[account]
                continue
            platform, ref = account.split(":", 1)
            if platform in ("bot", "persona") or client is None:
                continue
            try:
                result = await client.call_action(
                    "data", "data.query_user", {"platform": platform, "ref": ref}, timeout=3.0
                )
            except Exception:  # noqa: BLE001
                continue
            name = ""
            if isinstance(result, dict):
                user = result.get("user")
                if isinstance(user, dict) and isinstance(user.get("name"), str):
                    name = user["name"].strip()
                linked = result.get("linked_accounts")
                if isinstance(linked, list):
                    for item in linked:
                        if not isinstance(item, dict) or not item.get("account"):
                            continue
                        linked_account = str(item["account"])
                        linked_name = item.get("name")
                        if isinstance(linked_name, str) and linked_name.strip():
                            cache[linked_account] = linked_name.strip()
                            if linked_account != account and linked_account not in names:
                                names[linked_account] = linked_name.strip()
            cache[account] = name
            if name:
                names[account] = name
        self._name_cache = cache

    @staticmethod
    def _extract_named_accounts(text: Any, persona_id: str, self_accounts: set[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        if not isinstance(text, str) or not text:
            return found
        for match in _ACCOUNT_NAMED_RE.finditer(text):
            account = match.group("acct")
            if Assembler._is_self_subject(account, persona_id, self_accounts):
                continue
            name = match.group("name").strip()
            if name:
                found[account] = name
            else:
                found.setdefault(account, "")
        for match in _BARE_ACCOUNT_RE.finditer(text):
            account = match.group("acct")
            if Assembler._is_self_subject(account, persona_id, self_accounts):
                continue
            found.setdefault(account, "")
        return found

    def _segment_accounts(self, trigger: dict[str, Any]) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        platform = str(trigger.get("platform") or "qq")
        seen: set[str] = set()
        for segment in trigger.get("segments") or []:
            if not isinstance(segment, dict):
                continue
            seg_type = segment.get("type")
            if seg_type not in ("mention", "at", "quote"):
                continue
            candidates: list[Any] = []
            for key in ("user", "target_user", "quote_user", "sender", "target"):
                value = segment.get(key)
                if isinstance(value, dict):
                    candidates.append(value)
            if seg_type in ("mention", "at"):
                target = segment.get("target")
                if isinstance(target, str) and target:
                    candidates.append({"ref": target})
            for target in candidates:
                if not isinstance(target, dict):
                    continue
                ref = str(target.get("ref") or target.get("account") or target.get("id") or "")
                if not ref or ref == "all":
                    continue
                account = ref if ":" in ref else f"{target.get('platform') or platform}:{ref}"
                name = str(target.get("name") or "")
                if not name and seg_type in ("mention", "at"):
                    name = str(segment.get("display_name") or "")
                if account not in seen:
                    seen.add(account)
                    result.append((account, name))
        return result

    def _build_roster(
        self,
        persona_id: str,
        trigger: dict[str, Any],
        timeline: list[dict[str, Any]],
        text: str,
        speaker: str,
        speaker_name: str = "",
    ) -> dict[str, str]:
        persona_name = self._persona_name(persona_id)
        self_accounts = self._self_accounts(persona_id)
        roster: dict[str, str] = {"self": f"我（{persona_name}）"}

        def add(account: Any, name: Any) -> None:
            if not isinstance(account, str) or ":" not in account:
                return
            if self._is_self_subject(account, persona_id, self_accounts):
                return
            safe_name = sanitize_external_text(
                self._conceal_persona_id(name, persona_id, persona_name)
            ).strip() if name else ""
            if safe_name:
                roster[account] = safe_name
            elif account not in roster:
                roster[account] = account

        sender = trigger.get("sender") if isinstance(trigger, dict) else None
        if isinstance(sender, dict):
            platform = str(sender.get("platform") or trigger.get("platform") or "qq")
            ref = str(sender.get("ref") or "")
            if ref:
                add(f"{platform}:{ref}", speaker_name or sender.get("name") or "")
        add(speaker, speaker_name)
        for account, name in self._segment_accounts(trigger if isinstance(trigger, dict) else {}):
            add(account, name)
        for item in timeline or []:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == "message":
                add(item.get("sender"), item.get("sender_name") or "")
        chunks = [text]
        chunks.extend(
            str(item.get("plain_text") or "")
            for item in timeline or []
            if isinstance(item, dict) and item.get("kind") == "message"
        )
        for chunk in chunks:
            for account, name in self._extract_named_accounts(chunk, persona_id, self_accounts).items():
                add(account, name)
        return roster

    def _collect_involved_subjects(
        self,
        persona_id: str,
        trigger: dict[str, Any],
        timeline: list[dict[str, Any]],
        text: str,
        speaker: str,
    ) -> list[str]:
        self_accounts = self._self_accounts(persona_id)
        ordered: list[str] = []

        def add(account: Any) -> None:
            if not isinstance(account, str) or ":" not in account or account in ordered:
                return
            if self._is_self_subject(account, persona_id, self_accounts):
                return
            platform, _ = account.split(":", 1)
            if platform in ("bot", "persona"):
                return
            ordered.append(account)

        sender = trigger.get("sender") if isinstance(trigger, dict) else None
        if isinstance(sender, dict):
            platform = str(sender.get("platform") or trigger.get("platform") or "qq")
            if sender.get("ref") and sender.get("kind") not in ("persona", "event_source"):
                add(f"{platform}:{sender.get('ref')}")
        add(speaker)
        for account, _ in self._segment_accounts(trigger if isinstance(trigger, dict) else {}):
            add(account)
        for item in timeline or []:
            if not isinstance(item, dict) or item.get("kind") != "message":
                continue
            if item.get("sender_kind") not in ("persona", "event_source"):
                add(item.get("sender"))
        chunks = [text]
        chunks.extend(
            str(item.get("plain_text") or "")
            for item in timeline or []
            if isinstance(item, dict) and item.get("kind") == "message"
        )
        for chunk in chunks:
            for account in self._extract_named_accounts(chunk, persona_id, self_accounts):
                add(account)
        return ordered

    def _format_relations(
        self,
        context: dict[str, Any],
        *,
        persona_id: str = "",
        persona_name: str = "当前人格",
        names: dict[str, str] | None = None,
        now: float | None = None,
        self_accounts: set[str] | None = None,
    ) -> str:
        names = names or {}
        now = time.time() if now is None else now
        self_accounts = self_accounts or set()
        relations = context.get("relations") or []
        attitudes = context.get("attitudes") or []
        lines = ["[来源：关系与态度]"]
        if not relations and not attitudes:
            lines.append("（暂无）")
        for item in relations:
            kind = sanitize_external_text(str(item.get("kind") or ""))
            from_subject = str(item.get("from_subject") or "")
            to_subject = str(item.get("to_subject") or "")
            from_display = self._display_subject(from_subject, persona_id, persona_name, names, self_accounts)
            to_display = self._display_subject(to_subject, persona_id, persona_name, names, self_accounts)
            from_role = sanitize_external_text(
                self._conceal_persona_id(str(item.get("from_role") or kind), persona_id, persona_name)
            )
            to_role = sanitize_external_text(
                self._conceal_persona_id(str(item.get("to_role") or kind), persona_id, persona_name)
            )
            ts = _parse_time(item.get("ts"))
            time_part = ""
            if ts is not None:
                time_part = f" | 更新于 {_abs_time(ts)} ({_relative_time(ts, now)})"
            lines.append(
                f"• {from_display} 与 {to_display} 是【{kind}】关系"
                f"（其中 {from_display} 是【{from_role}】，{to_display} 是【{to_role}】"
                f" | 强度:{item.get('weight', 1.0)}{time_part}）"
            )
        for item in attitudes:
            subject = str(item.get("subject") or "")
            subject_display = self._display_subject(subject, persona_id, persona_name, names, self_accounts)
            attitude = sanitize_external_text(
                self._conceal_persona_id(str(item.get("attitude") or ""), persona_id, persona_name)
            )
            ts = _parse_time(item.get("ts"))
            time_part = ""
            if ts is not None:
                time_part = f" | 更新于 {_abs_time(ts)} ({_relative_time(ts, now)})"
            lines.append(
                f"• 对 {subject_display} 持【{attitude}】态度"
                f"（强度:{item.get('weight', 1.0)}{time_part}）"
            )
        return "\n".join(lines)

    def _format_memories(
        self,
        facts: list[dict[str, Any]],
        *,
        persona_id: str = "",
        persona_name: str = "当前人格",
        speaker: str = "",
        names: dict[str, str] | None = None,
        now: float | None = None,
        self_accounts: set[str] | None = None,
    ) -> str:
        names = names or {}
        now = time.time() if now is None else now
        self_accounts = self_accounts or set()
        lines = ["[来源：记忆条目]"]
        speaker_display = (
            self._display_subject(speaker, persona_id, persona_name, names, self_accounts)
            if speaker
            else "当前说话人"
        )
        groups: list[tuple[str, list[dict[str, Any]]]] = [
            (f"【关于我（{persona_name}）的记忆】", []),
            (f"【关于当前对话者 {speaker_display} 的记忆（当前说话人）】", []),
            ("【关于其他在场人或第三方的记忆】", []),
        ]
        for fact in sort_facts_chronologically(list(facts or [])):
            if not isinstance(fact, dict):
                continue
            raw_subjects = fact.get("subject")
            if isinstance(raw_subjects, str):
                subjects = [raw_subjects]
            elif isinstance(raw_subjects, list):
                subjects = [str(item) for item in raw_subjects if item]
            else:
                subjects = []
            if any(self._is_self_subject(item, persona_id, self_accounts) for item in subjects):
                groups[0][1].append(fact)
            elif speaker and any(item == speaker for item in subjects):
                groups[1][1].append(fact)
            else:
                groups[2][1].append(fact)
        for header, group in groups:
            lines.append(header)
            if not group:
                lines.append("（暂无）")
                continue
            for fact in group:
                raw_subjects = fact.get("subject")
                if isinstance(raw_subjects, str):
                    subjects = [raw_subjects]
                elif isinstance(raw_subjects, list):
                    subjects = [str(item) for item in raw_subjects if item]
                else:
                    subjects = []
                subject_texts = [
                    self._display_subject(item, persona_id, persona_name, names, self_accounts)
                    for item in subjects
                ] or ["无特定对象"]
                topic_raw = fact.get("topic")
                topic = (
                    sanitize_external_text(self._conceal_persona_id(str(topic_raw), persona_id, persona_name))
                    if topic_raw
                    else "无"
                )
                event_ts = _parse_time(fact.get("event_time"))
                if event_ts is None:
                    event_ts = _parse_time(fact.get("timestamp")) or now
                record_ts = _parse_time(fact.get("timestamp")) or event_ts
                content = sanitize_external_text(
                    self._conceal_persona_id(str(fact.get("content") or ""), persona_id, persona_name)
                )
                lines.append(
                    f"- [发生于 {_abs_time(event_ts)} ({_relative_time(event_ts, now)})"
                    f" | 记录于 {_abs_time(record_ts)}]"
                    f" [涉及对象: {'、'.join(subject_texts)} | 主题: {topic}] {content}"
                )
        return "\n".join(lines)

    def _format_observation(self, *, now: float | None = None) -> str:
        now = time.time() if now is None else now
        lines = ["[来源：观察背景]"]
        if not self.observation_buffer:
            lines.append("（暂无）")
        for event in self.observation_buffer[-5:]:
            stamp = ""
            if isinstance(event, dict):
                ts = _parse_time(event.get("ts") if event.get("ts") is not None else event.get("timestamp"))
                if ts is not None:
                    stamp = f"[观察于 {_abs_time(ts)} ({_relative_time(ts, now)})] "
            raw = sanitize_external_text(json.dumps(event, ensure_ascii=False))
            lines.append(f"- {stamp}{raw}")
        return "\n".join(lines)

    @staticmethod
    def _normalize_recent_item(item: dict[str, Any]) -> dict[str, Any]:
        ts = _parse_time(item.get("ts") if item.get("ts") is not None else item.get("timestamp"))
        sender_raw = item.get("sender")
        if isinstance(sender_raw, dict):
            platform = str(sender_raw.get("platform") or item.get("platform") or "")
            ref = str(sender_raw.get("ref") or "")
            account = f"{platform}:{ref}" if platform and ref else str(sender_raw.get("account") or "")
            sender_name = str(sender_raw.get("name") or item.get("sender_name") or "")
            sender_kind = str(sender_raw.get("kind") or item.get("sender_kind") or "user")
        else:
            account = str(sender_raw or item.get("sender_account") or item.get("sender_id") or "")
            sender_name = str(item.get("sender_name") or "")
            sender_kind = str(item.get("sender_kind") or "user")
        receiver_raw = item.get("receiver")
        if isinstance(receiver_raw, dict):
            platform = str(receiver_raw.get("platform") or item.get("platform") or "")
            ref = str(receiver_raw.get("ref") or "")
            receiver = f"{platform}:{ref}" if platform and ref else str(receiver_raw.get("account") or "")
            receiver_name = str(receiver_raw.get("name") or item.get("receiver_name") or "")
            receiver_kind = str(receiver_raw.get("kind") or item.get("receiver_kind") or "")
        else:
            receiver = str(receiver_raw or item.get("receiver_account") or "")
            receiver_name = str(item.get("receiver_name") or "")
            receiver_kind = str(item.get("receiver_kind") or "")
        text = item.get("plain_text")
        if not isinstance(text, str):
            text = str(item.get("text") or item.get("content") or "")
        return {
            "kind": "message",
            "ts": ts,
            "sender": account,
            "sender_name": sender_name,
            "sender_kind": sender_kind,
            "receiver": receiver,
            "receiver_name": receiver_name,
            "receiver_kind": receiver_kind,
            "plain_text": text,
            "message_id": str(item.get("message_id") or ""),
            "record_id": str(item.get("record_id") or ""),
        }

    async def _recent_messages_for(self, platform: str, session_id: str) -> list[dict[str, Any]]:
        try:
            result = await self.client.call_action(
                "data",
                "data.query",
                {
                    "type": "message",
                    "platform": platform,
                    "session": session_id,
                    "limit": 20,
                },
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001
            return []
        items = (result or {}).get("items") or []
        normalized = [
            self._normalize_recent_item(item) for item in items if isinstance(item, dict)
        ]
        if not normalized:
            return []
        if all(item.get("ts") is not None for item in normalized):
            normalized.sort(key=lambda item: float(item.get("ts") or 0.0))
        else:
            normalized.reverse()
        return normalized

    async def _recent_messages(self, payload: MessagePayload) -> list[dict[str, Any]]:
        return await self._recent_messages_for(payload.platform, payload.session_id)

    async def _action_payload_map(self) -> dict[str, dict[str, Any]]:
        try:
            result = await self.client.call_action(
                "data",
                "data.query",
                {"type": "packet", "ptype": "action", "from_module": "bot", "limit": 80},
                timeout=8.0,
            )
        except Exception:  # noqa: BLE001
            return {}
        mapping: dict[str, dict[str, Any]] = {}
        for item in (result or {}).get("items") or []:
            if not isinstance(item, dict):
                continue
            packet = item.get("packet")
            if not isinstance(packet, dict):
                continue
            payload = packet.get("payload")
            if not isinstance(payload, dict):
                continue
            inner = payload.get("payload")
            if not isinstance(inner, dict):
                inner = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            record_id = str(item.get("record_id") or "")
            call_id = str(payload.get("call_id") or "")
            if record_id:
                mapping[record_id] = inner
            if call_id:
                mapping[f"call:{call_id}"] = inner
        return mapping

    @staticmethod
    def _action_related(args: dict[str, Any], assoc: set[str]) -> bool:
        routing = {"persona_id", "channel_ref", "self_id", "session_id", "scene", "channel"}
        found_routing = False
        for key, value in args.items():
            if str(key) in routing:
                found_routing = True
                if str(value) in assoc:
                    return True
        return not found_routing

    @staticmethod
    def _summarize_action_args(args: dict[str, Any]) -> str:
        if not isinstance(args, dict):
            return ""
        filtered = {key: value for key, value in args.items() if str(key) != "persona_id"}
        if not filtered:
            return ""
        try:
            text = json.dumps(filtered, ensure_ascii=False, separators=(",", ":"))
        except Exception:  # noqa: BLE001
            text = str(filtered)
        text = sanitize_external_text(text)
        return text if len(text) <= 240 else text[:237] + "..."

    async def _recent_actions_for(
        self,
        platform: str,
        scene: str,
        session_id: str,
        persona_id: str,
        self_accounts: set[str],
    ) -> list[dict[str, Any]]:
        try:
            result = await self.client.call_action(
                "data",
                "data.query",
                {"type": "action", "caller": "bot", "kind": "request", "limit": 30},
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001
            return []
        items = (result or {}).get("items") or []
        payload_map = await self._action_payload_map() if items else {}
        scene_ref = f"{platform}:{scene}" if ":" not in str(scene) else str(scene)
        assoc = {str(session_id), str(scene), scene_ref, f"{platform}:{session_id}", str(persona_id)}
        assoc.update(self_accounts)
        assoc.discard("")
        actions: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            caller = item.get("caller")
            kind = item.get("kind")
            if caller is not None and str(caller) != "bot":
                continue
            if kind is not None and str(kind) != "request":
                continue
            target = str(
                item.get("callee")
                or item.get("target_module")
                or item.get("to_module")
                or ""
            )
            action_name = str(item.get("action_name") or "")
            if target in ("data", "file", "log", "hub", "bot"):
                continue
            if not target and action_name.split(".", 1)[0] in ("data", "file", "log"):
                continue
            args: Any = None
            for key in ("payload", "params", "arguments"):
                if isinstance(item.get(key), dict):
                    args = item.get(key)
                    break
            if not isinstance(args, dict):
                record_id = str(item.get("record_id") or "")
                call_id = str(item.get("call_id") or "")
                args = payload_map.get(record_id) or payload_map.get(f"call:{call_id}")
            if isinstance(args, dict) and args and not self._action_related(args, assoc):
                continue
            ts = _parse_time(
                item.get("ts") if item.get("ts") is not None else item.get("timestamp")
            )
            actions.append(
                {
                    "kind": "action",
                    "ts": ts,
                    "callee": target,
                    "action_name": action_name,
                    "args_summary": self._summarize_action_args(args if isinstance(args, dict) else {}),
                    "record_id": str(item.get("record_id") or ""),
                    "call_id": str(item.get("call_id") or ""),
                }
            )
        return actions

    async def _collect_timeline(
        self,
        platform: str,
        scene: str,
        session_id: str,
        persona_id: str,
        speaker: str,
        recent_items: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        if recent_items is None:
            messages = await self._recent_messages_for(platform, session_id)
        else:
            messages = []
            for item in recent_items:
                if not isinstance(item, dict):
                    continue
                if item.get("kind") in ("message", "action"):
                    messages.append(dict(item))
                else:
                    messages.append(self._normalize_recent_item(item))
        self_accounts = self._self_accounts(persona_id)
        try:
            self_accounts.update(await self._persona_qq_accounts(persona_id))
        except Exception:  # noqa: BLE001
            pass
        actions = await self._recent_actions_for(
            platform, scene, session_id, persona_id, self_accounts
        )
        combined = messages + actions
        for item in combined:
            if item.get("ts") is None:
                item["ts"] = now
        combined.sort(key=lambda item: float(item.get("ts") or 0.0))
        return combined

    def _format_timeline(
        self,
        items: list[dict[str, Any]],
        *,
        persona_id: str,
        persona_name: str,
        names: dict[str, str],
        self_accounts: set[str],
        now: float,
    ) -> str:
        lines = ["[来源：客观记录]"]
        if not items:
            lines.append("（暂无）")
        for item in items:
            if not isinstance(item, dict):
                continue
            ts = _parse_time(item.get("ts"))
            if ts is None:
                ts = now
            stamp = f"{_abs_time(ts)} ({_relative_time(ts, now)})"
            if item.get("kind") == "action":
                target = sanitize_external_text(str(item.get("callee") or ""))
                action_name = sanitize_external_text(str(item.get("action_name") or ""))
                summary = sanitize_external_text(
                    self._conceal_persona_id(str(item.get("args_summary") or ""), persona_id, persona_name)
                )
                prefix = f"{target}." if target else ""
                lines.append(
                    f"[{stamp}] [我执行的动作 ({persona_name})] {prefix}{action_name}({summary})"
                )
                continue
            sender = str(item.get("sender") or "")
            sender_name = str(item.get("sender_name") or "")
            sender_kind = str(item.get("sender_kind") or "")
            text = sanitize_external_text(
                self._conceal_persona_id(str(item.get("plain_text") or ""), persona_id, persona_name)
            )
            is_self = (
                sender_kind == "persona"
                or self._is_self_subject(sender, persona_id, self_accounts)
            )
            if is_self:
                receiver = str(item.get("receiver") or "")
                receiver_name = str(item.get("receiver_name") or "")
                receiver_desc = ""
                if receiver:
                    safe_receiver = sanitize_external_text(
                        self._conceal_persona_id(receiver_name, persona_id, persona_name)
                    )
                    receiver_desc = f"{safe_receiver}({receiver})" if safe_receiver else receiver
                arrow = f" -> {receiver_desc}" if receiver_desc else ""
                lines.append(f"[{stamp}] [我（{persona_name}）]{arrow}: {text}")
                continue
            if sender_name:
                safe_name = sanitize_external_text(
                    self._conceal_persona_id(sender_name, persona_id, persona_name)
                )
                label = f"{safe_name} ({sender})" if sender else safe_name
            else:
                label = self._display_subject(sender, persona_id, persona_name, names, self_accounts)
                if sender and sender in label and f"({sender})" not in label:
                    label = f"{label} ({sender})"
            lines.append(f"[{stamp}] [他方: {label}] {text}")
        return "\n".join(lines)

    async def _speaker_aliases(self, speaker: str) -> list[str]:
        platform, separator, ref = speaker.partition(":")
        if not separator or not platform or not ref:
            return []
        try:
            result = await self.client.call_action(
                "data",
                "data.query_user",
                {"platform": platform, "ref": ref},
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001
            return []
        linked = result.get("linked_accounts") if isinstance(result, dict) else None
        aliases: list[str] = []
        for item in linked or []:
            if not isinstance(item, dict):
                continue
            account = str(item.get("account") or "")
            name = str(item.get("name") or "")
            if account:
                aliases.append(f"{account}({name})" if name else account)
        return aliases

    def _current_text(
        self,
        ctx: TurnContext,
        text: str,
        *,
        now: float | None = None,
        speaker_name: str = "",
        persona_name: str = "当前人格",
        speaker_aliases: list[str] | None = None,
    ) -> str:
        now = time.time() if now is None else now
        sender = ctx.payload.sender
        raw = ctx.payload.raw or {}
        safe_name = sanitize_external_text(
            self._conceal_persona_id(speaker_name or sender.name, ctx.persona_id, persona_name)
        )
        safe_text = sanitize_external_text(
            self._conceal_persona_id(text, ctx.persona_id, persona_name)
        )
        scene_kind = ctx.scene_kind
        alias_line = (
            f"[当前说话人同一人账号：{'、'.join(speaker_aliases)}]\n"
            if speaker_aliases
            else ""
        )
        return (
            "[来源：当前消息]\n"
            f"[当前触发时间：{_abs_time_seconds(now)}] [当前说话人：{safe_name} ({ctx.speaker})]"
            f" [场景：{ctx.session_ref} ({ctx.scene_type},{scene_kind})]\n"
            + alias_line
            + "[路由字段，只用于填写发送工具参数，禁止写进回复正文]\n"
            f"platform={ctx.payload.platform} scene={ctx.payload.scene} session_id={ctx.payload.session_id} "
            f"message_id={ctx.message_id}\n"
            f"sender={sender.platform}:{sender.ref} name={sender.name} kind={sender.kind}\n"
            f"self_id={raw.get('self_id', '')}\n"
            f"[正文]\n{safe_text}"
        )

    def _current_time_text(self, now: float) -> str:
        local = time.localtime(now)
        weekday = _WEEKDAYS[local.tm_wday]
        return f"[当前时间基准] 当前系统时间：{_abs_time_seconds(now)} ({weekday})"

    async def _build_tools(self, persona_id: str, speaker: str) -> tuple[list[ToolSpec], list[str]]:
        specs: list[ToolSpec] = []
        for name, spec in self._internal.items():
            if name == "list_actions":
                specs.append(spec)
                continue
            try:
                allowed = await self.whitelist.is_allowed(persona_id, name, speaker, self._lookup)
            except (WhitelistError, Exception) as exc:  # noqa: BLE001
                LOGGER.warning("读取白名单失败，工具 %s 按默认开放处理: %s", name, exc)
                allowed = True
            if allowed:
                specs.append(spec)
        for contract in self.selfbuilt.contracts_for(persona_id):
            try:
                allowed = await self.whitelist.is_allowed(
                    persona_id, contract["action_name"], speaker, self._lookup
                )
            except (WhitelistError, Exception) as exc:  # noqa: BLE001
                LOGGER.warning("读取自建工具白名单失败，按默认开放处理: %s", exc)
                allowed = True
            if allowed:
                specs.append(
                    ToolSpec(
                        contract["action_name"],
                        contract["description"],
                        contract["params"],
                        contract["returns"],
                        contract["permission"],
                        "selfbuilt",
                    )
                )
        external = await self._discover_external()
        # 外部工具不预注入：初始只给 list_actions，模型按模块名发现后再动态挂载。
        online_modules = sorted({spec.module for spec in external.values()})
        return specs, online_modules

    async def build_prompt_messages(
        self,
        persona_id: str,
        speaker: str,
        scene: str,
        scene_type: str,
        trigger: dict[str, Any],
        *,
        message_text: str,
        message_id: str,
        recent: list[dict[str, Any]] | None = None,
        timeline: list[dict[str, Any]] | None = None,
        allow_reply: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[ToolSpec]]:
        now = time.time()
        persona_name = self._persona_name(persona_id)
        self_accounts = self._self_accounts(persona_id)
        try:
            self_accounts.update(await self._persona_qq_accounts(persona_id))
        except Exception:  # noqa: BLE001
            pass
        trigger_payload = trigger if isinstance(trigger, dict) else {}
        platform = str(trigger_payload.get("platform") or "qq")
        session_id = str(trigger_payload.get("session_id") or "")
        scene_kind = str(trigger_payload.get("scene") or ("group" if scene_type == "public" else "private"))
        persona_prompt = self.persona.system_prompt(persona_id)
        core_facts = self.memory.core_facts(persona_id)
        core_lines = []
        for fact in core_facts:
            content = sanitize_external_text(
                self._conceal_persona_id(str(fact.get("content") or ""), persona_id, persona_name)
            )
            core_lines.append(f"- {content}")
        emotion = self.persona.emotion_state(persona_id)
        breakpoint1 = (
            persona_prompt
            + "\n\n[来源：核心记忆] [核心记忆]\n"
            + ("\n".join(core_lines) or "（无）")
            + "\n\n[来源：当前情绪状态]\n"
            + json.dumps(emotion, ensure_ascii=False)
        )

        specs, online_modules = await self._build_tools(persona_id, speaker)
        activated = None
        active_titles: list[dict[str, Any]] = []
        try:
            sessions = await self.sessions.list(persona_id, speaker)
            for item in sessions["items"]:
                if item["status"] == "activated":
                    activated = (await self.sessions.view(item["session_id"]))["detail"]
                elif item["status"] == "active":
                    active_titles.append(item)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("读取长会话失败: %s", exc)
        if activated is not None:
            activated = await self._compress_session_if_needed(activated)

        if timeline is None:
            timeline = await self._collect_timeline(
                platform, scene, session_id, persona_id, speaker, recent, now
            )
        timeline_items = list(timeline)
        involved_subjects = self._collect_involved_subjects(
            persona_id, trigger_payload, timeline_items, message_text, speaker
        )
        try:
            relation_context = await self.memory.context(persona_id, subjects=involved_subjects)
        except TypeError:
            relation_context = await self.memory.context(
                persona_id, involved_subjects[0] if involved_subjects else speaker
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("读取关系与态度失败: %s", exc)
            relation_context = {"relations": [], "attitudes": []}

        recall_context = "\n".join(
            [message_text or "当前对话"]
            + [
                str(item.get("plain_text", ""))
                for item in timeline_items
                if isinstance(item, dict) and item.get("kind") == "message" and item.get("plain_text")
            ][-6:]
        )
        memory_result = await self.memory.query(persona_id, context=recall_context, limit=15)
        facts = list(memory_result["facts"])
        seen_facts = {str(item.get("fact_id") or item.get("content")) for item in facts}
        extra_accounts = [account for account, _ in self._segment_accounts(trigger_payload)]
        for account in extra_accounts:
            if self._is_self_subject(account, persona_id, self_accounts):
                continue
            try:
                extra = await self.memory.query(persona_id, subject=account, limit=8)
            except Exception:  # noqa: BLE001
                continue
            for fact in extra.get("facts") or []:
                key = str(fact.get("fact_id") or fact.get("content"))
                if key not in seen_facts:
                    seen_facts.add(key)
                    facts.append(fact)
        facts = sort_facts_chronologically(facts)

        names: dict[str, str] = {}
        sender = trigger_payload.get("sender")
        if isinstance(sender, dict):
            sender_platform = str(sender.get("platform") or platform)
            sender_ref = str(sender.get("ref") or "")
            sender_account = f"{sender_platform}:{sender_ref}" if sender_ref else ""
            if sender_account and sender.get("name"):
                names[sender_account] = str(sender.get("name"))
        for item in timeline_items:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == "message":
                if item.get("sender") and item.get("sender_name"):
                    names.setdefault(str(item["sender"]), str(item["sender_name"]))
        for account, name in self._segment_accounts(trigger_payload):
            if name:
                names.setdefault(account, name)
        for account, name in self._extract_named_accounts(
            message_text, persona_id, self_accounts
        ).items():
            if name:
                names.setdefault(account, name)
        accounts_to_resolve: set[str] = {speaker}
        for fact in facts:
            raw_subjects = fact.get("subject")
            if isinstance(raw_subjects, list):
                accounts_to_resolve.update(str(item) for item in raw_subjects if item)
            elif isinstance(raw_subjects, str):
                accounts_to_resolve.add(raw_subjects)
        for item in relation_context.get("relations") or []:
            accounts_to_resolve.add(str(item.get("from_subject") or ""))
            accounts_to_resolve.add(str(item.get("to_subject") or ""))
        for item in relation_context.get("attitudes") or []:
            accounts_to_resolve.add(str(item.get("subject") or ""))
        await self._resolve_names(accounts_to_resolve, names, persona_id, self_accounts)

        speaker_name = names.get(speaker) or ""
        if not speaker_name and isinstance(sender, dict):
            sender_account = f"{sender.get('platform') or platform}:{sender.get('ref') or ''}"
            if sender_account == speaker:
                speaker_name = str(sender.get("name") or "")
        if not speaker_name:
            speaker_name = speaker
        speaker_aliases = await self._speaker_aliases(speaker)
        session_titles_text = (
            self._active_sessions_text(active_titles) if activated is None else ""
        )

        breakpoint2 = (
            "[在线外部模块]\n"
            + ("、".join(online_modules) or "（无）")
            + "\n\n"
            + self._format_relations(
                relation_context,
                persona_id=persona_id,
                persona_name=persona_name,
                names=names,
                now=now,
                self_accounts=self_accounts,
            )
            + "\n\n"
            + session_titles_text
        )
        observation_text = self._format_observation(now=now)
        current_ctx = TurnContext(
            persona_id,
            speaker,
            scene,
            scene_type,
            MessagePayload.model_validate(trigger),
            message_id,
        )
        tip_token = f"当前估算已用 {self._budget_percent(breakpoint1, breakpoint2, '')}%"
        while True:
            memory_text = self._format_memories(
                facts,
                persona_id=persona_id,
                persona_name=persona_name,
                speaker=speaker,
                names=names,
                now=now,
                self_accounts=self_accounts,
            )
            timeline_text = self._format_timeline(
                timeline_items,
                persona_id=persona_id,
                persona_name=persona_name,
                names=names,
                self_accounts=self_accounts,
                now=now,
            )
            current_text = self._current_text(
                current_ctx,
                message_text,
                now=now,
                speaker_name=speaker_name,
                persona_name=persona_name,
                speaker_aliases=speaker_aliases,
            )
            breakpoint3 = "\n\n".join(
                part
                for part in [
                    self._current_time_text(now),
                    memory_text,
                    observation_text,
                    timeline_text,
                    self._activated_session_text(activated),
                    current_text,
                    "[来源：关系与态度]（见前缀稳定区）",
                    f"[上下文长度提示] {tip_token}，剩余预算充足。",
                ]
                if part
            )
            if self._estimate_tokens(breakpoint1, breakpoint2, breakpoint3) <= self.budget_tokens:
                break
            if timeline_items:
                timeline_items.pop(0)
                continue
            if facts:
                facts.pop()
                continue
            break
        prefix_text = breakpoint1 + breakpoint2 + breakpoint3
        final_percent = self._budget_percent(prefix_text)
        breakpoint3 = re.sub(
            r"\[上下文长度提示\].*",
            f"[上下文长度提示] 当前估算已用 {final_percent}%，剩余预算 {max(0, 100 - final_percent)}%。",
            breakpoint3,
        )
        breakpoint1 = self._conceal_persona_id(breakpoint1, persona_id, persona_name)
        breakpoint2 = self._conceal_persona_id(breakpoint2, persona_id, persona_name)
        breakpoint3 = self._conceal_persona_id(breakpoint3, persona_id, persona_name)
        messages = [
            {"role": "system", "content": breakpoint1},
            {"role": "system", "content": breakpoint2},
            {"role": "user", "content": breakpoint3},
        ]
        if not allow_reply:
            specs = [spec for spec in specs if not self._is_reply_action(spec.name)]
        return messages, self.tool_schema(specs), specs

    def _estimate_tokens(self, *texts: str) -> int:
        return sum(len(text) for text in texts) // 4

    def _budget_percent(self, *texts: str) -> int:
        estimated = sum(len(text) for text in texts) // 4
        return max(1, min(100, int(estimated / self.budget_tokens * 100)))

    # ------------------------------------------------------------------
    # 工具执行
    # ------------------------------------------------------------------

    async def _persona_qq_accounts(self, persona_id: str) -> list[str]:
        accounts: list[str] = []
        try:
            result = await self.client.call_action(
                "data",
                "data.query_user",
                {"platform": "persona", "ref": persona_id},
                timeout=5.0,
            )
        except Exception:  # noqa: BLE001
            result = None
        linked = result.get("linked_accounts") if isinstance(result, dict) else None
        if isinstance(linked, list):
            accounts.extend(
                str(item.get("ref"))
                for item in linked
                if isinstance(item, dict) and item.get("platform") == "qq" and item.get("ref")
            )
        if not accounts:
            try:
                config_accounts = self.persona.accounts(persona_id)
            except Exception:  # noqa: BLE001
                config_accounts = {}
            qq_value = config_accounts.get("qq") if isinstance(config_accounts, dict) else None
            if isinstance(qq_value, str) and qq_value.strip():
                accounts.append(qq_value.strip())
            elif isinstance(qq_value, (list, tuple)):
                accounts.extend(
                    str(item).strip() for item in qq_value if isinstance(item, str) and item.strip()
                )
        return list(dict.fromkeys(accounts))

    async def _default_self_id(self, ctx: TurnContext, module: str) -> str:
        if module == "qq_sdk":
            accounts = await self._persona_qq_accounts(ctx.persona_id)
            if accounts:
                return accounts[0]
        else:
            try:
                config_accounts = self.persona.accounts(ctx.persona_id)
            except Exception:  # noqa: BLE001
                config_accounts = {}
            if isinstance(config_accounts, dict) and isinstance(config_accounts.get(module), str):
                value = config_accounts[module].strip()
                if value:
                    return value
        raw = ctx.payload.raw or {}
        return str(raw.get("self_id") or "")

    async def _execute_tool(
        self, spec: ToolSpec, args: dict[str, Any], ctx: TurnContext
    ) -> dict[str, Any] | None:
        if not ctx.allow_reply and self._is_reply_action(spec.name):
            return {
                "ok": False,
                "error_kind": "reply_gate_closed",
                "error_message": "本轮主动回复门阀未开启，不能发送回复",
            }
        # 内部身份参数由组装层统一补齐，对大模型隐藏且不信任模型传入值。
        call_args: dict[str, Any] = dict(args or {})
        call_args["persona_id"] = ctx.persona_id
        properties = spec.params.get("properties") if isinstance(spec.params, dict) else None
        if isinstance(properties, dict) and "scene" in properties and call_args.get("scene") not in ("group", "private"):
            call_args["scene"] = ctx.payload.scene
        needs_self = spec.module == "qq_sdk" or (isinstance(properties, dict) and "self_id" in properties)
        if needs_self:
            default_self = await self._default_self_id(ctx, spec.module)
            if default_self:
                call_args["self_id"] = default_self
            elif "self_id" not in call_args or not call_args.get("self_id"):
                call_args.pop("self_id", None)
        if spec.module == "selfbuilt":
            try:
                params = {key: value for key, value in call_args.items() if key != "persona_id"}
                return await self.selfbuilt.invoke_tool(ctx.persona_id, spec.name, params)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error_kind": "execution_failed", "error_message": f"{type(exc).__name__}: {exc}"}
        if spec.module == "internal":
            try:
                if spec.handler is not None:
                    return await spec.handler(call_args)
                return await self._internal_tool(spec.name, call_args, ctx)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error_kind": "execution_failed", "error_message": f"{type(exc).__name__}: {exc}"}
        try:
            return await self.client.call_action(
                spec.module,
                spec.name,
                call_args,
                timeout=600.0,
                wait_for_response=not spec.one_way,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error_kind": "execution_failed", "error_message": f"{type(exc).__name__}: {exc}"}

    async def _internal_tool(self, name: str, args: dict[str, Any], ctx: TurnContext) -> dict[str, Any]:
        if name == "list_actions":
            module = args.get("module")
            if not isinstance(module, str) or module == "":
                raise AssemblerError("list_actions 需要 module")
            actions = await self.client.list_actions(module)
            sanitized_actions: list[dict[str, Any]] = []
            for contract in actions or []:
                if not isinstance(contract, dict):
                    continue
                item = dict(contract)
                if isinstance(item.get("params"), dict):
                    item["params"] = _strip_identity_from_params(item["params"])
                item["description"] = _scrub_identity_words(item.get("description", ""))
                sanitized_actions.append(item)
            return {"ok": True, "actions": sanitized_actions}
        if name == "balance.query":
            return await self._balance_query()
        if name == "memory.query":
            return await self.memory.query(
                ctx.persona_id,
                context=args.get("context"),
                subject=args.get("subject"),
                limit=args.get("limit"),
            )
        if name == "memory.context":
            raw_subjects = args.get("subjects")
            if isinstance(raw_subjects, str):
                subjects: list[str] = [raw_subjects]
            elif isinstance(raw_subjects, (list, tuple)):
                subjects = [str(item) for item in raw_subjects if isinstance(item, str) and item]
            else:
                subjects = []
            legacy_subject = args.get("subject")
            if isinstance(legacy_subject, str) and legacy_subject and legacy_subject not in subjects:
                subjects.append(legacy_subject)
            if not subjects:
                subjects = [ctx.speaker]
            return await self.memory.context(ctx.persona_id, subjects=subjects)
        if name == "profile.query":
            return await self.memory.profile_query(ctx.persona_id, args.get("subject") or ctx.speaker)
        if name == "profile.update":
            return await self.memory.profile_update(
                ctx.persona_id, args.get("subject") or ctx.speaker, str(args.get("content", ""))
            )
        if name == "create_tool":
            expire_at = args.get("expire_at")
            return await self.selfbuilt.create_tool(
                ctx.persona_id,
                str(args.get("description", "")),
                float(expire_at) if isinstance(expire_at, (int, float)) else None,
            )
        if name == "exec_code":
            return await self.selfbuilt.exec_code(ctx.persona_id, str(args.get("code", "")))
        if name == "list_my_tools":
            return self.selfbuilt.list_my_tools(ctx.persona_id, str(args.get("status", "active")))
        if name == "retire_tool":
            return await self.selfbuilt.retire_tool(ctx.persona_id, str(args.get("tool_id", "")))
        if name == "session.create":
            return await self.sessions.create(
                ctx.persona_id,
                ctx.speaker,
                str(args.get("kind", "long_task")),
                str(args.get("scene", ctx.session_ref)),
                str(args.get("scene_type", ctx.scene_type)),
                str(args.get("title", "未命名长会话")),
            )
        if name == "session.activate":
            return await self.sessions.activate(
                str(args.get("session_id", "")),
                ctx.speaker,
                str(args.get("scene", ctx.session_ref)),
                bool(args.get("force_cross_scene", False)),
            )
        if name == "session.deactivate":
            return await self.sessions.deactivate(str(args.get("session_id", "")))
        if name == "session.add_participant":
            return await self.sessions.add_participant(str(args.get("session_id", "")), str(args.get("account", "")))
        if name == "session.get_messages":
            return await self.sessions.get_messages(str(args.get("session_id", "")))
        if name == "session.update_context":
            return await self.sessions.update_context(
                str(args.get("session_id", "")), args.get("context") or {}, args.get("state")
            )
        if name == "session.list":
            return await self.sessions.list(ctx.persona_id, ctx.speaker)
        if name == "session.view":
            return await self.sessions.view(str(args.get("session_id", "")))
        if name == "session.export":
            return await self.sessions.export(str(args.get("session_id", "")))
        if name == "persona.update_sleep":
            call_args = {key: value for key, value in args.items() if key != "persona_id"}
            return self.persona.update_sleep(ctx.persona_id, **call_args)
        raise AssemblerError(f"未知内部工具: {name}")

    # ------------------------------------------------------------------
    # 入站预处理
    # ------------------------------------------------------------------

    async def _prepare_payload(self, payload: MessagePayload, message_id: str) -> tuple[str, str | None]:
        texts: list[str] = []
        record_id: str | None = None
        for segment in payload.segments:
            if segment.get("type") == "file":
                file_ref = segment.get("file_ref") or {}
                if file_ref.get("category") == "audio":
                    transcript = await self.native.transcribe_audio({"type": "attachment", "ref": file_ref.get("handle")})
                    text = str(transcript.get("text", "")).strip()
                    handle = str(file_ref.get("handle", ""))
                    segment["type"] = "text"
                    segment["content"] = f"[语音转写] {text}"
                    if handle:
                        segment["content"] += (
                            f"\n[音频附件] handle={handle}"
                            f" name={file_ref.get('name', '')}"
                        )
                    segment.pop("file_ref", None)
                    if record_id is None:
                        record_id = await self._lookup_record_id(message_id)
                        if record_id:
                            await self.client.call_action(
                                "data",
                                "data.write_back_transcript",
                                {"record_id": record_id, "text": text},
                                timeout=15.0,
                            )
                elif file_ref.get("category") == "image":
                    handle = str(file_ref.get("handle", ""))
                    try:
                        recognized = await self.native.recognize_image(
                            {"type": "attachment", "ref": handle}
                        )
                        description = str(recognized.get("description", "")).strip()
                        ocr = str(recognized.get("ocr", "")).strip()
                        content = f"[图片识别] handle={handle} {description}"
                        if ocr:
                            content += f"（文字：{ocr}）"
                    except Exception as exc:  # noqa: BLE001 - 识别失败不丢消息
                        LOGGER.warning("图片识别失败: %s", exc)
                        content = f"[图片识别] handle={handle} 识别失败"
                    segment["type"] = "text"
                    segment["content"] = content
                    segment.pop("file_ref", None)
                else:
                    handle = str(file_ref.get("handle", ""))
                    name = str(file_ref.get("name", ""))
                    category = str(file_ref.get("category", ""))
                    segment["type"] = "text"
                    segment["content"] = (
                        f"[文件] name={name} category={category} handle={handle}"
                    )
                    segment.pop("file_ref", None)
            if segment.get("type") in ("mention", "at"):
                user = segment.get("user") if isinstance(segment.get("user"), dict) else {}
                ref = str(user.get("ref") or segment.get("target") or "")
                name = str(user.get("name") or segment.get("display_name") or "")
                platform = str(user.get("platform") or payload.platform)
                target = f"{platform}:{ref}" if ref and ":" not in ref else ref
                texts.append(f"@{name or target}")
            elif segment.get("type") == "quote":
                texts.append(f"[引用:{segment.get('quote_ref') or ''}]")
            if segment.get("type") == "text":
                texts.append(str(segment.get("content", "")))
        return "\n".join(part for part in texts if part).strip(), record_id

    async def _lookup_record_id(self, message_id: str) -> str | None:
        for _ in range(10):
            try:
                result = await self.client.call_action(
                    "data", "data.query", {"type": "message", "message_id": message_id, "limit": 1}, timeout=10.0
                )
            except Exception:  # noqa: BLE001
                return None
            items = (result or {}).get("items") or []
            if items:
                return str(items[0]["record_id"])
            await asyncio.sleep(0.1)
        return None

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    async def _balance_query(self) -> dict[str, Any]:
        key = os.environ.get("DSH_LLM_API_KEY", "").strip()
        if not key:
            return {"ok": False, "error_message": "缺少环境变量 DSH_LLM_API_KEY"}
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.get(
                    "https://api.deepseek.com/user/balance",
                    headers={"Authorization": f"Bearer {key}"},
                )
        except httpx.HTTPError as exc:
            return {"ok": False, "error_message": f"{type(exc).__name__}: {exc}"}
        if response.status_code != 200:
            return {"ok": False, "error_message": f"DeepSeek balance HTTP {response.status_code}"}
        body = response.json()
        wallets = body.get("balance_infos") if isinstance(body, dict) else None
        if not isinstance(wallets, list):
            return {"ok": False, "error_message": "余额响应缺少 balance_infos"}
        return {"ok": True, "wallets": wallets}

    @staticmethod
    def _is_reply_action(name: str) -> bool:
        return str(name).rsplit(".", 1)[-1] in REPLY_SEND_ACTIONS

    @staticmethod
    def _payload_mentions_self(payload: MessagePayload) -> bool:
        self_id = str((payload.raw or {}).get("self_id") or "")
        if not self_id:
            return False
        for segment in payload.segments:
            if segment.get("type") not in ("mention", "at"):
                continue
            user = segment.get("user") if isinstance(segment.get("user"), dict) else {}
            target = str(user.get("ref") or segment.get("target") or "")
            if target == self_id:
                return True
        return False

    def _reply_gate_allows(self, payload: MessagePayload) -> bool:
        if not self.reply_gate_enabled:
            return True
        if payload.scene != "group":
            return True
        if self._payload_mentions_self(payload):
            return True
        try:
            triggers = self.persona.wake_triggers(payload.receiver.ref) or {}
        except Exception:  # noqa: BLE001 - 关键词配置读取失败时按门阀概率处理
            triggers = {}
        keywords = [
            str(item).strip()
            for item in (triggers.get("keywords") or [])
            if str(item).strip()
        ]
        try:
            config = self.persona.load_config(payload.receiver.ref) or {}
            config_keywords = ((config.get("wake_triggers") or {}).get("keywords") or [])
            for item in config_keywords:
                text_keyword = str(item).strip()
                if text_keyword and text_keyword not in keywords:
                    keywords.append(text_keyword)
        except Exception:  # noqa: BLE001 - 配置不可读时仍使用运行时唤醒词
            pass
        if keywords:
            text = payload.plain_text().casefold()
            if any(keyword.casefold() in text for keyword in keywords):
                LOGGER.info(
                    "主动回复门阀被关键词放行: session=%s message_id=%s",
                    payload.session_id,
                    payload.message_id,
                )
                return True
        return random.random() < self.reply_gate_probability

    async def _send_stall_notice(self, ctx: TurnContext) -> None:
        """工具循环达到兜底上限且模型没有发送任何回复时，给出一次可见的失败提示。"""

        if not ctx.allow_reply:
            return
        payload = ctx.payload
        text = "刚才这轮处理超时了，没能完成，麻烦你再发一次。"
        try:
            if payload.platform == "qq":
                self_id = str((payload.raw or {}).get("self_id") or "")
                if not self_id:
                    self_id = await self._default_self_id(ctx, "qq_sdk")
                if not self_id:
                    return
                await self.client.call_action(
                    "qq_sdk",
                    "say",
                    {
                        "persona_id": ctx.persona_id,
                        "channel_ref": payload.session_id,
                        "self_id": self_id,
                        "scene": payload.scene,
                        "text": text,
                    },
                    timeout=15.0,
                )
            elif payload.platform == "desktop":
                await self.client.call_action(
                    "desktop_pet",
                    "desktop_say",
                    {
                        "persona_id": ctx.persona_id,
                        "channel_ref": payload.session_id,
                        "text": text,
                    },
                    timeout=15.0,
                )
        except Exception as exc:  # noqa: BLE001 - 兜底提示失败不能影响主流程
            LOGGER.warning("发送工具循环兜底提示失败: %s", exc)

    async def handle_message(self, packet: Packet) -> dict[str, Any]:
        payload = MessagePayload.model_validate(strip_routing_metadata(packet.payload))
        persona_id = payload.receiver.ref
        if not persona_id:
            raise AssemblerError("消息接收方缺少 persona_id")
        speaker = f"{payload.sender.platform}:{payload.sender.ref}"
        scene_type = "public" if payload.scene == "group" else "private"
        allow_reply = self._reply_gate_allows(payload)
        if not allow_reply:
            LOGGER.info(
                "主动回复门阀未开启，本轮仅处理消息: session=%s message_id=%s",
                payload.session_id,
                payload.message_id,
            )
        ctx = TurnContext(
            persona_id,
            speaker,
            f"{payload.platform}:{payload.scene}:{payload.session_id}",
            scene_type,
            payload,
            payload.message_id,
            allow_reply=allow_reply,
        )

        text, record_id = await self._prepare_payload(payload, payload.message_id)
        recent = await self._recent_messages(payload)
        timeline = await self._collect_timeline(
            payload.platform,
            ctx.session_ref,
            payload.session_id,
            persona_id,
            speaker,
            recent,
        )
        messages, tools, specs = await self.build_prompt_messages(
            persona_id,
            speaker,
            ctx.session_ref,
            scene_type,
            payload.model_dump(mode="python"),
            message_text=text,
            message_id=payload.message_id,
            recent=recent,
            timeline=timeline,
            allow_reply=allow_reply,
        )
        persona_name = self._persona_name(persona_id)
        tool_map = {spec.name: spec for spec in specs}
        llm_calls = 0
        tokens_used = 0
        tool_names: list[str] = []
        final_content = ""
        outbound_msg_ids: list[str] = []
        executed_calls: set[tuple[str, str]] = set()
        turn_executed_actions: list[dict[str, Any]] = []
        duplicates = 0
        failure_streak = 0
        finalize_requested = False
        loop_step = 0
        hard_stop = self.max_steps + 2
        while loop_step < hard_stop:
            if loop_step == self.max_steps and not finalize_requested:
                finalize_requested = True
                LOGGER.info("工具循环达到步数上限，强制收尾")
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "工具调用已达到上限，请停止继续查询或调试，基于已有结果收尾。"
                            "请调用发送动作把最终回复发给用户；如果任务无法完成，请直接说明原因，不要只输出正文。"
                        ),
                    }
                )
            LOGGER.info(
                "工具列表: %s",
                [str((tool.get("function") or {}).get("name") or tool.get("name") or "") for tool in tools],
            )
            chat_tools = tools
            if finalize_requested:
                chat_tools = [
                    tool
                    for tool in tools
                    if self._is_reply_action(
                        restore_tool_name(
                            str((tool.get("function") or {}).get("name") or tool.get("name") or "")
                        )
                    )
                ]
            response = await self.llm.chat(
                messages,
                tools=chat_tools,
                scene="external_message",
                ref=payload.message_id,
            )
            llm_calls += 1
            tokens_used += int(getattr(response, "input_tokens", 0) or 0) + int(getattr(response, "output_tokens", 0) or 0)
            try:
                asyncio.create_task(
                    self.log_emitter.write(
                        "info",
                        f"LLM 调用 scene=external_message calls={llm_calls}",
                        {"module": "bot", "event": "model_call"},
                    )
                )
            except RuntimeError:
                pass
            LOGGER.info(
                "LLM 返回: tool_calls=%s content=%s",
                [call.get("name") for call in response.tool_calls],
                response.content[:120],
            )
            if not response.tool_calls:
                final_content = response.content
                break
            assistant_calls = [
                {
                    "id": str(call.get("id", "")),
                    "type": "function",
                    "function": {
                        "name": sanitize_tool_name(str(call.get("name", ""))),
                        "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                    },
                }
                for call in response.tool_calls
            ]
            messages.append({"role": "assistant", "content": response.content or "", "tool_calls": assistant_calls})

            records: list[dict[str, Any]] = []
            for call in response.tool_calls:
                name = str(call.get("name", ""))
                args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
                tool_names.append(name)
                canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                key = (name, canonical)
                if key in executed_calls:
                    duplicates += 1
                    records.append(
                        {
                            "call": call,
                            "name": name,
                            "spec": None,
                            "terminal": False,
                            "ok": False,
                            "one_way": False,
                            "result": {
                                "ok": False,
                                "error_kind": "duplicate_call",
                                "error_message": "该工具已以相同参数在本轮执行过，请勿重复调用；若已完成回复请直接结束本轮",
                            },
                        }
                    )
                    continue
                executed_calls.add(key)
                spec = tool_map.get(name)
                if spec is None:
                    records.append(
                        {
                            "call": call,
                            "name": name,
                            "spec": None,
                            "terminal": False,
                            "ok": False,
                            "one_way": False,
                            "result": {
                                "ok": False,
                                "error_kind": "bad_payload",
                                "error_message": f"未知工具: {name}",
                            },
                        }
                    )
                    continue
                if finalize_requested and not self._is_reply_action(name):
                    records.append(
                        {
                            "call": call,
                            "name": name,
                            "spec": spec,
                            "terminal": False,
                            "ok": False,
                            "one_way": False,
                            "result": {
                                "ok": False,
                                "error_kind": "bad_payload",
                                "error_message": "收尾阶段只允许调用发送动作，请直接发送最终回复",
                            },
                        }
                    )
                    continue
                result = await self._execute_tool(spec, args, ctx)
                if isinstance(result, dict) and result.get("ok") is False:
                    LOGGER.warning(
                        "工具执行失败: %s kind=%s message=%s",
                        name,
                        result.get("error_kind", ""),
                        str(result.get("error_message", ""))[:500],
                    )
                if name == "list_actions" and isinstance(result, dict):
                    module = str(args.get("module", ""))
                    for contract in result.get("actions", []):
                        action_name = contract.get("action_name")
                        if not isinstance(action_name, str) or not action_name or action_name in tool_map:
                            continue
                        if not ctx.allow_reply and self._is_reply_action(action_name):
                            continue
                        discovered_spec = ToolSpec(
                            action_name,
                            str(contract.get("description", "")),
                            dict(contract.get("params") or {}),
                            contract.get("returns"),
                            str(contract.get("permission", "user")),
                            module,
                        )
                        tool_map[discovered_spec.name] = discovered_spec
                        tools.append(self.tool_schema([discovered_spec])[0])
                ok = not (isinstance(result, dict) and result.get("ok") is False)
                terminal = name in TERMINAL_SEND_ACTIONS
                if terminal and ok and isinstance(result, dict) and result.get("msg_id"):
                    outbound_msg_ids.append(str(result["msg_id"]))
                records.append(
                    {
                        "call": call,
                        "name": name,
                        "spec": spec,
                        "terminal": terminal,
                        "ok": ok,
                        "one_way": spec.one_way,
                        "result": result,
                    }
                )
                safe_args = {
                    str(key): value for key, value in args.items() if str(key) != "persona_id"
                }
                safe_result = self._sanitize_result_for_prompt(result, persona_id, persona_name)
                if isinstance(safe_result, dict):
                    result_text = json.dumps(safe_result, ensure_ascii=False)
                    if len(result_text) > 400:
                        result_text = result_text[:397] + "..."
                else:
                    result_text = "" if safe_result is None else str(safe_result)[:400]
                turn_executed_actions.append(
                    {
                        "name": name,
                        "module": spec.module,
                        "arguments": self._sanitize_result_for_prompt(safe_args, persona_id, persona_name),
                        "ok": bool(ok),
                        "terminal": bool(terminal),
                        "one_way": bool(spec.one_way),
                        "result": result_text,
                    }
                )

            # 不因发送动作强行截断循环：发送回执正常回喂，让模型自主多步发言或结束。
            for item in records:
                content: dict[str, Any]
                if item["one_way"]:
                    content = {"ok": bool(item["ok"]), "status": "sent"}
                elif isinstance(item["result"], dict):
                    content = self._sanitize_result_for_prompt(
                        dict(item["result"]), persona_id, persona_name
                    )
                else:
                    content = {"ok": bool(item["ok"])}
                if item["terminal"]:
                    content["notice"] = "该消息已成功发送给对端，请勿重复发送相同内容"
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(item["call"].get("id", "")),
                        "content": json.dumps(content, ensure_ascii=False),
                    }
                )
            # 仅同轮完全相同工具调用重复累计达到兜底阈值时强制结束，防止死循环。
            if any(item["ok"] for item in records):
                failure_streak = 0
            else:
                failure_streak += 1
            if (
                duplicates >= MAX_TOOL_DUPLICATES
                or failure_streak >= MAX_TOOL_FAILURE_STREAK
            ) and not finalize_requested:
                finalize_requested = True
                hard_stop = min(hard_stop, loop_step + 2)
                LOGGER.info("工具循环连续失败或重复达到上限，强制收尾")
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "工具调用连续失败或重复已达到上限，请停止继续尝试，基于已有结果收尾。"
                            "请调用发送动作把最终回复发给用户；如果任务无法完成，请直接说明原因，不要只输出正文。"
                        ),
                    }
                )
            loop_step += 1

        sent = bool(outbound_msg_ids) or any(
            item.get("terminal") and item.get("ok") for item in turn_executed_actions
        )
        if finalize_requested and not sent:
            await self._send_stall_notice(ctx)

        roster = self._build_roster(
            persona_id,
            payload.model_dump(mode="python"),
            timeline,
            text,
            speaker,
            speaker_name=payload.sender.name if payload.sender.kind != "persona" else "",
        )
        await self._post_turn(
            ctx,
            record_id,
            text,
            final_content,
            executed_actions=turn_executed_actions,
            timeline=timeline,
            roster=roster,
        )
        return {
            "llm_calls": llm_calls,
            "tools": tool_names,
            "final": final_content,
            "outbound_msg_ids": outbound_msg_ids,
            "tokens": tokens_used,
        }

    def _record_cost(self, response: LLMResponse, scene: str, ref: str | None) -> None:
        try:
            self.costs.record(
                response.model or "unknown",
                response.input_tokens,
                response.output_tokens,
                scene,
                ref=ref,
                cache_hit_tokens=response.cache_hit_tokens,
                cache_miss_tokens=response.cache_miss_tokens,
            )
        except CostError as exc:
            # 未配置单价时必须显式暴露，但本轮回复已经产生，不阻断主流程。
            LOGGER.error("费用记录失败: %s", exc)

    async def _post_turn(
        self,
        ctx: TurnContext,
        record_id: str | None,
        text: str,
        reply: str,
        *,
        executed_actions: list[dict[str, Any]] | None = None,
        timeline: list[dict[str, Any]] | None = None,
        roster: dict[str, str] | None = None,
    ) -> None:
        try:
            sessions = await self.sessions.list(ctx.persona_id, ctx.speaker)
            activated = next((item for item in sessions["items"] if item["status"] == "activated"), None)
            if activated is not None:
                if record_id:
                    await self.sessions.append_message(activated["session_id"], record_id)
                detail = (await self.sessions.view(activated["session_id"]))["detail"]
                context = detail.get("context") or {"summary": "", "recent": []}
                context.setdefault("recent", []).append(
                    {"role": "user", "text": text, "ts": time.time(), "record_id": record_id}
                )
                if reply:
                    context["recent"].append({"role": "assistant", "text": reply, "ts": time.time()})
                await self.sessions.update_context(activated["session_id"], context, detail.get("state"))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("轮后长会话更新失败: %s", exc)

        if self.enable_post_extraction and text.strip():
            task = asyncio.create_task(
                self._extract_memory(
                    ctx,
                    text,
                    executed_actions=executed_actions,
                    timeline=timeline,
                    roster=roster,
                    reply=reply,
                )
            )
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _extract_memory(
        self,
        ctx: TurnContext,
        text: str,
        *,
        executed_actions: list[dict[str, Any]] | None = None,
        timeline: list[dict[str, Any]] | None = None,
        roster: dict[str, str] | None = None,
        reply: str = "",
    ) -> None:
        persona_id = ctx.persona_id
        persona_name = self._persona_name(persona_id)
        self_subject = f"bot:{persona_id}"
        self_accounts = self._self_accounts(persona_id)
        try:
            self_accounts.update(await self._persona_qq_accounts(persona_id))
        except Exception:  # noqa: BLE001
            pass
        now_ts = time.time()
        from datetime import datetime

        now_iso = datetime.fromtimestamp(now_ts).astimezone().isoformat(timespec="seconds")
        if roster is None:
            roster = self._build_roster(
                persona_id,
                ctx.payload.model_dump(mode="python"),
                timeline or [],
                text,
                ctx.speaker,
                speaker_name=ctx.payload.sender.name,
            )
        actions = self._sanitize_result_for_prompt(
            list(executed_actions or []), persona_id, persona_name
        )
        if not isinstance(actions, list):
            actions = []

        def map_subject(raw: Any) -> str | None:
            if not isinstance(raw, str):
                return None
            value = raw.strip()
            if not value:
                return None
            if value.lower() in ("self", "我", "自己") or value in (
                f"我（{persona_name}）",
                persona_name,
                "当前人格",
            ):
                return self_subject
            if value in (persona_id, f"bot:{persona_id}", f"persona:{persona_id}"):
                return self_subject
            if ":" in value:
                platform, ref = value.split(":", 1)
                if platform and ref:
                    if platform in ("bot", "persona") and ref == persona_id:
                        return self_subject
                    if platform in ("bot", "persona") and ref == "self":
                        return self_subject
                    return value
            return None

        compact_timeline: list[dict[str, Any]] = []
        for item in timeline or []:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == "action":
                compact_timeline.append(
                    {
                        "kind": "action",
                        "ts": item.get("ts"),
                        "content": sanitize_external_text(
                            self._conceal_persona_id(
                                f"{item.get('callee', '')}.{item.get('action_name', '')}({item.get('args_summary', '')})",
                                persona_id,
                                persona_name,
                            )
                        ),
                    }
                )
            else:
                sender = str(item.get("sender") or "")
                if self._is_self_subject(sender, persona_id, self_accounts):
                    sender = "self"
                compact_timeline.append(
                    {
                        "kind": "message",
                        "ts": item.get("ts"),
                        "sender": sender,
                        "sender_name": sanitize_external_text(
                            self._conceal_persona_id(str(item.get("sender_name") or ""), persona_id, persona_name)
                        ),
                        "text": sanitize_external_text(
                            self._conceal_persona_id(str(item.get("plain_text") or ""), persona_id, persona_name)
                        ),
                    }
                )
        turn_payload = {
            "inbound": {
                "speaker": ctx.speaker,
                "speaker_name": roster.get(ctx.speaker, ""),
                "scene": ctx.session_ref,
                "scene_type": ctx.scene_type,
                "text": sanitize_external_text(
                    self._conceal_persona_id(text, persona_id, persona_name)
                ),
            },
            "objective_timeline": compact_timeline,
            "executed_actions": actions,
            "final_content": sanitize_external_text(
                self._conceal_persona_id(reply or "", persona_id, persona_name)
            ),
        }
        payload = {
            "now_iso": now_iso,
            "now_ts": now_ts,
            "participant_roster": roster,
            "turn_executed_actions": actions,
            "turn": turn_payload,
        }
        prompt = (
            "从下面这轮对话中抽取值得长期记住的认知，只输出 JSON："
            '{"facts":[{"ref":"f1","content":"带完整主语的独立陈述句","subject":["self","qq:101"],'
            '"topic":null,"event_time":"ISO时间","source":"dialog"}],'
            '"relations":[{"from_subject":"qq:102","to_subject":"qq:101","kind":"母子",'
            '"from_role":"母亲","to_role":"儿子","weight":1.0}],'
            '"attitudes":[{"subject":"qq:101","attitude":"友好","weight":1.0}],'
            '"edges":[{"from_fact":"f1","to_fact":"f2","relation":"topical","weight":1.0}]}。'
            "没有可抽取内容时输出 {\"facts\":[],\"relations\":[],\"attitudes\":[],\"edges\":[]}。\n"
            "规则："
            "1. 机器人自身（名册中的 self）本轮的回复、表态、承诺和执行动作必须抽取，fact.subject 包含 \"self\"；"
            "2. 抽取所有在场人、被@/引用/提及第三方的事实、人物之间关系与态度；"
            "3. fact.content 禁用他/她/你/对方等无指代代词，写成带完整主语的独立陈述句，subject 准确标注主体，禁止把甲的事挂到乙头上；"
            "4. 将昨天/上周/明天等相对时间结合 now_iso 换算为准确的 event_time（ISO 字符串），无法确定时用 now_ts；"
            "5. 每条关系必须同时给出 from_subject、to_subject、kind、from_role、to_role；"
            "6. edges 的 from_fact/to_fact 引用 facts 中对应条目的 ref。\n"
            "对话数据：\n"
            + json.dumps(payload, ensure_ascii=False)
        )
        try:
            response = await self.llm.chat(
                [
                    {"role": "system", "content": "你是记忆抽取器，只输出 JSON。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                response_format={"type": "json_object"},
                scene="memory_extract",
                ref=ctx.message_id,
            )
            data = json.loads(response.content)
            if not isinstance(data, dict):
                return

            facts_out: list[dict[str, Any]] = []
            fact_ref_map: dict[str, str] = {}
            raw_facts = data.get("facts")
            if isinstance(raw_facts, list):
                for fact in raw_facts:
                    if not isinstance(fact, dict):
                        continue
                    content = fact.get("content")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    raw_subjects = fact.get("subject")
                    if isinstance(raw_subjects, str):
                        raw_subjects = [raw_subjects]
                    subjects: list[str] = []
                    if isinstance(raw_subjects, list):
                        for item in raw_subjects:
                            mapped = map_subject(item)
                            if mapped and mapped not in subjects:
                                subjects.append(mapped)
                    if not subjects:
                        fallback_speaker = map_subject(ctx.speaker)
                        if fallback_speaker:
                            subjects = [fallback_speaker]
                    raw_topic = fact.get("topic")
                    topic = raw_topic if isinstance(raw_topic, str) else None
                    if not subjects and not (isinstance(topic, str) and topic.strip()):
                        continue
                    event_time = fact.get("event_time")
                    if isinstance(event_time, bool) or not isinstance(event_time, (int, float, str)):
                        event_time = None
                    if isinstance(event_time, str):
                        raw_event_time = event_time.strip()
                        if not raw_event_time:
                            event_time = None
                        else:
                            try:
                                datetime.fromisoformat(
                                    raw_event_time[:-1] + "+00:00"
                                    if raw_event_time.endswith(("Z", "z"))
                                    else raw_event_time
                                )
                                event_time = raw_event_time
                            except ValueError:
                                event_time = None
                    raw_source = fact.get("source")
                    source = raw_source if raw_source in ("dialog", "self") else (
                        "self" if self_subject in subjects else "dialog"
                    )
                    fact_id = uuid.uuid4().hex
                    prepared_fact: dict[str, Any] = {
                        "fact_id": fact_id,
                        "content": sanitize_external_text(
                            self._conceal_persona_id(content.strip(), persona_id, persona_name)
                        ),
                        "subject": subjects,
                        "topic": topic,
                        "source": source,
                    }
                    if topic is not None:
                        prepared_fact["topic"] = sanitize_external_text(
                            self._conceal_persona_id(topic.strip(), persona_id, persona_name)
                        )
                    if event_time is not None:
                        prepared_fact["event_time"] = event_time
                    ref = fact.get("ref") or fact.get("id")
                    if ref is not None:
                        fact_ref_map[str(ref)] = fact_id
                    facts_out.append(prepared_fact)

            relations_out: list[dict[str, Any]] = []
            raw_relations = data.get("relations")
            if not isinstance(raw_relations, list):
                raw_relations = data.get("relation_updates")
            if isinstance(raw_relations, list):
                for relation in raw_relations:
                    if not isinstance(relation, dict):
                        continue
                    from_subject = map_subject(
                        relation.get("from_subject") or relation.get("from")
                    )
                    to_subject = map_subject(
                        relation.get("to_subject") or relation.get("to")
                    )
                    raw_kind = relation.get("kind") or relation.get("relation_type")
                    if (
                        not from_subject
                        or not to_subject
                        or not isinstance(raw_kind, str)
                        or not raw_kind.strip()
                    ):
                        continue
                    kind = raw_kind.strip()
                    raw_from_role = relation.get("from_role")
                    raw_to_role = relation.get("to_role")
                    from_role = raw_from_role.strip() if isinstance(raw_from_role, str) else ""
                    to_role = raw_to_role.strip() if isinstance(raw_to_role, str) else ""
                    weight = relation.get("weight", 1.0)
                    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                        weight = 1.0
                    prepared_relation: dict[str, Any] = {
                        "from_subject": from_subject,
                        "to_subject": to_subject,
                        "kind": kind,
                        "from_role": from_role or kind,
                        "to_role": to_role or kind,
                        "weight": float(weight),
                        "source": "self",
                    }
                    raw_roles = relation.get("roles")
                    if isinstance(raw_roles, dict):
                        mapped_roles: dict[str, str] = {}
                        for role_key, role_value in raw_roles.items():
                            mapped_key = map_subject(role_key)
                            if mapped_key in (from_subject, to_subject) and isinstance(role_value, str) and role_value.strip():
                                mapped_roles[mapped_key] = role_value.strip()
                        if mapped_roles:
                            prepared_relation["roles"] = mapped_roles
                    if relation.get("event_time") is not None:
                        prepared_relation["event_time"] = relation.get("event_time")
                    relations_out.append(prepared_relation)

            attitudes_out: list[dict[str, Any]] = []
            raw_attitudes = data.get("attitudes")
            if not isinstance(raw_attitudes, list):
                raw_attitudes = data.get("attitude_updates")
            if isinstance(raw_attitudes, list):
                for attitude in raw_attitudes:
                    if not isinstance(attitude, dict):
                        continue
                    subject = map_subject(attitude.get("subject"))
                    raw_attitude = attitude.get("attitude")
                    if not subject or not isinstance(raw_attitude, str) or not raw_attitude.strip():
                        continue
                    weight = attitude.get("weight", 1.0)
                    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                        weight = 1.0
                    raw_source = attitude.get("source")
                    source = raw_source if raw_source in ("seed", "self", "core") else "self"
                    attitudes_out.append(
                        {
                            "subject": subject,
                            "attitude": sanitize_external_text(
                                self._conceal_persona_id(raw_attitude.strip(), persona_id, persona_name)
                            ),
                            "weight": float(weight),
                            "source": source,
                        }
                    )

            edges_out: list[dict[str, Any]] = []
            raw_edges = data.get("edges")
            if isinstance(raw_edges, list):
                for edge in raw_edges:
                    if not isinstance(edge, dict):
                        continue
                    relation_kind = edge.get("relation")
                    if relation_kind not in ("causal", "temporal", "topical", "co_occurrence"):
                        continue
                    from_raw = edge.get("from_fact") or edge.get("from")
                    to_raw = edge.get("to_fact") or edge.get("to")

                    def resolve_fact(ref: Any) -> str | None:
                        if not isinstance(ref, str) or not ref:
                            return None
                        if ref in fact_ref_map:
                            return fact_ref_map[ref]
                        if len(ref) >= 8:
                            return ref
                        return None

                    from_fact = resolve_fact(from_raw)
                    to_fact = resolve_fact(to_raw)
                    if not from_fact or not to_fact:
                        continue
                    weight = edge.get("weight", 1.0)
                    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                        weight = 1.0
                    edges_out.append(
                        {
                            "from_fact": from_fact,
                            "to_fact": to_fact,
                            "relation": relation_kind,
                            "weight": float(weight),
                        }
                    )

            if not facts_out and not relations_out and not attitudes_out:
                return
            if facts_out:
                attempts = [
                    (facts_out, edges_out, relations_out, attitudes_out),
                    (facts_out, [], relations_out, attitudes_out),
                    (facts_out, [], relations_out, []),
                    (facts_out, [], [], []),
                ]
                for index, (attempt_facts, edges, relations, attitudes) in enumerate(attempts):
                    try:
                        await self.memory.write(
                            persona_id,
                            attempt_facts,
                            edges=edges,
                            relations=relations,
                            attitudes=attitudes,
                        )
                        break
                    except PermissionError as exc:
                        LOGGER.warning("记忆抽取关系被主人硬拦截: %s", exc)
                        continue
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("记忆抽取写入尝试 %s 失败: %s", index + 1, exc)
                        continue
            else:
                for relation in relations_out:
                    try:
                        self.memory.update_relation(persona_id, relation)
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("记忆抽取关系写入失败: %s", exc)
        except Exception:  # noqa: BLE001
            LOGGER.exception("轮后记忆抽取失败")


    # ------------------------------------------------------------------
    # 组装层作为唯一模型入口：画像压缩/归并/拆分与自建工具代码生成
    # ------------------------------------------------------------------

    async def _chat_and_record(self, messages: list[dict[str, Any]], scene: str, *, json_mode: bool = False) -> str:
        response = await self.llm.chat(
            messages,
            temperature=0.2,
            response_format={"type": "json_object"} if json_mode else None,
            scene=scene,
        )
        return response.content.strip()

    async def compress_profile(self, content: str) -> str:
        return await self._chat_and_record(
            [
                {"role": "system", "content": "把用户画像压缩到 1500 字以内，保留性格、偏好与背景，只输出画像正文。"},
                {"role": "user", "content": content},
            ],
            "profile_merge_split",
        )

    async def merge_profiles(self, contents: list[str]) -> str:
        return await self._chat_and_record(
            [
                {"role": "system", "content": "把两份用户画像整合成一份，去重合并，只输出整合后的画像正文。"},
                {"role": "user", "content": "\n\n---\n\n".join(contents)},
            ],
            "profile_merge_split",
        )

    async def split_profiles(self, content: str, facts_a: list[str], facts_b: list[str]) -> tuple[str, str]:
        raw = await self._chat_and_record(
            [
                {
                    "role": "system",
                    "content": "把合并画像按两份记忆拆分回两份画像。只输出 JSON：{\"a\": \"画像A\", \"b\": \"画像B\"}。",
                },
                {
                    "role": "user",
                    "content": f"合并画像：{content}\n\n记忆A：{facts_a}\n\n记忆B：{facts_b}",
                },
            ],
            "profile_merge_split",
            json_mode=True,
        )
        payload = json.loads(raw)
        return str(payload["a"]), str(payload["b"])

    async def generate_tool_code(self, description: str, persona_id: str) -> dict[str, Any]:
        raw = await self._chat_and_record(
            [
                {
                    "role": "system",
                    "content": (
                        "你是工具代码生成器。只输出 JSON：{\"code\": \"Python 源码，必须定义 run(params) 返回 dict\", "
                        "\"contract\": {\"params\": JSONSchema, \"returns\": JSONSchema}}。"
                        "运行时禁止 ctypes/winreg 等绕过沙箱的模块；"
                        "可以使用 os/pathlib/shutil 等标准库。文件写入仅限当前目录，"
                        "读取仅限工作目录、file_store 和已安装库。若工具生成文件，写入当前目录下的 artifacts/ 相对路径；"
                        "系统会把这些产物登记为 file 句柄并在执行结果 artifacts 中返回。"
                    ),
                },
                {"role": "user", "content": description},
            ],
            "external_message",
            json_mode=True,
        )
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise AssemblerError("代码生成器返回结构非法")
        return payload


    async def reflect_payload(self, payload: dict[str, Any], thoughts: list[str]) -> dict[str, Any]:
        raw = await self._chat_and_record(
            [
                {
                    "role": "system",
                    "content": (
                        "你是人格反思器。根据当前设定、暂存想法与近期上下文，写一篇当日反思日记，"
                        "并对 style.md / values.md / interests.md 提出小幅修改提案。只输出 JSON："
                        '{"diary":"日记正文","proposals":[{"file_name":"style.md","content":"完整新全文","summary":"变更摘要"}]}。'
                        "identity.md 不可修改。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps({"payload": payload, "thoughts": thoughts}, ensure_ascii=False),
                },
            ],
            "reflection",
            json_mode=True,
        )
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise AssemblerError("反思器返回结构非法")
        return data

    async def extract_diary_memories(self, persona_id: str, diary_text: str) -> int:
        raw = await self._chat_and_record(
            [
                {
                    "role": "system",
                    "content": (
                        "从日记中抽取长期记忆。只输出 JSON："
                        '{"facts":[{"content":"一句话","subject":["platform:ref"],"topic":null}],'
                        '"edges":[],"relations":[],"attitudes":[]}。source 固定为 diary。'
                    ),
                },
                {"role": "user", "content": diary_text},
            ],
            "reflection",
            json_mode=True,
        )
        data = json.loads(raw)
        facts = data.get("facts") if isinstance(data, dict) else None
        if not isinstance(facts, list) or not facts:
            return 0
        prepared = []
        for fact in facts:
            if not isinstance(fact, dict) or not isinstance(fact.get("content"), str):
                continue
            prepared.append(
                {
                    "content": fact["content"],
                    "subject": fact.get("subject") or None,
                    "topic": fact.get("topic"),
                    "source": "diary",
                }
            )
        if not prepared:
            return 0
        await self.memory.write(persona_id, prepared)
        return len(prepared)

    async def spontaneous_payload(self, persona_id: str) -> dict[str, Any]:
        raw = await self._chat_and_record(
            [
                {
                    "role": "system",
                    "content": (
                        "做一次轻量自发想法判断，只输出 JSON："
                        '{"emotion_delta":{"happy":0.1},"stage_thought":"想法或 null","want_to_act":false}。'
                    ),
                },
                {"role": "user", "content": f"人格={persona_id} 当前情绪={json.dumps(self.persona.emotion_state(persona_id), ensure_ascii=False)}"},
            ],
            "spontaneous_thought",
            json_mode=True,
        )
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise AssemblerError("自发想法返回结构非法")
        return data


__all__ = ["Assembler", "AssemblerError", "ToolSpec", "TurnContext", "sanitize_external_text"]
