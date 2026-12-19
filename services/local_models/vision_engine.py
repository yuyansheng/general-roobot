"""Qwen2.5-VL 视觉理解引擎：通过本地 Ollama 的 HTTP 接口做识图。

概览模式（``ask is None``）用固定 JSON Schema 提示词，强制模型输出
``{description, ocr, scene, objects}``；追问模式把 ``ask`` 作为问题传给它并返回 ``{"answer": ...}``。
模型进程独立常驻（Ollama），本服务只做请求编排与结果校验，不重复占用显存。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx

LOGGER = logging.getLogger("local_models.vision")

OVERVIEW_PROMPT = (
    "你是图像理解模型。请仔细观察这张图片，只输出一个 JSON 对象，不要输出任何解释或 Markdown。"
    'JSON 必须包含四个字段：{"description": "画面内容的完整描述", '
    '"ocr": "图中出现的文字，没有则为空字符串", '
    '"scene": "场景类型，如 聊天截图/表情包/照片/文档/界面", '
    '"objects": ["画面中的主要物体或元素"]}。'
)

_CODE_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class VisionServiceError(RuntimeError):
    """视觉服务不可用或返回内容非法。"""


class VisionEngine:
    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen2.5vl:7b",
        timeout: float = 120.0,
        max_retries: int = 2,
        keep_alive: str = "5m",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self.keep_alive = keep_alive
        self._client = http_client
        self._owns_client = http_client is None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self.timeout))
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------

    async def ensure_model_available(self, timeout: float | None = None) -> dict[str, Any]:
        """启动自检：确认 Ollama 在线且目标视觉模型已拉取。"""

        client = await self._get_client()
        try:
            response = await client.get(f"{self.base_url}/api/tags", timeout=timeout)
        except httpx.HTTPError as exc:
            raise VisionServiceError(f"Ollama 不可达: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise VisionServiceError(f"Ollama /api/tags 返回 {response.status_code}: {response.text[:300]}")
        payload = response.json()
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            raise VisionServiceError("Ollama /api/tags 返回结构非法")
        names = {str(item.get("name", "")) for item in models if isinstance(item, dict)}
        if self.model not in names:
            raise VisionServiceError(f"Ollama 中不存在视觉模型 {self.model!r}，现有: {sorted(names)}")
        return {"model": self.model, "available": True}

    # ------------------------------------------------------------------

    async def understand(self, image_b64: str, ask: str | None = None) -> dict[str, Any]:
        """执行一次识图。返回概览四字段或 ``{"answer": ...}``。"""

        if not isinstance(image_b64, str) or image_b64 == "":
            raise VisionServiceError("image_b64 不能为空")
        if ask is not None and (not isinstance(ask, str) or ask.strip() == ""):
            raise VisionServiceError("ask 必须是非空字符串或 None")

        overview = ask is None
        prompt = OVERVIEW_PROMPT if overview else f"请根据图片回答问题，只输出答案，不要解释。\n问题：{ask}"
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
            "stream": False,
            "options": {"temperature": 0, "num_predict": 256},
            "keep_alive": self.keep_alive,
        }

        content = await asyncio.to_thread(self._sync_chat, body)
        if overview:
            return self._parse_overview(content)
        answer = content.strip()
        if not answer:
            raise VisionServiceError("视觉模型返回了空的追问答案")
        return {"answer": answer}

    async def _chat(self, body: dict[str, Any]) -> str:
        client = await self._get_client()
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                response = await client.post(f"{self.base_url}/api/chat", json=body)
            except httpx.HTTPError as exc:
                last_error = VisionServiceError(f"视觉推理请求失败: {type(exc).__name__}: {exc}")
            else:
                if response.status_code >= 500:
                    last_error = VisionServiceError(f"视觉推理服务错误 {response.status_code}: {response.text[:300]}")
                elif response.status_code >= 400:
                    raise VisionServiceError(f"视觉推理请求被拒绝 {response.status_code}: {response.text[:300]}")
                else:
                    payload = response.json()
                    message = payload.get("message") if isinstance(payload, dict) else None
                    content = message.get("content") if isinstance(message, dict) else None
                    if not isinstance(content, str):
                        raise VisionServiceError("Ollama 返回结构非法：缺少 message.content")
                    return content
            if attempt < self.max_retries - 1:
                await asyncio.sleep(1.0)
        raise last_error or VisionServiceError("视觉推理失败")

    def _sync_chat(self, body: dict[str, Any]) -> str:
        """Windows 上 Ollama 的 async POST 会挂起，识图固定走同步 HTTP 线程。"""

        import time

        LOGGER.info("vision sync request start model=%s timeout=%s", self.model, self.timeout)
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                with httpx.Client(timeout=httpx.Timeout(self.timeout)) as client:
                    response = client.post(f"{self.base_url}/api/chat", json=body)
                LOGGER.info("vision sync response status=%s", response.status_code)
            except httpx.HTTPError as exc:
                last_error = VisionServiceError(f"vision request failed: {type(exc).__name__}: {exc}")
            else:
                if response.status_code >= 500:
                    last_error = VisionServiceError(f"vision service error {response.status_code}: {response.text[:300]}")
                elif response.status_code >= 400:
                    raise VisionServiceError(f"vision request rejected {response.status_code}: {response.text[:300]}")
                else:
                    payload = response.json()
                    message = payload.get("message") if isinstance(payload, dict) else None
                    content = message.get("content") if isinstance(message, dict) else None
                    if not isinstance(content, str):
                        raise VisionServiceError("Ollama response missing message.content")
                    return content
            if attempt < self.max_retries - 1:
                time.sleep(1.0)
        raise last_error or VisionServiceError("vision request failed")

    @staticmethod
    def _parse_overview(content: str) -> dict[str, Any]:
        text = _CODE_FENCE.sub("", content.strip()).strip()
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                raise VisionServiceError(f"视觉模型未返回 JSON: {content[:300]!r}")
            try:
                payload = json.loads(text[start : end + 1])
            except json.JSONDecodeError as exc:
                raise VisionServiceError(f"视觉模型返回的 JSON 无法解析: {content[:300]!r}") from exc
        if not isinstance(payload, dict):
            raise VisionServiceError("视觉模型返回的 JSON 顶层必须是对象")

        description = payload.get("description", "")
        if not isinstance(description, str) or description.strip() == "":
            raise VisionServiceError("视觉模型返回缺少 description 字段")
        ocr = payload.get("ocr", "")
        scene = payload.get("scene", "")
        objects = payload.get("objects", [])
        if ocr is None:
            ocr = ""
        if not isinstance(ocr, str):
            ocr = str(ocr)
        if scene is None:
            scene = ""
        if not isinstance(scene, str):
            scene = str(scene)
        if objects is None:
            objects = []
        if not isinstance(objects, list):
            objects = [objects]
        normalized_objects: list[Any] = []
        for item in objects:
            if isinstance(item, (str, int, float, bool, dict)):
                normalized_objects.append(item)
            else:
                normalized_objects.append(str(item))
        return {
            "description": description.strip(),
            "ocr": ocr,
            "scene": scene,
            "objects": normalized_objects,
        }


__all__ = ["OVERVIEW_PROMPT", "VisionEngine", "VisionServiceError"]
