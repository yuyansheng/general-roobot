"""OneBot v11 反向 WebSocket 服务端：多账号连接、事件接收与 API 请求-回执配对。"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed

LOGGER = logging.getLogger("qq_sdk.onebot")

EventHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


class OneBotError(RuntimeError):
    """OneBot 连接或 API 调用失败。"""


class OneBotServer:
    def __init__(self, host: str, port: int, path: str, on_event: EventHandler) -> None:
        self.host = host
        self.port = port
        self.path = path
        self.on_event = on_event
        self.active_bots: dict[str, Any] = {}
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._server: Any = None
        self._event_queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        self._event_worker: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._server = await websockets.serve(
            self._handler,
            self.host,
            self.port,
            ping_interval=None,
            max_size=16 * 1024 * 1024,
        )
        self._event_worker = asyncio.create_task(self._dispatch_events())
        LOGGER.info("OneBot 反向 WS 监听 ws://%s:%s%s", self.host, self.port, self.path)

    async def stop(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._event_worker is not None:
            self._event_worker.cancel()
            try:
                await self._event_worker
            except asyncio.CancelledError:
                pass
            self._event_worker = None

    @property
    def bound_port(self) -> int:
        if self._server is None:
            return self.port
        return int(self._server.sockets[0].getsockname()[1])

    async def _handler(self, websocket: Any) -> None:
        request = getattr(websocket, "request", None)
        headers = request.headers if request is not None else {}
        self_id = str(headers.get("X-Self-ID", "") or "")
        if not self_id:
            await websocket.close(code=1008, reason="missing X-Self-ID")
            return
        self.active_bots[self_id] = websocket
        LOGGER.info("OneBot 账号上线: %s", self_id)
        try:
            async for raw in websocket:
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(event, dict):
                    continue
                echo = event.get("echo")
                if echo is not None and echo in self._pending:
                    future = self._pending.pop(echo)
                    if not future.done():
                        future.set_result(event)
                    continue
                await self._event_queue.put((self_id, event))
        except ConnectionClosed:
            LOGGER.debug("OneBot 连接已关闭")
        finally:
            self.active_bots.pop(self_id, None)
            LOGGER.info("OneBot 账号下线: %s", self_id)

    async def _dispatch_events(self) -> None:
        """独立消费事件，保证接收循环能继续读入 call_api 的回执。"""

        while True:
            self_id, event = await self._event_queue.get()
            try:
                await self.on_event(self_id, event)
            except Exception:  # noqa: BLE001
                LOGGER.exception("处理 OneBot 事件失败")
            finally:
                self._event_queue.task_done()

    async def call_api(self, self_id: str, action: str, params: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        websocket = self.active_bots.get(self_id)
        if websocket is None:
            raise OneBotError(f"账号 {self_id} 不在线")
        echo = uuid.uuid4().hex
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        try:
            await websocket.send(json.dumps({"action": action, "params": params, "echo": echo}))
            response = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise OneBotError(f"OneBot API {action} 超时") from exc
        finally:
            self._pending.pop(echo, None)
        if response.get("status") == "failed" or response.get("retcode") not in (0, None):
            raise OneBotError(f"OneBot API {action} 失败: {response}")
        return response.get("data") or {}


__all__ = ["OneBotError", "OneBotServer"]
