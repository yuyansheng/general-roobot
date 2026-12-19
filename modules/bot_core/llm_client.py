"""通用 OpenAI Chat Completions 兼容客户端：场景路由、工具名映射、自动计费。"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

LOGGER = logging.getLogger("bot_core.llm")

LIGHT_SCENES = {
    "spontaneous_thought",
    "memory_extract",
    "profile_merge_split",
    "session_compress",
}
TERMINAL_SEND_ACTIONS = {
    "say",
    "send_media",
    "send_emoji",
    "send_file",
    "desktop_whisper",
    "qq_sdk.say",
    "qq_sdk.send_media",
    "qq_sdk.send_emoji",
    "qq_sdk.send_file",
    "desktop_pet.desktop_whisper",
}
_ILLEGAL_NAME = re.compile(r"[^a-zA-Z0-9_-]")


class LLMError(RuntimeError):
    """大模型调用失败（网络、限流、返回结构非法）。"""


def sanitize_tool_name(name: str) -> str:
    """OpenAI/DeepSeek 函数名只允许 [a-zA-Z0-9_-]，点号映射为双下划线。"""

    return _ILLEGAL_NAME.sub("_", str(name).replace(".", "__"))


def restore_tool_name(name: str) -> str:
    return str(name).replace("__", ".")


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


class LLMClient:
    def __init__(
        self,
        base_url: str,
        model: str | None = None,
        *,
        main_model: str | None = None,
        light_model: str | None = None,
        api_key: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        retry_backoff_sec: tuple[float, ...] = (1.0, 2.0, 4.0),
        http_client: httpx.AsyncClient | None = None,
        extra_headers: dict[str, str] | None = None,
        budget_tracker: Any | None = None,
    ) -> None:
        if not isinstance(base_url, str) or base_url == "":
            raise LLMError("大模型 base_url 不能为空")
        self.base_url = base_url.rstrip("/")
        self.main_model = main_model or model or ""
        self.light_model = light_model or model or self.main_model
        if not self.main_model or not self.light_model:
            raise LLMError("必须配置 main_model/light_model（或 model）")
        self.model = self.main_model
        self.api_key = api_key
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff = retry_backoff_sec or (1.0,)
        self.budget_tracker = budget_tracker
        self._client = http_client
        self._owns_client = http_client is None
        self._extra_headers = dict(extra_headers or {})

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self.timeout))
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self._extra_headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @staticmethod
    def _backoff(index: int, values: tuple[float, ...]) -> float:
        return float(values[min(index, len(values) - 1)])

    def model_for_scene(self, scene: str) -> str:
        return self.light_model if scene in LIGHT_SCENES else self.main_model

    @staticmethod
    def _prepare_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        prepared: list[dict[str, Any]] = []
        for message in copy.deepcopy(messages):
            if not isinstance(message, dict):
                raise LLMError("messages 的每一项必须是对象")
            if message.get("role") == "assistant":
                if message.get("content") is None:
                    message["content"] = ""
                calls = message.get("tool_calls")
                if isinstance(calls, list):
                    for call in calls:
                        function = call.get("function") if isinstance(call, dict) else None
                        if isinstance(function, dict) and isinstance(function.get("name"), str):
                            function["name"] = sanitize_tool_name(function["name"])
            prepared.append(message)
        return prepared

    @staticmethod
    def _prepare_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if not tools:
            return None
        prepared = copy.deepcopy(tools)
        for tool in prepared:
            function = tool.get("function") if isinstance(tool, dict) else None
            if isinstance(function, dict) and isinstance(function.get("name"), str):
                function["name"] = sanitize_tool_name(function["name"])
        return prepared

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        scene: str = "external_message",
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = 2048,
        ref: str | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        if not isinstance(messages, list) or not messages:
            raise LLMError("messages 必须是非空数组")
        if not isinstance(scene, str) or scene == "":
            raise LLMError("scene 不能为空")
        model = self.model_for_scene(scene)
        body: dict[str, Any] = {
            "model": model,
            "messages": self._prepare_messages(messages),
            "temperature": float(temperature),
            "stream": False,
        }
        prepared_tools = self._prepare_tools(tools)
        if prepared_tools:
            body["tools"] = prepared_tools
            body["tool_choice"] = "auto"
        if max_tokens is not None:
            body["max_tokens"] = int(max_tokens)
        if response_format is not None:
            body["response_format"] = response_format

        client = await self._get_client()
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=body,
                )
            except httpx.HTTPError as exc:
                last_error = LLMError(f"大模型请求失败: {type(exc).__name__}: {exc}")
            else:
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = LLMError(f"大模型服务返回 {response.status_code}: {response.text[:300]}")
                elif response.status_code >= 400:
                    raise LLMError(f"大模型请求被拒绝 {response.status_code}: {response.text[:300]}")
                else:
                    parsed = self._parse(response.json(), messages, model)
                    self._record_billing(parsed, scene, ref)
                    return parsed
            if attempt < self.max_retries - 1:
                await asyncio.sleep(self._backoff(attempt, self.retry_backoff))
        raise last_error or LLMError("大模型调用失败")

    def _record_billing(self, response: LLMResponse, scene: str, ref: str | None) -> None:
        if self.budget_tracker is None:
            return
        try:
            self.budget_tracker.record(
                response.model,
                response.input_tokens,
                response.output_tokens,
                scene=scene,
                ref=ref,
                cache_hit_tokens=response.cache_hit_tokens,
                cache_miss_tokens=response.cache_miss_tokens,
            )
        except TypeError:
            self.budget_tracker.record(
                response.model,
                response.input_tokens,
                response.output_tokens,
                scene=scene,
                ref=ref,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("费用记录失败: %s", exc)
            raise

    def _parse(self, data: Any, messages: list[dict[str, Any]], model: str) -> LLMResponse:
        if not isinstance(data, dict):
            raise LLMError("大模型返回不是 JSON 对象")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("大模型返回缺少 choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise LLMError("大模型返回缺少 message")
        content = message.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise LLMError("大模型返回的 content 必须是字符串")
        usage = data.get("usage") or {}
        input_tokens = int(usage.get("prompt_tokens", 0) or 0)
        output_tokens = int(usage.get("completion_tokens", 0) or 0)
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cache_hit_tokens = int(usage.get("prompt_cache_hit_tokens") or details.get("cached_tokens") or 0)
        cache_miss_tokens = int(usage.get("prompt_cache_miss_tokens") or max(0, input_tokens - cache_hit_tokens))
        if input_tokens <= 0:
            input_tokens = max(1, len(json.dumps(messages, ensure_ascii=False)) // 4)
        if output_tokens <= 0:
            output_tokens = max(1, len(content) // 4)
        calls: list[dict[str, Any]] = []
        for item in message.get("tool_calls") or []:
            if not isinstance(item, dict):
                continue
            function = item.get("function") if isinstance(item.get("function"), dict) else {}
            raw_name = function.get("name")
            if not isinstance(raw_name, str) or raw_name == "":
                continue
            raw_args = function.get("arguments") or "{}"
            if isinstance(raw_args, str):
                try:
                    arguments = json.loads(raw_args)
                except ValueError as exc:
                    raise LLMError(f"tool_call arguments 不是合法 JSON: {raw_args!r}") from exc
            else:
                arguments = raw_args
            if not isinstance(arguments, dict):
                raise LLMError("tool_call arguments 必须是 JSON 对象")
            calls.append({"id": str(item.get("id", "")), "name": restore_tool_name(raw_name), "arguments": arguments})
        return LLMResponse(
            content=content,
            tool_calls=calls,
            model=str(data.get("model") or model),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_hit_tokens=cache_hit_tokens,
            cache_miss_tokens=cache_miss_tokens,
            raw=data,
        )


def parse_tool_arguments(call: dict[str, Any]) -> dict[str, Any]:
    """兼容旧调用：从 OpenAI 风格 tool_call 解析 arguments。"""

    function = call.get("function") if isinstance(call, dict) else None
    if not isinstance(function, dict):
        raise LLMError("tool_call 缺少 function")
    raw = function.get("arguments") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise LLMError(f"tool_call arguments 不是合法 JSON: {raw!r}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("tool_call arguments 必须是 JSON 对象")
    return parsed


__all__ = [
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "LIGHT_SCENES",
    "TERMINAL_SEND_ACTIONS",
    "parse_tool_arguments",
    "restore_tool_name",
    "sanitize_tool_name",
]
