"""信包五元组、内置协议编号与内置负载模型。

设计约束（对应实现方案 2.1）：
- 信包外壳严格且只允许五个字段：type / from_module / to_module / payload / timestamp。
  外壳字段增删一律视为协议违规，构造与解析都会拒绝。
- 信包外壳不承载业务语义：消息、动作、控制、留痕推送的差异全部体现在 ``type`` 与 ``payload`` 中。
- 本模块只做纯数据校验与序列化，不依赖任何网络、文件或数据库设施，所有进程都可以安全 import。
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# ---------------------------------------------------------------------------
# 固定协议编号（主工程启动即加载，不可禁用、不可卸载）
# ---------------------------------------------------------------------------

PROTOCOL_MESSAGE = "proto.message"
PROTOCOL_ACTION = "proto.action"
PROTOCOL_HUB_CONTROL = "proto.hub"
PROTOCOL_TRACE_PUSH = "proto.trace"

BUILTIN_PROTOCOLS: tuple[str, ...] = (
    PROTOCOL_MESSAGE,
    PROTOCOL_ACTION,
    PROTOCOL_HUB_CONTROL,
    PROTOCOL_TRACE_PUSH,
)

# 数据流转中心的模块名。它不是被注册的普通模块，但会作为动作调用方出现。
HUB_MODULE_NAME = "hub"

# 动作协议的两个方向
ACTION_KIND_REQUEST = "request"
ACTION_KIND_RESPONSE = "response"

# 动作失败三分类（对应底座 5.1，供大模型决定重试或放弃）
ERROR_BAD_PAYLOAD = "bad_payload"
ERROR_PERMISSION_DENIED = "permission_denied"
ERROR_EXECUTION_FAILED = "execution_failed"
ERROR_KINDS: tuple[str, ...] = (ERROR_BAD_PAYLOAD, ERROR_PERMISSION_DENIED, ERROR_EXECUTION_FAILED)

# 环路保护上限：信包每经过一次中心 hop_count 加一，超过该值直接丢弃。
MAX_HOP_COUNT = 8

# 中心在转发时写入的纯路由元数据，不属于业务负载；业务模块校验负载前必须先剥离。
ROUTING_METADATA_KEYS: frozenset[str] = frozenset({"hop_count"})

# 消息段类型（五种，可扩展：未知类型只要带 type 字段即可透传）
MESSAGE_SEGMENT_TYPES: tuple[str, ...] = ("text", "file", "link", "mention", "quote")

MODULE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
PROTOCOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


class PacketValidationError(ValueError):
    """信包或内置负载不符合协议契约。"""


def now_ts() -> float:
    """返回当前 Unix 时间戳（秒，浮点）。"""

    return time.time()


def new_call_id() -> str:
    """生成一次动作调用/回喂的配对标识。"""

    return uuid.uuid4().hex


def _validate_name(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError(f"{label} 非法: {value!r}")
    return value


class Packet(BaseModel):
    """跨进程信包外壳：严格五字段。"""

    model_config = ConfigDict(extra="forbid")

    type: str
    from_module: str
    to_module: str | None = None
    payload: dict[str, Any]
    timestamp: float = Field(default_factory=now_ts)

    @field_validator("type")
    @classmethod
    def _check_type(cls, value: str) -> str:
        return _validate_name(value, PROTOCOL_NAME_PATTERN, "type")

    @field_validator("from_module")
    @classmethod
    def _check_from_module(cls, value: str) -> str:
        return _validate_name(value, MODULE_NAME_PATTERN, "from_module")

    @field_validator("to_module", mode="before")
    @classmethod
    def _normalize_to_module(cls, value: Any) -> Any:
        # 空字符串与 None 都表示广播；统一归一化为 None，避免下游两套判断。
        if value is None:
            return None
        if isinstance(value, str):
            if value == "":
                return None
            return _validate_name(value, MODULE_NAME_PATTERN, "to_module")
        raise ValueError(f"to_module 必须是字符串或 None: {value!r}")

    @field_validator("payload", mode="before")
    @classmethod
    def _check_payload(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            raise ValueError("payload 必须是 dict")
        return value

    @field_validator("timestamp")
    @classmethod
    def _check_timestamp(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"timestamp 必须是正的有限浮点数: {value!r}")
        return float(value)

    @model_validator(mode="after")
    def _check_json_serializable(self) -> "Packet":
        try:
            json.dumps(self.payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"payload 必须可 JSON 序列化: {exc}") from exc
        return self

    # -- 序列化 -----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="python")

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Packet":
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise PacketValidationError(str(exc)) from exc

    @classmethod
    def from_json(cls, raw: str | bytes) -> "Packet":
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise PacketValidationError(f"信包不是合法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise PacketValidationError("信包必须是 JSON 对象")
        return cls.from_dict(data)


def parse_packet(raw: str | bytes) -> Packet:
    """解析并校验一个信包（供服务端与客户端共用）。"""

    return Packet.from_json(raw)


def make_hub_control(
    from_module: str,
    op: str,
    payload: dict[str, Any] | None = None,
    *,
    to_module: str | None = None,
    ok: bool | None = None,
) -> Packet:
    """构造主工程控制协议信包（注册/注销/心跳/查询/不可达反馈等）。"""

    body: dict[str, Any] = {"op": op}
    if payload:
        body.update(payload)
    if ok is not None:
        body["ok"] = ok
    return Packet(
        type=PROTOCOL_HUB_CONTROL,
        from_module=from_module,
        to_module=to_module,
        payload=body,
        timestamp=now_ts(),
    )


def make_trace_push(original: Packet, *, from_module: str = HUB_MODULE_NAME, to_module: str = "data") -> Packet:
    """把原始信包完整包装成留痕推送信包（中心 -> 数据存储模块）。"""

    return Packet(
        type=PROTOCOL_TRACE_PUSH,
        from_module=from_module,
        to_module=to_module,
        payload={"packet": original.to_dict()},
        timestamp=now_ts(),
    )


def make_action_request(
    from_module: str,
    to_module: str,
    action_name: str,
    params: dict[str, Any] | None = None,
    *,
    call_id: str | None = None,
) -> Packet:
    """构造动作请求信包。"""

    body = ActionPayload(
        action_name=action_name,
        call_id=call_id or new_call_id(),
        kind=ACTION_KIND_REQUEST,
        payload=params or {},
    )
    return Packet(
        type=PROTOCOL_ACTION,
        from_module=from_module,
        to_module=to_module,
        payload=body.model_dump(mode="python"),
        timestamp=now_ts(),
    )


def make_action_response(
    from_module: str,
    to_module: str,
    action_name: str,
    call_id: str,
    result: dict[str, Any],
) -> Packet:
    """构造动作回喂信包。"""

    body = ActionPayload(
        action_name=action_name,
        call_id=call_id,
        kind=ACTION_KIND_RESPONSE,
        payload=result,
    )
    return Packet(
        type=PROTOCOL_ACTION,
        from_module=from_module,
        to_module=to_module,
        payload=body.model_dump(mode="python"),
        timestamp=now_ts(),
    )


def action_ok(**fields: Any) -> dict[str, Any]:
    """标准成功出参。``ok=True`` 固定在第一层，其余字段原样附加。"""

    result: dict[str, Any] = {"ok": True}
    result.update(fields)
    return result


def action_error(kind: str, message: str, **fields: Any) -> dict[str, Any]:
    """标准失败出参（三分类）。"""

    if kind not in ERROR_KINDS:
        raise ValueError(f"未知错误分类: {kind!r}，只允许 {ERROR_KINDS}")
    result: dict[str, Any] = {"ok": False, "error_kind": kind, "error_message": message}
    result.update(fields)
    return result


def get_hop_count(payload: dict[str, Any]) -> int:
    """读取负载中的 hop_count；非法值按 0 处理，避免畸形负载绕过环路保护。"""

    value = payload.get("hop_count", 0)
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, str):
        try:
            return max(int(value, 10), 0)
        except ValueError:
            return 0
    return 0


def with_hop_count(payload: dict[str, Any], hop_count: int) -> dict[str, Any]:
    """返回带指定 hop_count 的负载副本。"""

    updated = dict(payload)
    updated["hop_count"] = int(hop_count)
    return updated


def strip_routing_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    """剥离中心写入的纯路由元数据，得到业务负载。

    信包外壳固定五字段，``hop_count`` 只能随负载传递；它对业务是不可见的路由信息，
    所有模块在校验内置负载前都必须先调用本函数。
    """

    return {key: value for key, value in payload.items() if key not in ROUTING_METADATA_KEYS}


# ---------------------------------------------------------------------------
# 内置消息协议负载
# ---------------------------------------------------------------------------


class MessageParty(BaseModel):
    """消息的发送方/接收方。人格与普通用户在结构上完全对等。"""

    model_config = ConfigDict(extra="forbid")

    platform: str
    ref: str
    name: str = ""
    kind: Literal["user", "persona", "event_source"]

    @field_validator("platform", "ref")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not isinstance(value, str) or value == "":
            raise ValueError("platform/ref 不能为空")
        return value


class MessagePayload(BaseModel):
    """``type = proto.message`` 的负载。"""

    model_config = ConfigDict(extra="forbid")

    platform: str
    scene: str
    session_id: str
    message_id: str
    sender: MessageParty
    receiver: MessageParty
    segments: list[dict[str, Any]] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)

    @field_validator("platform", "scene", "session_id", "message_id")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        if not isinstance(value, str) or value == "":
            raise ValueError("消息负载的平台/场景/会话/消息标识不能为空")
        return value

    @field_validator("receiver")
    @classmethod
    def _receiver_is_not_event_source(cls, value: MessageParty) -> MessageParty:
        if value.kind == "event_source":
            raise ValueError("接收方不能是事件源")
        return value

    @field_validator("segments")
    @classmethod
    def _check_segments(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for index, segment in enumerate(value):
            if not isinstance(segment, dict):
                raise ValueError(f"segments[{index}] 必须是 dict")
            segment_type = segment.get("type")
            if not isinstance(segment_type, str) or segment_type == "":
                raise ValueError(f"segments[{index}] 缺少 type")
            if segment_type == "text" and not isinstance(segment.get("content"), str):
                raise ValueError(f"segments[{index}] 文本段缺少 content")
            if segment_type == "file" and not isinstance(segment.get("file_ref"), dict):
                raise ValueError(f"segments[{index}] 文件段缺少 file_ref")
            if segment_type == "link" and not isinstance(segment.get("url"), str):
                raise ValueError(f"segments[{index}] 链接段缺少 url")
            if segment_type == "mention" and not isinstance(segment.get("user"), dict):
                raise ValueError(f"segments[{index}] 提及段缺少 user")
            if segment_type == "quote" and not isinstance(segment.get("quote_ref"), str):
                raise ValueError(f"segments[{index}] 引用段缺少 quote_ref")
        return value

    def plain_text(self) -> str:
        """按段顺序拼接文本段，供向量化与留痕使用。"""

        parts: list[str] = []
        for segment in self.segments:
            segment_type = segment.get("type")
            if segment_type == "text":
                parts.append(segment.get("content", ""))
            elif segment_type in ("mention", "at"):
                user = segment.get("user") if isinstance(segment.get("user"), dict) else {}
                ref = str(user.get("ref") or segment.get("target") or "")
                name = str(user.get("name") or segment.get("display_name") or "")
                platform = str(user.get("platform") or self.platform)
                target = f"{platform}:{ref}" if ref and ":" not in ref else ref
                parts.append(f"@{name or target}")
            elif segment_type == "quote":
                parts.append(f"[引用:{segment.get('quote_ref') or ''}]")
        return "\n".join(part for part in parts if isinstance(part, str) and part)


# ---------------------------------------------------------------------------
# 内置动作协议负载
# ---------------------------------------------------------------------------


class ActionPayload(BaseModel):
    """``type = proto.action`` 的负载。"""

    model_config = ConfigDict(extra="forbid")

    action_name: str
    call_id: str
    kind: Literal["request", "response"]
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("action_name")
    @classmethod
    def _check_action_name(cls, value: str) -> str:
        return _validate_name(value, PROTOCOL_NAME_PATTERN, "action_name")

    @field_validator("call_id")
    @classmethod
    def _check_call_id(cls, value: str) -> str:
        if not isinstance(value, str) or value == "":
            raise ValueError("call_id 不能为空")
        return value


class ActionContract(BaseModel):
    """单个动作的契约（``list_actions`` 的条目，也是大模型的工具定义）。"""

    model_config = ConfigDict(extra="forbid")

    action_name: str
    description: str
    params: dict[str, Any] = Field(default_factory=dict)
    returns: dict[str, Any] | None = None
    permission: str = "user"

    @field_validator("action_name")
    @classmethod
    def _check_action_name(cls, value: str) -> str:
        return _validate_name(value, PROTOCOL_NAME_PATTERN, "action_name")

    @field_validator("permission")
    @classmethod
    def _check_permission(cls, value: str) -> str:
        if not isinstance(value, str) or value == "":
            raise ValueError("permission 不能为空")
        return value


__all__ = [
    "ACTION_KIND_REQUEST",
    "ACTION_KIND_RESPONSE",
    "BUILTIN_PROTOCOLS",
    "ERROR_BAD_PAYLOAD",
    "ERROR_EXECUTION_FAILED",
    "ERROR_KINDS",
    "ERROR_PERMISSION_DENIED",
    "HUB_MODULE_NAME",
    "MAX_HOP_COUNT",
    "MESSAGE_SEGMENT_TYPES",
    "MODULE_NAME_PATTERN",
    "PROTOCOL_ACTION",
    "PROTOCOL_HUB_CONTROL",
    "PROTOCOL_MESSAGE",
    "PROTOCOL_NAME_PATTERN",
    "PROTOCOL_TRACE_PUSH",
    "ROUTING_METADATA_KEYS",
    "ActionContract",
    "ActionPayload",
    "MessageParty",
    "MessagePayload",
    "Packet",
    "PacketValidationError",
    "action_error",
    "action_ok",
    "get_hop_count",
    "make_action_request",
    "make_action_response",
    "make_hub_control",
    "make_trace_push",
    "new_call_id",
    "now_ts",
    "parse_packet",
    "strip_routing_metadata",
    "with_hop_count",
]
