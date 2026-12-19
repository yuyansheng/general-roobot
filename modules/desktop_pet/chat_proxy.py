"""本机输入代理：把 dsh-pet 输入框的 /chat 请求转成信包发给 bot。"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Awaitable, Callable

LOGGER = logging.getLogger("desktop_pet.chat_proxy")


class _Handler(BaseHTTPRequestHandler):
    proxy: "ChatProxy"

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/chat":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            text = str(body.get("text", "")).strip()
            attachment = body.get("attachment") if isinstance(body.get("attachment"), dict) else None
        except (ValueError, TypeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        if not text and not attachment:
            self._json(400, {"ok": False, "error": "text 不能为空"})
            return
        future = asyncio.run_coroutine_threadsafe(self.proxy.on_text(text, attachment), self.proxy.loop)
        try:
            count = future.result(timeout=10)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("输入信包发送失败")
            self._json(500, {"ok": False, "error": str(exc)})
            return
        self._json(200, {"ok": True, "count": count})

    def _json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        LOGGER.debug(format, *args)


class ChatProxy:
    def __init__(self, port: int, loop: asyncio.AbstractEventLoop, on_text: Callable[[str, dict[str, Any] | None], Awaitable[int]]) -> None:
        self.port = port
        self.loop = loop
        self.on_text = on_text
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        handler = type("ChatProxyHandler", (_Handler,), {"proxy": self})
        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="desktop-chat-proxy")
        self._thread.start()
        LOGGER.info("桌宠输入代理已监听 http://127.0.0.1:%s/chat", self.port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
