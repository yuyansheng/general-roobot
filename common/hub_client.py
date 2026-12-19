"""通用模块端 WebSocket 客户端 SDK。

所有独立进程模块都用它连接数据流转中心，统一处理：模块注册、心跳、断线指数退避重连、
动作契约登记与 ``list_actions`` 自动应答、请求-回喂 ``call_id`` 异步配对、单向动作不回喂、
动态协议注册与子编号本地持久化。

依赖方向：只允许 import ``common.*`` 与第三方库，严禁 import hub/modules/bot_core/sdks/services。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from common.packet import (
    ACTION_KIND_RESPONSE,
    ERROR_BAD_PAYLOAD,
    ERROR_EXECUTION_FAILED,
    ERROR_PERMISSION_DENIED,
    HUB_MODULE_NAME,
    PROTOCOL_ACTION,
    PROTOCOL_HUB_CONTROL,
    PROTOCOL_MESSAGE,
    PROTOCOL_TRACE_PUSH,
    ActionContract,
    ActionPayload,
    MessagePayload,
    Packet,
    PacketValidationError,
    action_error,
    action_ok,
    make_action_request,
    make_action_response,
    make_hub_control,
    new_call_id,
    now_ts,
    parse_packet,
    strip_routing_metadata,
)

LOGGER = logging.getLogger("common.hub_client")

DEFAULT_HUB_URL = os.environ.get("DSH_HUB_URL", "ws://127.0.0.1:18790")

MessageCallback = Callable[[Packet], Awaitable[None] | None]
TraceCallback = Callable[[Packet], Awaitable[None] | None]
ProtocolCallback = Callable[[Packet], Awaitable[None] | None]
ActionHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None] | dict[str, Any] | None]


class HubClientError(RuntimeError):
    """HubClient 相关错误的基类。"""


class HubNotConnectedError(HubClientError):
    """尚未连接到数据流转中心。"""


class HubRegistrationError(HubClientError):
    """模块注册被中心拒绝（通常是模块重名）。"""


class HubCallError(HubClientError):
    """一次动作调用的失败。``error_kind`` 对齐动作协议错误三分类。"""

    def __init__(self, message: str, *, error_kind: str = ERROR_EXECUTION_FAILED) -> None:
        super().__init__(message)
        self.error_kind = error_kind


class HubUnreachableError(HubCallError):
    """目标模块不存在或已下线（中心回发 unreachable 反馈）。"""


class HubTimeoutError(HubCallError):
    """等待动作回喂超时。"""


class HubDisconnectedError(HubCallError):
    """等待回喂期间与中心的连接断开。"""


class HubClient:
    """模块侧 WebSocket 客户端。一个进程一个实例，生命周期与进程一致。"""

    def __init__(
        self,
        module_name: str,
        description: str,
        hub_url: str = DEFAULT_HUB_URL,
        trace_subscriber: bool = False,
        *,
        heartbeat_interval_sec: float = 5.0,
        reconnect_backoff_sec: Sequence[float] = (1.0, 2.0, 4.0),
        request_timeout_sec: float = 30.0,
        max_message_bytes: int = 32 * 1024 * 1024,
        protocol_store_path: str | Path | None = None,
    ) -> None:
        # 模块名合法性由 Packet 校验兜底，这里提前给出更明确的错误。
        Packet(type=PROTOCOL_HUB_CONTROL, from_module=module_name, to_module=None, payload={}, timestamp=now_ts())
        self.module_name = module_name
        self.description = description
        self.hub_url = hub_url
        self.trace_subscriber = trace_subscriber
        self._heartbeat_interval = float(heartbeat_interval_sec)
        self._hub_heartbeat_timeout = 15.0
        self._reconnect_backoff = tuple(float(value) for value in reconnect_backoff_sec) or (1.0, 2.0, 4.0)
        self._request_timeout = float(request_timeout_sec)
        self._max_message_bytes = int(max_message_bytes)

        self._actions: dict[str, ActionContract] = {}
        self._action_handlers: dict[str, ActionHandler] = {}
        self._remote_contracts: dict[tuple[str, str], dict[str, Any] | None] = {}
        self._protocol_handlers: dict[str, list[ProtocolCallback]] = {}
        self._message_callbacks: list[MessageCallback] = []
        self._trace_callbacks: list[TraceCallback] = []
        self._control_callbacks: list[MessageCallback] = []

        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        self._ready = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._handler_tasks: set[asyncio.Task[Any]] = set()
        self._callback_tasks: set[asyncio.Task[Any]] = set()
        self._registration_error: HubRegistrationError | None = None
        self._known_modules: dict[str, str] = {}

        self._protocol_store_path = Path(protocol_store_path) if protocol_store_path else None
        self._protocol_sub_ids: dict[str, int] = self._load_protocol_sub_ids()

        self._register_builtin_actions()

    # ------------------------------------------------------------------
    # 动作契约登记
    # ------------------------------------------------------------------

    def _register_builtin_actions(self) -> None:
        self.register_action(
            "list_actions",
            "列出本模块支持的全部动作契约。",
            params={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            returns={
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "actions": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["ok", "actions"],
            },
            permission="public",
        )(self._handle_list_actions)

    def register_action(
        self,
        action_name: str,
        description: str,
        params: Mapping[str, Any] | None = None,
        returns: Mapping[str, Any] | None = None,
        permission: str = "user",
    ) -> Callable[[ActionHandler], ActionHandler]:
        """登记一个动作契约与处理器（装饰器形式）。"""

        contract = ActionContract(
            action_name=action_name,
            description=description,
            params=dict(params or {"type": "object", "properties": {}}),
            returns=None if returns is None else dict(returns),
            permission=permission,
        )

        def decorator(handler: ActionHandler) -> ActionHandler:
            if not callable(handler):
                raise TypeError("动作处理器必须可调用")
            if action_name in self._actions:
                raise ValueError(f"动作重复登记: {action_name}")
            self._actions[action_name] = contract
            self._action_handlers[action_name] = handler
            return handler

        return decorator

    def list_registered_actions(self) -> list[dict[str, Any]]:
        """返回本模块已登记的动作契约清单（``list_actions`` 的出参格式）。"""

        return [contract.model_dump(mode="python") for contract in self._actions.values()]

    async def _handle_list_actions(self, payload: dict[str, Any]) -> dict[str, Any]:
        # 入参为空对象；非空入参属于参数错误，直接回喂 bad_payload。
        if payload:
            raise _ActionFailure(ERROR_BAD_PAYLOAD, "list_actions 不接受任何入参")
        return action_ok(actions=self.list_registered_actions())

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._ready.is_set() and not self._stopping

    @property
    def known_modules(self) -> dict[str, str]:
        return dict(self._known_modules)

    async def start(self, *, timeout: float = 30.0) -> None:
        """启动客户端并等待首次注册成功。"""

        if self._supervisor_task is not None and not self._supervisor_task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._stopping = False
        self._ready.clear()
        self._supervisor_task = self._loop.create_task(self._supervise(), name=f"hub-client-{self.module_name}")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await self.stop()
            raise HubNotConnectedError(f"连接数据流转中心超时: {self.hub_url}") from exc
        if self._registration_error is not None:
            error = self._registration_error
            await self.stop()
            raise error

    async def stop(self) -> None:
        """发送注销信包、取消后台协程并关闭连接。"""

        if self._stopping:
            return
        self._stopping = True
        ws = self._ws
        if ws is not None and self._ready.is_set():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    ws.send(
                        make_hub_control(self.module_name, "unregister", {}, to_module=HUB_MODULE_NAME).to_json()
                    ),
                    timeout=2.0,
                )
        self._ready.clear()
        tasks = [task for task in (self._recv_task, self._heartbeat_task, self._supervisor_task) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in list(self._handler_tasks):
            task.cancel()
        if self._handler_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*self._handler_tasks, return_exceptions=True)
        self._handler_tasks.clear()
        self._fail_all_pending(HubDisconnectedError("客户端已停止", error_kind=ERROR_EXECUTION_FAILED))
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        self._ws = None
        self._recv_task = None
        self._heartbeat_task = None
        self._supervisor_task = None

    async def _supervise(self) -> None:
        assert self._loop is not None
        backoff_index = 0
        while not self._stopping:
            try:
                websocket = await websockets.connect(
                    self.hub_url,
                    ping_interval=None,
                    close_timeout=2.0,
                    max_size=self._max_message_bytes,
                    open_timeout=10.0,
                )
                try:
                    await self._register(websocket)
                except BaseException:
                    with contextlib.suppress(Exception):
                        await websocket.close()
                    raise
                self._ws = websocket
                self._ready.set()
                backoff_index = 0
                LOGGER.info("模块 %s 已连接数据流转中心 %s", self.module_name, self.hub_url)
                self._recv_task = self._loop.create_task(self._recv_loop(websocket), name=f"hub-recv-{self.module_name}")
                self._heartbeat_task = self._loop.create_task(
                    self._heartbeat_loop(websocket), name=f"hub-heartbeat-{self.module_name}"
                )
                done, pending = await asyncio.wait(
                    {self._recv_task, self._heartbeat_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                for task in pending:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                for task in done:
                    exception = task.exception()
                    if exception is not None and not isinstance(exception, ConnectionClosed):
                        LOGGER.warning("模块 %s 与中心通信中断: %s", self.module_name, exception)
                self._recv_task = None
                self._heartbeat_task = None
                self._ready.clear()
                self._ws = None
                self._fail_all_pending(HubDisconnectedError("与数据流转中心连接断开"))
                if self._stopping:
                    break
                delay = self._backoff(backoff_index)
                backoff_index += 1
                LOGGER.info("模块 %s 将在 %.1f 秒后重连中心", self.module_name, delay)
                await asyncio.sleep(delay)
            except HubRegistrationError as exc:
                self._registration_error = exc
                self._ready.set()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 重连是常驻职责，任何连接异常都必须退避重试
                self._ready.clear()
                self._ws = None
                if self._stopping:
                    break
                delay = self._backoff(backoff_index)
                backoff_index += 1
                LOGGER.warning("模块 %s 连接中心失败(%s)，%.1f 秒后重试", self.module_name, exc, delay)
                await asyncio.sleep(delay)

    def _backoff(self, index: int) -> float:
        position = min(index, len(self._reconnect_backoff) - 1)
        return self._reconnect_backoff[position]

    async def _register(self, websocket: Any) -> None:
        packet = make_hub_control(
            self.module_name,
            "register",
            {
                "module_name": self.module_name,
                "description": self.description,
                "trace_subscriber": self.trace_subscriber,
            },
            to_module=HUB_MODULE_NAME,
        )
        await websocket.send(packet.to_json())
        deadline = self._loop.time() + 10.0 if self._loop else None
        while True:
            remaining = None if deadline is None else max(0.1, deadline - self._loop.time())
            raw = await asyncio.wait_for(websocket.recv(), timeout=remaining)
            response = parse_packet(raw)
            if response.type != PROTOCOL_HUB_CONTROL or response.payload.get("op") != "register_ack":
                # 注册完成前不处理业务信包：协议规定首条回包必须是 register_ack。
                LOGGER.warning("模块 %s 注册期间收到非 register_ack 信包，已忽略", self.module_name)
                continue
            if not response.payload.get("ok", False):
                message = response.payload.get("error_message", "模块注册被拒绝")
                raise HubRegistrationError(f"模块 {self.module_name} 注册失败: {message}")
            interval = response.payload.get("heartbeat_interval_sec")
            if isinstance(interval, (int, float)) and interval > 0:
                self._heartbeat_interval = float(interval)
            hub_timeout = response.payload.get("heartbeat_timeout_sec")
            if isinstance(hub_timeout, (int, float)) and hub_timeout > 0:
                self._hub_heartbeat_timeout = float(hub_timeout)
            modules = response.payload.get("modules")
            if isinstance(modules, list):
                self._known_modules = {
                    str(item["module_name"]): str(item.get("description", ""))
                    for item in modules
                    if isinstance(item, dict) and "module_name" in item
                }
            return

    # ------------------------------------------------------------------
    # 收包与分发
    # ------------------------------------------------------------------

    async def _recv_loop(self, websocket: Any) -> None:
        async for raw in websocket:
            try:
                packet = parse_packet(raw)
            except PacketValidationError as exc:
                LOGGER.warning("模块 %s 收到非法信包，已忽略: %s", self.module_name, exc)
                continue
            try:
                await self._dispatch(packet)
            except Exception:  # noqa: BLE001 - 单条信包处理失败不得中断收包循环
                LOGGER.exception("模块 %s 处理信包失败: type=%s from=%s", self.module_name, packet.type, packet.from_module)

    async def _dispatch(self, packet: Packet) -> None:
        if packet.type == PROTOCOL_HUB_CONTROL:
            await self._handle_control(packet)
            for callback in list(self._control_callbacks):
                await _invoke_callback(callback, packet)
            return
        if packet.type == PROTOCOL_TRACE_PUSH:
            inner_raw = packet.payload.get("packet")
            if not isinstance(inner_raw, dict):
                LOGGER.warning("模块 %s 收到缺少 packet 字段的留痕推送", self.module_name)
                return
            # 留痕回调拿到的是完整副本信包（from_module="hub"），由订阅方自行解包原始信包。
            Packet.from_dict(inner_raw)  # 校验副本内容，损坏的副本不交给业务
            for callback in list(self._trace_callbacks):
                await _invoke_callback(callback, packet)
            return
        if packet.type == PROTOCOL_MESSAGE:
            clean_payload = strip_routing_metadata(packet.payload)
            try:
                MessagePayload.model_validate(clean_payload)
            except Exception as exc:  # noqa: BLE001 - 负载非法只影响本条消息
                LOGGER.warning("模块 %s 收到非法消息负载: %s", self.module_name, exc)
                return
            delivery = packet.model_copy(update={"payload": clean_payload})
            for callback in list(self._message_callbacks):
                self._spawn_callback(callback, delivery)
            return
        if packet.type == PROTOCOL_ACTION:
            await self._handle_action(packet)
            return
        callbacks = self._protocol_handlers.get(packet.type)
        if callbacks:
            for callback in list(callbacks):
                self._spawn_callback(callback, packet)
        else:
            LOGGER.debug("模块 %s 收到未订阅的动态协议 %s，已忽略", self.module_name, packet.type)

    def _spawn_callback(self, callback: Callable[[Packet], Awaitable[None] | None], packet: Packet) -> None:
        """业务回调不得阻塞收包循环，否则回调内 call_action 会自锁。"""
        task = asyncio.get_running_loop().create_task(_invoke_callback(callback, packet))
        self._callback_tasks.add(task)
        task.add_done_callback(self._callback_tasks.discard)
        task.add_done_callback(_log_callback_failure)

    async def _handle_control(self, packet: Packet) -> None:
        payload = packet.payload
        op = payload.get("op")
        call_id = payload.get("call_id")
        if isinstance(call_id, str) and call_id in self._pending:
            future = self._pending.pop(call_id)
            if not future.done():
                if payload.get("ok", False):
                    future.set_result(payload)
                elif op == "unreachable":
                    future.set_exception(
                        HubUnreachableError(
                            str(payload.get("error_message", "目标模块不可达")),
                            error_kind=str(payload.get("error_kind", ERROR_EXECUTION_FAILED)),
                        )
                    )
                    future.add_done_callback(_silence_future)
                else:
                    future.set_exception(
                        HubCallError(
                            str(payload.get("error_message", "中心控制请求失败")),
                            error_kind=str(payload.get("error_kind", ERROR_EXECUTION_FAILED)),
                        )
                    )
                    future.add_done_callback(_silence_future)
            return
        if op == "unreachable":
            original = payload.get("original") or {}
            LOGGER.warning(
                "模块 %s 的目标不可达: to=%s type=%s",
                self.module_name,
                original.get("to_module") if isinstance(original, dict) else None,
                original.get("type") if isinstance(original, dict) else None,
            )
            return
        if op == "protocol_invalidated":
            module = payload.get("module_name")
            protocols = payload.get("protocols") or []
            LOGGER.warning("模块 %s 收到协议失效通知: module=%s protocols=%r", self.module_name, module, protocols)
            return
        if op == "register_ack":
            return
        if op == "error":
            LOGGER.warning("中心返回控制错误: %r", payload)

    async def _handle_action(self, packet: Packet) -> None:
        try:
            action = ActionPayload.model_validate(strip_routing_metadata(packet.payload))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("模块 %s 收到非法动作负载: %s", self.module_name, exc)
            return
        if action.kind == ACTION_KIND_RESPONSE:
            future = self._pending.pop(action.call_id, None)
            if future is None:
                LOGGER.debug("模块 %s 收到无人等待的动作回喂: %s", self.module_name, action.call_id)
                return
            if not future.done():
                future.set_result(action.payload)
            return

        contract = self._actions.get(action.action_name)
        handler = self._action_handlers.get(action.action_name)
        if handler is None or contract is None:
            if contract is None:
                error = action_error(ERROR_BAD_PAYLOAD, f"未知动作: {action.action_name}")
                await self._respond(packet, error, action)
            return
        task = self._loop.create_task(
            self._run_action_handler(packet, action, handler, contract),
            name=f"hub-action-{self.module_name}-{action.action_name}",
        )
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_tasks.discard)

    async def _run_action_handler(
        self,
        packet: Packet,
        action: ActionPayload,
        handler: ActionHandler,
        contract: ActionContract,
    ) -> None:
        if contract.returns is None:
            # 单向动作：执行完即结束，绝不回喂（即使处理器内部抛错也只记本地日志）。
            try:
                result = handler(dict(action.payload))
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                LOGGER.exception("单向动作 %s 执行失败（按契约不回喂）", action.action_name)
            return
        try:
            result = handler(dict(action.payload))
            if asyncio.iscoroutine(result):
                result = await result
            if result is None:
                raise _ActionFailure(ERROR_EXECUTION_FAILED, f"动作 {action.action_name} 未返回结果")
            if not isinstance(result, dict):
                raise _ActionFailure(ERROR_EXECUTION_FAILED, f"动作 {action.action_name} 返回值必须是 dict")
        except _ActionFailure as failure:
            await self._respond(packet, action_error(failure.error_kind, failure.message), action)
        except PermissionError as exc:
            await self._respond(packet, action_error(ERROR_PERMISSION_DENIED, str(exc) or "权限不足"), action)
        except ValueError as exc:
            await self._respond(packet, action_error(ERROR_BAD_PAYLOAD, str(exc) or "入参非法"), action)
        except Exception as exc:  # noqa: BLE001 - 执行失败按三分类回喂给调用方（大模型）
            LOGGER.exception("动作 %s 执行异常", action.action_name)
            await self._respond(packet, action_error(ERROR_EXECUTION_FAILED, f"{type(exc).__name__}: {exc}"), action)
        else:
            await self._respond(packet, result, action)

    async def _respond(self, packet: Packet, result: dict[str, Any], action: ActionPayload) -> None:
        if packet.from_module == HUB_MODULE_NAME:
            target = HUB_MODULE_NAME
        else:
            target = packet.from_module
        response = make_action_response(self.module_name, target, action.action_name, action.call_id, result)
        await self._send_packet(response)

    # ------------------------------------------------------------------
    # 发包
    # ------------------------------------------------------------------

    async def _send_packet(self, packet: Packet) -> None:
        ws = self._ws
        if ws is None or not self._ready.is_set():
            raise HubNotConnectedError(f"模块 {self.module_name} 尚未连接数据流转中心")
        try:
            await ws.send(packet.to_json())
        except ConnectionClosed as exc:
            raise HubDisconnectedError("发送信包时连接已断开") from exc

    async def send_packet(self, packet: Packet) -> None:
        """发送任意合法信包（调用方自负责协议语义）。"""

        await self._send_packet(Packet.model_validate(packet.model_dump(mode="python")))

    async def send_message(self, to_module: str | None, message_payload: Mapping[str, Any]) -> Packet:
        """发送内置消息协议信包，返回实际发出的信包。"""

        validated = MessagePayload.model_validate(dict(message_payload))
        packet = Packet(
            type=PROTOCOL_MESSAGE,
            from_module=self.module_name,
            to_module=to_module,
            payload=validated.model_dump(mode="python"),
            timestamp=now_ts(),
        )
        await self._send_packet(packet)
        return packet

    async def call_action(
        self,
        to_module: str,
        action_name: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        wait_for_response: bool | None = None,
    ) -> dict[str, Any] | None:
        """调用目标模块的动作。

        - 契约声明 ``returns = None`` 的动作（单向动作）只发请求、不等待回喂，返回 None。
        - ``wait_for_response`` 显式覆盖契约缓存（缓存来自 ``list_actions``）。
        - 有出参的动作等待同 ``call_id`` 的回喂；目标不可达或超时会抛出对应异常。
        """

        contract_returns = self._remote_contracts.get((to_module, action_name), "unknown")
        if wait_for_response is None:
            if contract_returns is None:
                should_wait = False
            else:
                should_wait = True
        else:
            should_wait = bool(wait_for_response)

        call_id = new_call_id()
        packet = make_action_request(self.module_name, to_module, action_name, dict(payload or {}), call_id=call_id)

        if not should_wait:
            await self._send_packet(packet)
            return None

        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = future
        try:
            await self._send_packet(packet)
            effective_timeout = self._request_timeout if timeout is None else float(timeout)
            try:
                return await asyncio.wait_for(asyncio.shield(future), timeout=effective_timeout)
            except asyncio.TimeoutError as exc:
                future.cancel()
                raise HubTimeoutError(f"动作 {to_module}.{action_name} 等待回喂超时({effective_timeout}s)") from exc
        finally:
            self._pending.pop(call_id, None)

    def _fail_all_pending(self, error: HubCallError) -> None:
        pending = list(self._pending.items())
        self._pending.clear()
        for _, future in pending:
            if not future.done():
                future.set_exception(error)
                future.add_done_callback(_silence_future)

    # ------------------------------------------------------------------
    # 查询与控制
    # ------------------------------------------------------------------

    async def _request_control(
        self, op: str, payload: Mapping[str, Any] | None = None, *, timeout: float = 15.0
    ) -> dict[str, Any]:
        call_id = new_call_id()
        packet = make_hub_control(
            self.module_name,
            op,
            {**dict(payload or {}), "call_id": call_id},
            to_module=HUB_MODULE_NAME,
        )
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = future
        try:
            await self._send_packet(packet)
            try:
                return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
            except asyncio.TimeoutError as exc:
                raise HubTimeoutError(f"中心控制请求 {op} 超时({timeout}s)") from exc
        finally:
            self._pending.pop(call_id, None)

    async def list_modules(self, *, timeout: float = 15.0) -> list[dict[str, str]]:
        """查询在线模块清单（模块名 + 描述）。"""

        response = await self._request_control("list_modules", timeout=timeout)
        modules = response.get("modules")
        if not isinstance(modules, list):
            raise HubClientError("中心返回的模块清单格式非法")
        normalized: list[dict[str, str]] = []
        for item in modules:
            if isinstance(item, dict) and isinstance(item.get("module_name"), str):
                normalized.append(
                    {"module_name": item["module_name"], "description": str(item.get("description", ""))}
                )
        self._known_modules = {item["module_name"]: item["description"] for item in normalized}
        return normalized

    async def list_actions(self, module: str, *, timeout: float = 15.0) -> list[dict[str, Any]]:
        """通过中心查询目标模块的动作契约清单，并缓存 ``returns`` 用于单向判定。"""

        response = await self._request_control("list_actions", {"module": module}, timeout=timeout)
        if not response.get("ok", False):
            raise HubCallError(
                str(response.get("error_message", f"查询 {module} 的动作失败")),
                error_kind=str(response.get("error_kind", ERROR_EXECUTION_FAILED)),
            )
        actions = response.get("actions")
        if not isinstance(actions, list):
            raise HubClientError(f"模块 {module} 的动作清单格式非法")
        result: list[dict[str, Any]] = []
        for item in actions:
            if not isinstance(item, dict):
                continue
            action_name = item.get("action_name")
            if not isinstance(action_name, str):
                continue
            self._remote_contracts[(module, action_name)] = item.get("returns")
            result.append(item)
        return result

    async def register_protocol(
        self,
        protocol_name: str,
        schema: Mapping[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> str:
        """注册动态协议，返回 ``{module_name}.{sub_id}`` 形式的协议编号。

        子编号本地持久化：同一个 ``protocol_name`` 重启后复用原编号，保证历史留痕可解析。
        """

        if not isinstance(protocol_name, str) or protocol_name == "":
            raise ValueError("protocol_name 必须是非空字符串")
        existing_sub_id = self._protocol_sub_ids.get(protocol_name)
        response = await self._request_control(
            "register_protocol",
            {
                "protocol_name": protocol_name,
                "schema": dict(schema or {}),
                "sub_id": existing_sub_id,
            },
            timeout=timeout,
        )
        if not response.get("ok", False):
            raise HubCallError(
                str(response.get("error_message", "动态协议注册失败")),
                error_kind=str(response.get("error_kind", ERROR_BAD_PAYLOAD)),
            )
        protocol_id = response.get("protocol_id")
        sub_id = response.get("sub_id")
        if not isinstance(protocol_id, str) or not isinstance(sub_id, int):
            raise HubClientError("中心返回的动态协议编号格式非法")
        self._protocol_sub_ids[protocol_name] = sub_id
        self._persist_protocol_sub_ids()
        return protocol_id

    async def handshake_protocol(self, owner_module: str, protocol_id: str, *, timeout: float = 15.0) -> dict[str, Any]:
        """向协议注册方取格式说明（供接收方首次遇到动态协议时握手缓存）。"""

        response = await self._request_control(
            "handshake",
            {"owner_module": owner_module, "protocol_id": protocol_id},
            timeout=timeout,
        )
        if not response.get("ok", False):
            raise HubCallError(
                str(response.get("error_message", "动态协议握手失败")),
                error_kind=str(response.get("error_kind", ERROR_BAD_PAYLOAD)),
            )
        schema = response.get("schema")
        return dict(schema) if isinstance(schema, dict) else {}

    # ------------------------------------------------------------------
    # 回调注册
    # ------------------------------------------------------------------

    def on_message(self, callback: MessageCallback) -> MessageCallback:
        self._message_callbacks.append(callback)
        return callback

    def on_trace(self, callback: TraceCallback) -> TraceCallback:
        self._trace_callbacks.append(callback)
        return callback

    def on_control(self, callback: MessageCallback) -> MessageCallback:
        self._control_callbacks.append(callback)
        return callback

    def on_protocol(self, protocol_type: str, callback: ProtocolCallback) -> ProtocolCallback:
        self._protocol_handlers.setdefault(protocol_type, []).append(callback)
        return callback

    # ------------------------------------------------------------------
    # 动态协议子编号持久化
    # ------------------------------------------------------------------

    def _load_protocol_sub_ids(self) -> dict[str, int]:
        path = self._protocol_store_path
        if path is None or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            LOGGER.warning("读取协议子编号表失败，将重新分配: %s", exc)
            return {}
        if not isinstance(data, dict):
            LOGGER.warning("协议子编号表格式非法，将重新分配")
            return {}
        result: dict[str, int] = {}
        for key, value in data.items():
            if isinstance(key, str) and isinstance(value, int) and value > 0:
                result[key] = value
        return result

    def _persist_protocol_sub_ids(self) -> None:
        path = self._protocol_store_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self._protocol_sub_ids, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            LOGGER.error("持久化协议子编号表失败: %s", exc)

    # ------------------------------------------------------------------
    # 心跳
    # ------------------------------------------------------------------

    async def _heartbeat_loop(self, websocket: Any) -> None:
        interval = max(0.2, self._heartbeat_interval)
        while True:
            await asyncio.sleep(interval)
            packet = make_hub_control(self.module_name, "heartbeat", {"ts": now_ts()}, to_module=HUB_MODULE_NAME)
            await websocket.send(packet.to_json())


class _ActionFailure(Exception):
    """处理器内部用于抛出带错误分类的失败。"""

    def __init__(self, error_kind: str, message: str) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.message = message


async def _invoke_callback(callback: Callable[[Packet], Awaitable[None] | None], packet: Packet) -> None:
    result = callback(packet)
    if asyncio.iscoroutine(result):
        await result


def _log_callback_failure(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    exception = task.exception()
    if exception is not None:
        LOGGER.error("信包回调执行失败: %s", exception)


def _silence_future(future: asyncio.Future[Any]) -> None:
    """消费掉没人 await 的 Future 异常，避免事件循环打印未取回异常告警。"""

    if future.cancelled():
        return
    with contextlib.suppress(asyncio.InvalidStateError, Exception):
        future.exception()


__all__ = [
    "DEFAULT_HUB_URL",
    "HubCallError",
    "HubClient",
    "HubClientError",
    "HubDisconnectedError",
    "HubNotConnectedError",
    "HubRegistrationError",
    "HubTimeoutError",
    "HubUnreachableError",
]
