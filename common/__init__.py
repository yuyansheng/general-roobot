"""公共协议包：信包五元组、内置协议编号与负载模型。

本包是唯一允许被全部进程共享 import 的纯数据结构与协议包，
不得在此处引入 hub、modules、bot_core、sdks、services 的任何代码。
"""

from common.packet import (
    ACTION_KIND_REQUEST,
    ACTION_KIND_RESPONSE,
    BUILTIN_PROTOCOLS,
    ERROR_BAD_PAYLOAD,
    ERROR_EXECUTION_FAILED,
    ERROR_KINDS,
    ERROR_PERMISSION_DENIED,
    HUB_MODULE_NAME,
    MAX_HOP_COUNT,
    MESSAGE_SEGMENT_TYPES,
    PROTOCOL_ACTION,
    PROTOCOL_HUB_CONTROL,
    PROTOCOL_MESSAGE,
    PROTOCOL_TRACE_PUSH,
    ROUTING_METADATA_KEYS,
    ActionContract,
    ActionPayload,
    MessageParty,
    MessagePayload,
    Packet,
    PacketValidationError,
    action_error,
    action_ok,
    get_hop_count,
    make_action_request,
    make_action_response,
    make_hub_control,
    make_trace_push,
    new_call_id,
    now_ts,
    parse_packet,
    strip_routing_metadata,
    with_hop_count,
)

# 修正宿主机环境中不符合 httpx 解析规则的 NO_PROXY（如 [::1]），
# 避免本工程所有基于 httpx 的服务在启动时直接抛 InvalidURL。
from common.env import sanitize_proxy_env

sanitize_proxy_env()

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
    "PROTOCOL_ACTION",
    "PROTOCOL_HUB_CONTROL",
    "PROTOCOL_MESSAGE",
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
