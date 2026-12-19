"""四个预置原生工具：识图、识音、联网搜索、取网页（执行前统一走 validators）。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus

import httpx

from common.hub_client import HubClient
from common.path_utils import read_bytes

from .validators import ToolInputValidator, ToolValidationError

LOGGER = logging.getLogger("bot_core.native_tools")

MAX_MEDIA_BYTES = 64 * 1024 * 1024
MAX_HTML_BYTES = 8 * 1024 * 1024
PERSONA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$")


class NativeToolError(RuntimeError):
    """原生工具执行失败（非入参校验错误）。"""


class NativeTools:
    def __init__(
        self,
        client: HubClient,
        *,
        model_base_url: str,
        allowed_roots: list[Path],
        allowed_domains: list[str] | None = None,
        web_search_config: dict[str, Any] | None = None,
        vision_config: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.client = client
        self.model_base_url = model_base_url.rstrip("/")
        self.allowed_roots = [Path(root) for root in allowed_roots]
        self.allowed_domains = list(allowed_domains or [])
        self.web_search_config = dict(web_search_config or {})
        self.vision_config = dict(vision_config or {})
        self.timeout = timeout
        self._image_cache: dict[str, bytes] = {}
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False)

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------
    # 媒体读取
    # ------------------------------------------------------------------

    async def _read_attachment(self, handle: str, category: str) -> bytes:
        info = await self.client.call_action("file", "file.info", {"handle": handle}, timeout=15.0)
        if not isinstance(info, dict) or not info.get("ok", False):
            raise NativeToolError(f"文件句柄不可用: {handle}")
        if info.get("type") != category:
            raise NativeToolError(f"附件类型必须是 {category}，实际 {info.get('type')!r}")
        chunk = await self.client.call_action(
            "file", "file.read", {"handle": handle}, timeout=30.0
        )
        if not isinstance(chunk, dict) or not chunk.get("ok", False):
            raise NativeToolError(f"读取附件失败: {handle}")
        content = chunk.get("content")
        if not isinstance(content, str):
            raise NativeToolError("文件模块返回内容非法")
        if chunk.get("type") == "base64":
            try:
                return base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise NativeToolError("附件 base64 解码失败") from exc
        return content.encode("utf-8")

    async def _load_media(self, ref: dict[str, Any], category: str) -> bytes:
        if not isinstance(ref, dict):
            raise ToolValidationError("引用必须是 {type, ref} 对象")
        ref_type = ref.get("type")
        value = ref.get("ref")
        if not isinstance(value, str) or value == "":
            raise ToolValidationError("引用缺少 ref")
        if ref_type == "attachment":
            return await self._read_attachment(value, category)
        if ref_type == "url":
            url = ToolInputValidator.validate_url(value, self.allowed_domains or None)
            try:
                async with self._http.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise NativeToolError(f"下载媒体失败，HTTP {response.status_code}")
                    chunks: list[bytes] = []
                    total = 0
                    async for piece in response.aiter_bytes(256 * 1024):
                        total += len(piece)
                        if total > MAX_MEDIA_BYTES:
                            raise NativeToolError("媒体超过大小上限")
                        chunks.append(piece)
                return b"".join(chunks)
            except httpx.HTTPError as exc:
                raise NativeToolError(f"下载媒体失败: {type(exc).__name__}: {exc}") from exc
        if ref_type == "path":
            path = ToolInputValidator.validate_path(value, self.allowed_roots)
            return await asyncio.to_thread(read_bytes, path)
        raise ToolValidationError(f"不支持的引用类型: {ref_type!r}")

    # ------------------------------------------------------------------
    # 识图 / 识音
    # ------------------------------------------------------------------

    async def recognize_image(self, image_ref: dict[str, Any], ask: str | None = None) -> dict[str, Any]:
        if ask is not None and (not isinstance(ask, str) or ask.strip() == ""):
            raise ToolValidationError("ask 必须是非空字符串或 None")
        cache_key = f"{image_ref.get('type')}:{image_ref.get('ref')}"
        raw = self._image_cache.get(cache_key)
        if raw is None:
            raw = await self._load_media(image_ref, "image")
            self._image_cache[cache_key] = raw
        provider = str(self.vision_config.get("provider") or "local").strip().lower()
        if not bool(self.vision_config.get("enabled", True)):
            raise NativeToolError("识图工具已关闭")
        if provider == "deepseek":
            return await self._recognize_image_deepseek(raw, ask)
        if provider not in ("local", "local_models", "ollama"):
            raise NativeToolError(f"不支持的识图 provider: {provider!r}")
        payload = {"image_b64": base64.b64encode(raw).decode("ascii"), "ask": ask}
        try:
            response = await self._http.post(f"{self.model_base_url}/v1/vision/recognize", json=payload)
        except httpx.HTTPError as exc:
            raise NativeToolError(f"识图服务请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise NativeToolError(f"识图服务返回 {response.status_code}: {response.text[:300]}")
        data = response.json()
        if not isinstance(data, dict):
            raise NativeToolError("识图服务返回结构非法")
        return data

    async def _recognize_image_deepseek(self, raw: bytes, ask: str | None) -> dict[str, Any]:
        api_key = os.environ.get(
            str(self.vision_config.get("api_key_env") or "DSH_LLM_API_KEY"), ""
        ).strip()
        if not api_key:
            raise NativeToolError("DeepSeek 识图缺少 API Key 环境变量")
        base_url = str(
            self.vision_config.get("base_url") or "https://api.deepseek.com/v1"
        ).rstrip("/")
        model = str(self.vision_config.get("model") or "deepseek-flash")
        max_tokens = int(self.vision_config.get("max_tokens", 1500))
        timeout = float(self.vision_config.get("timeout_sec", 120.0))
        mime = self._image_mime(raw)
        image_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        if ask:
            text = f"请根据图片回答这个问题：{ask}\n只输出回答内容，不要输出 JSON。"
        else:
            text = (
                "请分析这张图片，并只输出一个 JSON 对象，字段为："
                '{"description":"整体画面描述","ocr":"图片中可见文字，没有则为空",'
                '"scene":"场景","objects":["主要对象"]}。'
            )
        body = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": text},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }
            ],
            "max_tokens": max_tokens,
        }
        try:
            response = await self._http.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise NativeToolError(f"DeepSeek 识图请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise NativeToolError(f"DeepSeek 识图返回 {response.status_code}: {response.text[:300]}")
        try:
            data = response.json()
        except ValueError as exc:
            raise NativeToolError("DeepSeek 识图返回非 JSON") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        first = choices[0] if isinstance(choices, list) and choices else {}
        message = first.get("message") if isinstance(first, dict) else {}
        content = str((message or {}).get("content") or "").strip()
        if not content:
            raise NativeToolError("DeepSeek 识图返回空内容")
        if ask:
            return {"answer": content}
        parsed = self._parse_vision_json(content)
        if isinstance(parsed, dict):
            objects = parsed.get("objects", [])
            if not isinstance(objects, list):
                objects = [str(objects)] if objects else []
            return {
                "description": str(parsed.get("description") or content),
                "ocr": str(parsed.get("ocr") or ""),
                "scene": str(parsed.get("scene") or ""),
                "objects": objects,
            }
        return {"description": content, "ocr": "", "scene": "", "objects": []}

    @staticmethod
    def _image_mime(raw: bytes) -> str:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            return "image/webp"
        return "image/png"

    @staticmethod
    def _parse_vision_json(content: str) -> dict[str, Any] | None:
        text = content.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:].strip()
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                return None
            try:
                data = json.loads(text[start : end + 1])
            except (TypeError, ValueError):
                return None
        return data if isinstance(data, dict) else None

    async def transcribe_audio(self, audio_ref: dict[str, Any]) -> dict[str, Any]:
        raw = await self._load_media(audio_ref, "audio")
        payload = {"audio_b64": base64.b64encode(raw).decode("ascii"), "format": "auto"}
        try:
            response = await self._http.post(f"{self.model_base_url}/v1/audio/transcribe", json=payload)
        except httpx.HTTPError as exc:
            raise NativeToolError(f"识音服务请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise NativeToolError(f"识音服务返回 {response.status_code}: {response.text[:300]}")
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise NativeToolError("识音服务返回结构非法")
        return data

    # ------------------------------------------------------------------
    # 联网搜索
    # ------------------------------------------------------------------

    async def web_search(
        self,
        query: str,
        limit: int = 5,
        *,
        refine: Callable[[str], Awaitable[str]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or query.strip() == "":
            raise ToolValidationError("query 不能为空")
        if limit < 1 or limit > 20:
            raise ToolValidationError("limit 必须在 1~20 之间")
        keyword = query.strip()
        if len(keyword) > 50:
            if refine is None:
                raise NativeToolError("查询超过 50 字且没有注入关键词提炼器")
            keyword = (await refine(keyword)).strip()
            if keyword == "":
                raise NativeToolError("关键词提炼返回空结果")
        endpoint = self.web_search_config.get("endpoint")
        if not isinstance(endpoint, str) or endpoint == "":
            raise NativeToolError("web_search 未配置搜索引擎 endpoint")
        ToolInputValidator.validate_url(endpoint, self.web_search_config.get("allowed_domains") or None)
        if self.web_search_config.get("provider", "searxng") != "searxng":
            raise NativeToolError(f"不支持的搜索服务 provider: {self.web_search_config.get('provider')!r}")
        url = f"{endpoint}?q={quote_plus(keyword)}&format=json&language=zh-CN"
        try:
            response = await self._http.get(url)
        except httpx.HTTPError as exc:
            raise NativeToolError(f"搜索服务请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise NativeToolError(f"搜索服务返回 {response.status_code}: {response.text[:300]}")
        data = response.json()
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise NativeToolError("搜索服务返回结构非法")
        items = []
        for entry in results[:limit]:
            if not isinstance(entry, dict):
                continue
            items.append(
                {
                    "title": str(entry.get("title", "")),
                    "snippet": str(entry.get("content", "")),
                    "url": str(entry.get("url", "")),
                }
            )
        return {"results": items}

    # ------------------------------------------------------------------
    # 取网页
    # ------------------------------------------------------------------

    async def fetch_url(self, url: str) -> dict[str, Any]:
        current = ToolInputValidator.validate_url(url, self.allowed_domains or None)
        for _ in range(5):
            try:
                response = await self._http.get(current)
            except httpx.HTTPError as exc:
                raise NativeToolError(f"网页抓取失败: {type(exc).__name__}: {exc}") from exc
            if response.is_redirect:
                location = response.headers.get("location", "")
                if not location:
                    raise NativeToolError("重定向缺少 Location")
                current = ToolInputValidator.validate_url(
                    httpx.URL(current).join(location).human_repr(), self.allowed_domains or None
                )
                continue
            if response.status_code >= 400:
                raise NativeToolError(f"网页返回 HTTP {response.status_code}")
            raw = response.content
            if len(raw) > MAX_HTML_BYTES:
                raise NativeToolError("网页超过大小上限")
            html = raw.decode(response.encoding or "utf-8", errors="replace")
            return await asyncio.to_thread(self._extract_html, html, current)
        raise NativeToolError("重定向次数过多")

    @staticmethod
    def _extract_html(html: str, url: str) -> dict[str, Any]:
        try:
            from bs4 import BeautifulSoup
            from readability import Document
        except ImportError as exc:  # pragma: no cover
            raise NativeToolError(f"缺少网页抽取依赖: {exc}") from exc
        document = Document(html)
        title = (document.short_title() or "").strip()
        summary_html = document.summary(html_partial=True)
        soup = BeautifulSoup(summary_html, "lxml")
        content = soup.get_text("\n", strip=True)
        if not content:
            fallback = BeautifulSoup(html, "lxml").get_text("\n", strip=True)
            content = fallback
        if not content:
            raise NativeToolError("网页没有可抽取的正文")
        return {"title": title, "content": content, "url": url}

    # ------------------------------------------------------------------
    # 工具契约
    # ------------------------------------------------------------------

    def contracts(self) -> list[dict[str, Any]]:
        media_ref_schema = {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["attachment", "url", "path"]},
                "ref": {"type": "string"},
            },
            "required": ["type", "ref"],
        }
        return [
            {
                "action_name": "recognize_image",
                "description": "识别图片：不带 ask 返回 {description, ocr, scene, objects}；带 ask 返回 {answer}。",
                "params": {
                    "type": "object",
                    "properties": {
                        "image_ref": media_ref_schema,
                        "ask": {"type": ["string", "null"]},
                    },
                    "required": ["image_ref"],
                },
                "returns": {"type": "object"},
                "permission": "user",
            },
            {
                "action_name": "transcribe_audio",
                "description": "把语音转写为文字，返回 {text, language}。",
                "params": {
                    "type": "object",
                    "properties": {"audio_ref": media_ref_schema},
                    "required": ["audio_ref"],
                },
                "returns": {"type": "object"},
                "permission": "user",
            },
            {
                "action_name": "web_search",
                "description": "联网搜索，返回 [{title, snippet, url}]。",
                "params": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                },
                "returns": {"type": "object"},
                "permission": "user",
            },
            {
                "action_name": "fetch_url",
                "description": "抓取网页并用正文抽取算法返回 {title, content, url}。",
                "params": {
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
                "returns": {"type": "object"},
                "permission": "user",
            },
        ]


__all__ = ["MAX_HTML_BYTES", "MAX_MEDIA_BYTES", "NativeToolError", "NativeTools"]
