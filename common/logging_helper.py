"""把运行事件封装成 ``log.write`` 动作推给日志模块的辅助器。

日志是运行事件通道，不属于业务留痕（业务留痕由数据流转中心自动推副本给 data）。
日志失败绝不能反过来影响业务：日志模块不在线时退化为本进程标准日志，并保留
warning 级别提示，不做任何伪装成功。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

LOGGER = logging.getLogger("common.logging_helper")

LOG_LEVELS: tuple[str, ...] = ("debug", "info", "warn", "error")


class LogPayloadError(ValueError):
    """日志入参不合法。"""


def build_log_payload(level: str, message: str, tags: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """构造 ``log.write`` 的入参并做最小校验。"""

    normalized_level = level.lower().strip()
    if normalized_level not in LOG_LEVELS:
        raise LogPayloadError(f"日志级别必须是 {LOG_LEVELS} 之一: {level!r}")
    if not isinstance(message, str) or message == "":
        raise LogPayloadError("日志内容不能为空")
    normalized_tags: dict[str, str] = {}
    for key, value in dict(tags or {}).items():
        if not isinstance(key, str) or key == "":
            raise LogPayloadError(f"tag 键必须是非空字符串: {key!r}")
        if isinstance(value, (dict, list, tuple, set)):
            raise LogPayloadError(f"tag 值必须是标量: {key!r}={value!r}")
        normalized_tags[key] = "" if value is None else str(value)
    return {"level": normalized_level, "tags": normalized_tags, "message": message}


class LogEmitter:
    """模块内共享的日志发送器（一个模块一个实例即可）。"""

    def __init__(
        self,
        client: Any,
        module_name: str,
        default_tags: Mapping[str, Any] | None = None,
        *,
        log_module: str = "log",
        timeout: float = 5.0,
    ) -> None:
        self._client = client
        self.module_name = module_name
        self._default_tags = dict(default_tags or {})
        self._log_module = log_module
        self._timeout = timeout
        self._local = logging.getLogger(f"module.{module_name}")

    async def write(
        self,
        level: str,
        message: str,
        tags: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> str | None:
        """写一条日志，返回 log_id；日志模块不可达时返回 None 并写本地日志。"""

        merged_tags = {**self._default_tags, **dict(tags or {})}
        try:
            payload = build_log_payload(level, message, merged_tags)
        except LogPayloadError:
            # 日志本身的入参错误不能中断业务：退回本地记录，明确标出原始错误。
            self._local.error("日志入参非法，已退化为本地日志: level=%r tags=%r message=%r", level, merged_tags, message)
            return None

        try:
            result = await self._client.call_action(
                self._log_module,
                "log.write",
                payload,
                timeout=self._timeout if timeout is None else timeout,
            )
        except Exception as exc:  # noqa: BLE001 - 日志通道故障不得影响调用方
            self._local.warning("日志模块不可用，已退化为本地日志: %s", exc)
            self._emit_local(payload)
            return None

        if not isinstance(result, dict) or not result.get("ok", False):
            self._local.warning("日志模块拒绝写入，已退化为本地日志: %r", result)
            self._emit_local(payload)
            return None
        log_id = result.get("log_id")
        return log_id if isinstance(log_id, str) else None

    def _emit_local(self, payload: dict[str, Any]) -> None:
        level = payload["level"]
        numeric = {"debug": logging.DEBUG, "info": logging.INFO, "warn": logging.WARNING, "error": logging.ERROR}[level]
        self._local.log(numeric, "%s | tags=%r", payload["message"], payload["tags"])

    async def debug(self, message: str, tags: Mapping[str, Any] | None = None) -> str | None:
        return await self.write("debug", message, tags)

    async def info(self, message: str, tags: Mapping[str, Any] | None = None) -> str | None:
        return await self.write("info", message, tags)

    async def warn(self, message: str, tags: Mapping[str, Any] | None = None) -> str | None:
        return await self.write("warn", message, tags)

    async def error(self, message: str, tags: Mapping[str, Any] | None = None) -> str | None:
        return await self.write("error", message, tags)


__all__ = ["LOG_LEVELS", "LogEmitter", "LogPayloadError", "build_log_payload"]
