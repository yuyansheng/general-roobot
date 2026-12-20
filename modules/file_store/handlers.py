"""文件模块动作分发：附件 CAS 存取、读写改列删与元数据查询。"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlparse

import httpx

from common.hub_client import HubClient
from common.packet import action_ok

from .storage import FileStore

MAX_FETCH_BYTES = 128 * 1024 * 1024


def _check_url(url: str) -> str:
    if not isinstance(url, str) or url == "":
        raise ValueError("url 不能为空")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("url 只允许 http/https 协议")
    if not parsed.hostname:
        raise ValueError("url 缺少主机名")
    return url


def register_actions(client: HubClient, store: FileStore) -> None:
    @client.register_action(
        "file.store",
        "按 SHA256 内容寻址存入附件（base64 内容），相同内容复用同一句柄并增加引用计数。",
        params={
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "base64 编码的二进制内容"},
                "type": {"type": "string", "enum": ["image", "audio", "video", "document"]},
                "name": {"type": "string"},
            },
            "required": ["content", "type", "name"],
        },
        returns={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}, "handle": {"type": "string"}},
        },
    )
    async def _store(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.store, payload.get("content", ""), payload.get("type", ""), payload.get("name", "")
        )
        return action_ok(**result)

    @client.register_action(
        "file.fetch",
        "从外部 URL 下载文件并按 SHA256 去重入库，返回句柄。",
        params={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "type": {"type": "string", "enum": ["image", "audio", "video", "document"]},
                "name": {"type": "string"},
            },
            "required": ["url", "type"],
        },
        returns={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}, "handle": {"type": "string"}},
        },
    )
    async def _fetch(payload: dict[str, Any]) -> dict[str, Any]:
        url = _check_url(payload.get("url", ""))
        category = payload.get("type", "")
        name = payload.get("name") or urlparse(url).path.rsplit("/", 1)[-1] or "download"
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), follow_redirects=True) as http:
            async with http.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise ValueError(f"下载失败，HTTP {response.status_code}")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes(1024 * 256):
                    total += len(chunk)
                    if total > MAX_FETCH_BYTES:
                        raise ValueError(f"下载内容超过上限 {MAX_FETCH_BYTES} 字节")
                    chunks.append(chunk)
        handle = await asyncio.to_thread(store.fetch_bytes, b"".join(chunks), category, name)
        return action_ok(handle=handle)

    @client.register_action(
        "file.info",
        "查询文件句柄的类型、大小、本地路径等工作区元数据。",
        params={"type": "object", "properties": {"handle": {"type": "string"}}, "required": ["handle"]},
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "handle": {"type": "string"},
                "local_path": {"type": "string"},
                "type": {"type": "string"},
                "name": {"type": "string"},
                "size": {"type": "integer"},
            },
        },
    )
    async def _info(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(store.info, payload.get("handle", ""))
        return action_ok(**result)

    @client.register_action(
        "file.convert",
        "把工作区中的 Word(.docx) 转换为 PDF，保留段落对齐、首行缩进等版式；需要 Word 转 PDF 时优先使用本动作，不要用 exec_code 调外部转换器。",
        params={
            "type": "object",
            "properties": {
                "handle": {"type": "string", "description": "源 .docx 文件句柄"},
                "path": {"type": "string", "description": "输出工作区路径；省略时使用源文件名并将扩展名改为 .pdf"},
                "format": {"type": "string", "enum": ["pdf"], "default": "pdf"},
            },
            "required": ["handle"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "handle": {"type": "string"},
                "path": {"type": "string"},
            },
        },
    )
    async def _convert(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.convert,
            payload.get("handle", ""),
            payload.get("path"),
            payload.get("format", "pdf"),
        )
        return action_ok(**result)

    @client.register_action(
        "file.format_docx",
        "调整 Word 文档版式：题目居中加粗、正文首行缩进、字号与行距。默认按标准作文格式处理，"
        "可直接作用于已有 .docx，不需要重新生成内容。",
        params={
            "type": "object",
            "properties": {
                "handle": {"type": "string", "description": "源 .docx 文件句柄"},
                "path": {"type": "string", "description": "输出工作区路径；省略时覆盖源工作区文件"},
                "title_center": {"type": "boolean", "default": True},
                "first_line_indent_chars": {"type": "number", "default": 2},
                "title_font_size": {"type": "number", "default": 16},
                "body_font_size": {"type": "number", "default": 12},
                "line_spacing": {"type": "number", "default": 1.5},
            },
            "required": ["handle"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "handle": {"type": "string"},
                "path": {"type": "string"},
            },
        },
    )
    async def _format_docx(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.format_docx,
            payload.get("handle", ""),
            payload.get("path"),
            title_center=bool(payload.get("title_center", True)),
            first_line_indent_chars=float(payload.get("first_line_indent_chars", 2)),
            title_font_size=float(payload.get("title_font_size", 16)),
            body_font_size=float(payload.get("body_font_size", 12)),
            line_spacing=float(payload.get("line_spacing", 1.5)),
        )
        return action_ok(**result)

    @client.register_action(
        "file.read",
        "读取文件内容；文本返回字符串，二进制返回 base64，可分段读取。",
        params={
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "offset": {"type": ["integer", "null"]},
                "length": {"type": ["integer", "null"]},
            },
            "required": ["handle"],
        },
        returns={
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "content": {"type": "string"},
                "type": {"type": "string"},
                "name": {"type": "string"},
                "size": {"type": "integer"},
            },
        },
    )
    async def _read(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.read, payload.get("handle", ""), payload.get("offset"), payload.get("length")
        )
        return action_ok(**result)

    @client.register_action(
        "file.write",
        "在工作区创建/覆盖文本文件（format=text），或把 content 作为正文生成 PDF/Word 文档（format=pdf/docx，path 会自动补上 .pdf/.docx 扩展名）；返回新句柄。",
        params={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "工作区内相对路径"},
                "content": {"type": "string", "description": "text 模式的正文；pdf/docx 模式作为文档正文"},
                "handle": {"type": "string"},
                "format": {
                    "type": "string",
                    "enum": ["text", "pdf", "docx"],
                    "description": "输出格式，默认 text；pdf/docx 需要提供 path，不能与 handle 同用",
                },
            },
        },
        returns={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}, "handle": {"type": "string"}},
        },
    )
    async def _write(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.write,
            payload.get("content", ""),
            payload.get("path"),
            payload.get("handle"),
            payload.get("format", "text"),
        )
        return action_ok(**result)

    @client.register_action(
        "file.edit",
        "对文本文件做唯一定位替换，原样保持 UTF-8 编码。",
        params={
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
            },
            "required": ["handle", "old_text", "new_text"],
        },
        returns={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}},
        },
    )
    async def _edit(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(
            store.edit,
            payload.get("handle", ""),
            payload.get("old_text", ""),
            payload.get("new_text", ""),
        )
        return {"ok": True, "status": result["status"]}

    @client.register_action(
        "file.list",
        "列出工作区目录下的文件（含句柄、名称、类型、大小、更新时间）。path 省略、空串、.、/ 都表示工作区根目录。",
        params={"type": "object", "properties": {"path": {"type": "string", "description": "工作区相对目录；省略表示根目录"}}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "files": {"type": "array"}}},
    )
    async def _list(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(store.list_dir, payload.get("path"))
        return action_ok(**result)

    @client.register_action(
        "file.delete",
        "释放一次文件引用；引用计数归零时物理删除。",
        params={"type": "object", "properties": {"handle": {"type": "string"}}, "required": ["handle"]},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "status": {"type": "string"}}},
    )
    async def _delete(payload: dict[str, Any]) -> dict[str, Any]:
        result = await asyncio.to_thread(store.delete, payload.get("handle", ""))
        return action_ok(**result)


__all__ = ["MAX_FETCH_BYTES", "register_actions"]
