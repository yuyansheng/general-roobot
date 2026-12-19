"""OneBot v11 事件前置过滤。"""

from __future__ import annotations

from typing import Any


def should_drop(event: dict[str, Any], self_ids: set[str], filter_config: dict[str, Any]) -> bool:
    post_type = event.get("post_type")
    if post_type == "meta_event":
        return True
    if filter_config.get("self_echo", True):
        sender = event.get("sender") or {}
        user_id = str(event.get("user_id") or sender.get("user_id") or "")
        if user_id and user_id in self_ids:
            return True
    if filter_config.get("system_msg", True):
        if post_type == "notice" and event.get("notice_type") in ("group_increase", "group_decrease", "group_admin"):
            return True
        if event.get("sub_type") == "system":
            return True
    if filter_config.get("pure_emoji", False) and post_type == "message":
        message = event.get("message") or []
        if message and all(segment.get("type") == "face" for segment in message if isinstance(segment, dict)):
            return True
    return False


__all__ = ["should_drop"]
