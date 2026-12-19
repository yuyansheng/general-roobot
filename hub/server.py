"""数据流转中心（Hub）服务端。

职责严格限定为四件事（对应实现方案 2.2）：
1. 模块注册、注销、心跳存活检测；
2. 按 ``to_module`` 单播或广播转发信包，不解析业务负载；
3. 向 ``trace_subscriber`` 模块异步推送留痕副本；
4. 承载主工程控制协议（注册/注销/动态协议注册/模块清单/动作清单/不可达反馈/协议失效通知）。

中心绝不执行业务动作、绝不写数据库、绝不解析消息或动作的语义。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from common.packet import (
    ERROR_BAD_PAYLOAD,
    ERROR_EXECUTION_FAILED,
    HUB_MODULE_NAME,
    MAX_HOP_COUNT,
    PROTOCOL_ACTION,
    PROTOCOL_HUB_CONTROL,
    PROTOCOL_TRACE_PUSH,
    ActionPayload,
    Packet,
    PacketValidationError,
    get_hop_count,
    make_action_request,
    make_hub_control,
    make_trace_push,
    new_call_id,
    parse_packet,
)

LOGGER = logging.getLogger("hub.server")

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"

# 从已注册会话中提取的模块名/描述，供 register_ack、list_modules 使用。
ModuleInfo = dict[str, str]


@dataclass
class RegisteredProtocol:
    """模块注册的一条动态协议。"""

    name: str
    protocol_id: str
    sub_id: int
    schema: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModuleSession:
    """一个已注册模块的在线状态。"""

    module_name: str
    description: str
    websocket: Any
    trace_subscriber: bool = False
    status: str = STATUS_ONLINE
    last_heartbeat: float = field(default_factory=time.time)
    connected_at: float = field(default_factory=time.time)
    protocols: dict[str, RegisteredProtocol] = field(default_factory=dict)
    handshake_peers: set[str] = field(default_factory=set)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def is_online(self) -> bool:
        return self.status == STATUS_ONLINE and self.websocket is not None

    def info(self) -> ModuleInfo:
        return {"module_name": self.module_name, "description": self.description}


class HubServer:
    """本地环回 WebSocket 数据流转中心。"""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18790,
        *,
        heartbeat_interval_sec: float = 5.0,
        heartbeat_timeout_sec: float = 15.0,
        sweep_interval_sec: float = 2.0,
        max_hop_count: int = MAX_HOP_COUNT,
        register_timeout_sec: float = 10.0,
        list_actions_timeout_sec: float = 10.0,
        max_message_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        if not (0 <= port <= 65535):
            raise ValueError("port 必须在 0~65535 之间")
        if heartbeat_timeout_sec <= 0 or heartbeat_interval_sec <= 0:
            raise ValueError("心跳间隔与超时阈值必须为正数")
        self.host = host
        self.port = port
        self.heartbeat_interval_sec = float(heartbeat_interval_sec)
        self.heartbeat_timeout_sec = float(heartbeat_timeout_sec)
        self.sweep_interval_sec = float(sweep_interval_sec)
        self.max_hop_count = int(max_hop_count)
        self.register_timeout_sec = float(register_timeout_sec)
        self.list_actions_timeout_sec = float(list_actions_timeout_sec)
        self.max_message_bytes = int(max_message_bytes)

        self._modules: dict[str, ModuleSession] = {}
        self._proxy_calls: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._server: Any = None
        self._sweeper_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._server is not None:
            return
        self._stopping = False
        self._server = await websockets.serve(
            self._handle_connection,
            self.host,
            self.port,
            ping_interval=None,
            close_timeout=2.0,
            max_size=self.max_message_bytes,
        )
        if self.port == 0:
            self.port = self.bound_port
        self._sweeper_task = asyncio.get_running_loop().create_task(self._heartbeat_sweeper(), name="hub-heartbeat-sweeper")
        LOGGER.info("数据流转中心已启动: ws://%s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self._sweeper_task is not None:
            self._sweeper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper_task
            self._sweeper_task = None
        sessions = list(self._modules.values())
        for session in sessions:
            session.status = STATUS_OFFLINE
            if session.websocket is not None:
                with contextlib.suppress(Exception):
                    await session.websocket.close(code=1001, reason="hub shutting down")
            session.websocket = None
        self._modules.clear()
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()
        for future in self._proxy_calls.values():
            if not future.done():
                future.cancel()
        self._proxy_calls.clear()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        LOGGER.info("数据流转中心已停止")

    @property
    def bound_port(self) -> int:
        if self._server is None:
            raise RuntimeError("数据流转中心尚未启动")
        sockets = getattr(self._server, "sockets", None)
        if not sockets:
            return self.port
        return int(sockets[0].getsockname()[1])

    async def wait_closed(self) -> None:
        if self._server is not None:
            await self._server.wait_closed()

    # ------------------------------------------------------------------
    # 连接处理
    # ------------------------------------------------------------------

    async def _handle_connection(self, websocket: Any) -> None:
        session: ModuleSession | None = None
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=self.register_timeout_sec)
            try:
                packet = parse_packet(raw)
            except PacketValidationError as exc:
                LOGGER.warning("拒绝非法注册信包: %s", exc)
                await self._close(websocket, 1008, "invalid register packet")
                return
            if packet.type != PROTOCOL_HUB_CONTROL or packet.payload.get("op") != "register":
                LOGGER.warning("连接首条信包不是注册请求，已关闭: %s", packet.type)
                await self._close(websocket, 1008, "register required")
                return
            session = await self._register_module(packet, websocket)
            if session is None:
                return
            await self._connection_loop(session, websocket)
        except asyncio.TimeoutError:
            LOGGER.warning("连接在注册超时时间内未发送注册信包，已关闭")
            await self._close(websocket, 1008, "register timeout")
        except ConnectionClosed:
            LOGGER.debug("模块连接在注册阶段关闭")
        except Exception:  # noqa: BLE001 - 单连接异常不得影响中心
            LOGGER.exception("处理模块连接时发生异常")
            await self._close(websocket, 1011, "internal error")
        finally:
            if session is not None:
                await self._drop_module(session.module_name, "连接结束", session=session)

    async def _register_module(self, packet: Packet, websocket: Any) -> ModuleSession | None:
        payload = packet.payload
        module_name = payload.get("module_name")
        description = payload.get("description", "")
        trace_subscriber = bool(payload.get("trace_subscriber", False))
        if not isinstance(module_name, str) or module_name == "":
            await self._send_control_error(websocket, "register_ack", ERROR_BAD_PAYLOAD, "module_name 不能为空")
            await self._close(websocket, 1008, "invalid module name")
            return None
        if packet.from_module != module_name:
            await self._send_control_error(
                websocket, "register_ack", ERROR_BAD_PAYLOAD, "from_module 必须与 module_name 一致"
            )
            await self._close(websocket, 1008, "module name mismatch")
            return None
        if not isinstance(description, str):
            await self._send_control_error(websocket, "register_ack", ERROR_BAD_PAYLOAD, "description 必须是字符串")
            await self._close(websocket, 1008, "invalid description")
            return None

        existing = self._modules.get(module_name)
        if existing is not None and existing.status == STATUS_ONLINE:
            LOGGER.warning("模块重名注册被拒绝: %s (已有在线连接)", module_name)
            await self._send_control_error(
                websocket, "register_ack", ERROR_BAD_PAYLOAD, f"模块名 {module_name} 已在线，拒绝重复注册"
            )
            await self._close(websocket, 1008, "duplicate module name")
            return None

        session = ModuleSession(
            module_name=module_name,
            description=description,
            websocket=websocket,
            trace_subscriber=trace_subscriber,
        )
        self._modules[module_name] = session
        ack = make_hub_control(
            HUB_MODULE_NAME,
            "register_ack",
            {
                "ok": True,
                "module_name": module_name,
                "heartbeat_interval_sec": self.heartbeat_interval_sec,
                "heartbeat_timeout_sec": self.heartbeat_timeout_sec,
                "modules": [item.info() for item in self._modules.values() if item.is_online],
            },
            to_module=module_name,
        )
        await self._send_to_session(session, ack)
        LOGGER.info("模块已注册: %s (%s)", module_name, description)
        return session

    async def _connection_loop(self, session: ModuleSession, websocket: Any) -> None:
        async for raw in websocket:
            try:
                packet = parse_packet(raw)
            except PacketValidationError as exc:
                LOGGER.warning("模块 %s 发送了非法信包，已忽略: %s", session.module_name, exc)
                continue
            session.last_heartbeat = time.time()
            if packet.from_module != session.module_name:
                LOGGER.warning(
                    "模块 %s 冒充 %s 发包，已丢弃", session.module_name, packet.from_module
                )
                continue
            try:
                await self._handle_packet(session, packet)
            except Exception:  # noqa: BLE001 - 单个信包处理失败不得断开连接
                LOGGER.exception("模块 %s 的信包处理失败: type=%s", session.module_name, packet.type)

    # ------------------------------------------------------------------
    # 信包处理
    # ------------------------------------------------------------------

    async def _handle_packet(self, session: ModuleSession, packet: Packet) -> None:
        if packet.type == PROTOCOL_TRACE_PUSH:
            LOGGER.warning("模块 %s 向中心发送留痕推送，已忽略", session.module_name)
            return

        # 控制信令：除心跳外同样留痕，但不再做业务路由。
        if packet.type == PROTOCOL_HUB_CONTROL:
            if packet.payload.get("op") != "heartbeat":
                await self._push_trace(packet)
            await self._handle_control(session, packet)
            return

        if (
            packet.type == PROTOCOL_ACTION
            and packet.to_module == HUB_MODULE_NAME
            and isinstance(packet.payload, dict)
            and packet.payload.get("kind") == "response"
        ):
            await self._push_trace(packet)
            await self._resolve_proxy_call(packet)
            return

        next_hop = get_hop_count(packet.payload) + 1
        if next_hop > self.max_hop_count:
            LOGGER.warning(
                "环路保护丢弃信包: from=%s to=%s type=%s hop_count=%s > %s",
                packet.from_module,
                packet.to_module,
                packet.type,
                next_hop,
                self.max_hop_count,
            )
            await self._notify_loop_dropped(session, packet)
            return
        packet.payload["hop_count"] = next_hop

        await self._push_trace(packet)
        await self._route(session, packet)

    async def _route(self, sender: ModuleSession, packet: Packet) -> None:
        if packet.to_module:
            target = self._modules.get(packet.to_module)
            if target is None or not target.is_online:
                await self._send_unreachable(sender, packet)
                return
            delivered = await self._deliver(target, packet)
            if not delivered:
                await self._send_unreachable(sender, packet)
            return

        for target in list(self._modules.values()):
            if target.module_name == sender.module_name or not target.is_online:
                continue
            await self._deliver(target, packet)

    async def _deliver(self, target: ModuleSession, packet: Packet) -> bool:
        if not target.is_online:
            return False
        try:
            async with target.send_lock:
                await target.websocket.send(packet.to_json())
        except ConnectionClosed:
            LOGGER.warning("向模块 %s 投递失败（连接已关闭）", target.module_name)
            await self._drop_module(target.module_name, "投递失败", session=target)
            return False
        except Exception:  # noqa: BLE001 - 发送异常等价于目标不可达
            LOGGER.exception("向模块 %s 投递信包异常", target.module_name)
            await self._drop_module(target.module_name, "投递异常", session=target)
            return False
        return True

    async def _push_trace(self, packet: Packet) -> None:
        subscribers = [item for item in self._modules.values() if item.is_online and item.trace_subscriber]
        if not subscribers:
            return
        for subscriber in subscribers:
            # 发给数据存储模块本身的信包不再回推副本，避免自己留痕自己造成回环。
            if packet.to_module == subscriber.module_name:
                continue
            trace_packet = make_trace_push(packet, to_module=subscriber.module_name)
            self._spawn(self._deliver(subscriber, trace_packet))

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _send_unreachable(self, sender: ModuleSession, packet: Packet) -> None:
        payload = {
            "original": packet.to_dict(),
            "to_module": packet.to_module,
            "ok": False,
            "error_kind": ERROR_EXECUTION_FAILED,
            "error_message": f"目标模块 {packet.to_module} 不存在或已下线",
        }
        call_id = None
        if packet.type == PROTOCOL_ACTION and isinstance(packet.payload, dict):
            candidate = packet.payload.get("call_id")
            if isinstance(candidate, str):
                call_id = candidate
                payload["call_id"] = call_id
        feedback = make_hub_control(
            HUB_MODULE_NAME,
            "unreachable",
            payload,
            to_module=sender.module_name,
        )
        await self._send_to_session(sender, feedback)

    async def _notify_loop_dropped(self, sender: ModuleSession, packet: Packet) -> None:
        notification = make_hub_control(
            HUB_MODULE_NAME,
            "loop_dropped",
            {
                "ok": False,
                "original": packet.to_dict(),
                "error_kind": ERROR_EXECUTION_FAILED,
                "error_message": f"信包 hop_count 超过上限 {self.max_hop_count}，已丢弃",
            },
            to_module=sender.module_name,
        )
        await self._send_to_session(sender, notification)

    # ------------------------------------------------------------------
    # 主工程控制协议
    # ------------------------------------------------------------------

    async def _handle_control(self, session: ModuleSession, packet: Packet) -> None:
        payload = packet.payload
        op = payload.get("op")
        call_id = payload.get("call_id") if isinstance(payload.get("call_id"), str) else None

        if op == "heartbeat":
            return
        if op == "unregister":
            await self._reply(session, "unregister_ack", {"ok": True}, call_id)
            await self._drop_module(session.module_name, "主动注销", session=session)
            return
        if op == "register":
            await self._reply(
                session,
                "register_ack",
                {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": "模块已注册，不能重复注册"},
                call_id,
            )
            return
        if op == "register_protocol":
            await self._handle_register_protocol(session, payload, call_id)
            return
        if op == "list_modules":
            await self._reply(
                session,
                "list_modules",
                {
                    "ok": True,
                    "modules": [item.info() for item in self._modules.values() if item.is_online],
                },
                call_id,
            )
            return
        if op == "list_actions":
            # 代理查询可能等待目标回喂；目标与请求方可能是同一连接，必须异步处理避免自锁。
            self._spawn(self._handle_list_actions(session, payload, call_id))
            return
        if op == "handshake":
            await self._handle_handshake(session, payload, call_id)
            return
        await self._reply(
            session,
            "error",
            {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": f"未知控制指令: {op!r}"},
            call_id,
        )

    async def _handle_register_protocol(
        self, session: ModuleSession, payload: dict[str, Any], call_id: str | None
    ) -> None:
        protocol_name = payload.get("protocol_name")
        schema = payload.get("schema") or {}
        requested_sub_id = payload.get("sub_id")
        if not isinstance(protocol_name, str) or protocol_name == "":
            await self._reply(
                session,
                "register_protocol",
                {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": "protocol_name 必须是非空字符串"},
                call_id,
            )
            return
        if not isinstance(schema, dict):
            await self._reply(
                session,
                "register_protocol",
                {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": "schema 必须是对象"},
                call_id,
            )
            return

        existing = session.protocols.get(protocol_name)
        if existing is not None:
            await self._reply(
                session,
                "register_protocol",
                {
                    "ok": True,
                    "protocol_id": existing.protocol_id,
                    "sub_id": existing.sub_id,
                    "schema": existing.schema,
                },
                call_id,
            )
            return

        used_sub_ids = {item.sub_id for item in session.protocols.values()}
        if requested_sub_id is None:
            sub_id = 1
            while sub_id in used_sub_ids:
                sub_id += 1
        else:
            if not isinstance(requested_sub_id, int) or isinstance(requested_sub_id, bool) or requested_sub_id <= 0:
                await self._reply(
                    session,
                    "register_protocol",
                    {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": "sub_id 必须是正整数"},
                    call_id,
                )
                return
            if requested_sub_id in used_sub_ids:
                await self._reply(
                    session,
                    "register_protocol",
                    {
                        "ok": False,
                        "error_kind": ERROR_BAD_PAYLOAD,
                        "error_message": f"sub_id {requested_sub_id} 已被本模块其他协议占用",
                    },
                    call_id,
                )
                return
            sub_id = requested_sub_id

        protocol_id = f"{session.module_name}.{sub_id}"
        session.protocols[protocol_name] = RegisteredProtocol(
            name=protocol_name, protocol_id=protocol_id, sub_id=sub_id, schema=dict(schema)
        )
        LOGGER.info("模块 %s 注册动态协议: %s -> %s", session.module_name, protocol_name, protocol_id)
        await self._reply(
            session,
            "register_protocol",
            {"ok": True, "protocol_id": protocol_id, "sub_id": sub_id, "schema": schema},
            call_id,
        )

    async def _handle_handshake(
        self, session: ModuleSession, payload: dict[str, Any], call_id: str | None
    ) -> None:
        owner_module = payload.get("owner_module")
        protocol_id = payload.get("protocol_id")
        if not isinstance(owner_module, str) or not isinstance(protocol_id, str):
            await self._reply(
                session,
                "handshake",
                {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": "owner_module/protocol_id 必填"},
                call_id,
            )
            return
        owner = self._modules.get(owner_module)
        registration = None
        if owner is not None:
            for item in owner.protocols.values():
                if item.protocol_id == protocol_id:
                    registration = item
                    break
        if owner is None or not owner.is_online or registration is None:
            await self._reply(
                session,
                "handshake",
                {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": f"动态协议不存在或已失效: {protocol_id}"},
                call_id,
            )
            return
        owner.handshake_peers.add(session.module_name)
        await self._reply(
            session,
            "handshake",
            {
                "ok": True,
                "protocol_id": protocol_id,
                "owner_module": owner_module,
                "schema": registration.schema,
            },
            call_id,
        )

    async def _handle_list_actions(
        self, session: ModuleSession, payload: dict[str, Any], call_id: str | None
    ) -> None:
        module = payload.get("module")
        if not isinstance(module, str) or module == "":
            await self._reply(
                session,
                "list_actions",
                {"ok": False, "error_kind": ERROR_BAD_PAYLOAD, "error_message": "module 必填"},
                call_id,
            )
            return
        target = self._modules.get(module)
        if target is None or not target.is_online:
            await self._reply(
                session,
                "list_actions",
                {"ok": False, "error_kind": ERROR_EXECUTION_FAILED, "error_message": f"模块 {module} 不在线"},
                call_id,
            )
            return

        proxy_call_id = new_call_id()
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._proxy_calls[proxy_call_id] = future
        request = make_action_request(HUB_MODULE_NAME, module, "list_actions", {}, call_id=proxy_call_id)
        try:
            if not await self._deliver(target, request):
                raise _ProxyCallFailed(f"模块 {module} 投递失败")
            result = await asyncio.wait_for(future, timeout=self.list_actions_timeout_sec)
        except asyncio.TimeoutError:
            await self._reply(
                session,
                "list_actions",
                {"ok": False, "error_kind": ERROR_EXECUTION_FAILED, "error_message": f"模块 {module} 动作清单超时"},
                call_id,
            )
            return
        except _ProxyCallFailed as exc:
            await self._reply(
                session,
                "list_actions",
                {"ok": False, "error_kind": ERROR_EXECUTION_FAILED, "error_message": str(exc)},
                call_id,
            )
            return
        finally:
            self._proxy_calls.pop(proxy_call_id, None)

        if not isinstance(result, dict):
            await self._reply(
                session,
                "list_actions",
                {"ok": False, "error_kind": ERROR_EXECUTION_FAILED, "error_message": "动作清单返回格式非法"},
                call_id,
            )
            return
        if not result.get("ok", False):
            await self._reply(
                session,
                "list_actions",
                {
                    "ok": False,
                    "error_kind": str(result.get("error_kind", ERROR_EXECUTION_FAILED)),
                    "error_message": str(result.get("error_message", f"模块 {module} 拒绝列出动作")),
                },
                call_id,
            )
            return
        actions = result.get("actions")
        if not isinstance(actions, list):
            await self._reply(
                session,
                "list_actions",
                {"ok": False, "error_kind": ERROR_EXECUTION_FAILED, "error_message": "动作清单必须是数组"},
                call_id,
            )
            return
        await self._reply(session, "list_actions", {"ok": True, "module": module, "actions": actions}, call_id)

    async def _resolve_proxy_call(self, packet: Packet) -> None:
        try:
            action = ActionPayload.model_validate(packet.payload)
        except Exception:  # noqa: BLE001
            LOGGER.warning("中心收到非法动作回喂: %r", packet.payload)
            return
        future = self._proxy_calls.pop(action.call_id, None)
        if future is None:
            LOGGER.debug("中心收到无人等待的动作回喂: %s", action.call_id)
            return
        if not future.done():
            future.set_result(action.payload)

    async def _reply(
        self,
        session: ModuleSession,
        op: str,
        payload: dict[str, Any],
        call_id: str | None,
    ) -> None:
        body = dict(payload)
        body["op"] = op
        if call_id is not None:
            body["call_id"] = call_id
        packet = make_hub_control(HUB_MODULE_NAME, op, body, to_module=session.module_name)
        await self._send_to_session(session, packet)

    async def _send_control_error(
        self,
        websocket: Any,
        op: str,
        error_kind: str,
        message: str,
    ) -> None:
        packet = make_hub_control(
            HUB_MODULE_NAME,
            op,
            {"ok": False, "error_kind": error_kind, "error_message": message},
            to_module=None,
        )
        with contextlib.suppress(Exception):
            await websocket.send(packet.to_json())

    async def _send_to_session(self, session: ModuleSession, packet: Packet) -> None:
        if session.websocket is None:
            return
        try:
            async with session.send_lock:
                await session.websocket.send(packet.to_json())
        except Exception:  # noqa: BLE001 - 控制信令发送失败按模块不可达处理
            LOGGER.warning("向模块 %s 发送控制信令失败，标记下线", session.module_name)

    # ------------------------------------------------------------------
    # 下线与心跳
    # ------------------------------------------------------------------

    async def _drop_module(
        self, module_name: str, reason: str, *, session: ModuleSession | None = None
    ) -> None:
        current = self._modules.get(module_name)
        if current is None:
            return
        # 同名模块可能已重连并建立了新会话，旧连接的清理不得误删新会话。
        if session is not None and current is not session:
            return
        was_online = current.status == STATUS_ONLINE
        current.status = STATUS_OFFLINE
        websocket = current.websocket
        current.websocket = None
        if was_online:
            LOGGER.info("模块下线: %s (%s)", module_name, reason)
            await self._notify_protocol_invalidation(current)
            if websocket is not None:
                with contextlib.suppress(Exception):
                    await websocket.close(code=1001, reason="module offline")
        current.protocols.clear()
        current.handshake_peers.clear()

    async def _notify_protocol_invalidation(self, session: ModuleSession) -> None:
        if not session.protocols:
            return
        protocols = [item.protocol_id for item in session.protocols.values()]
        for peer_name in list(session.handshake_peers):
            peer = self._modules.get(peer_name)
            if peer is None or not peer.is_online:
                continue
            notification = make_hub_control(
                HUB_MODULE_NAME,
                "protocol_invalidated",
                {"ok": True, "module_name": session.module_name, "protocols": protocols},
                to_module=peer_name,
            )
            await self._send_to_session(peer, notification)

    async def _heartbeat_sweeper(self) -> None:
        while True:
            await asyncio.sleep(self.sweep_interval_sec)
            now = time.time()
            for session in list(self._modules.values()):
                if session.status != STATUS_ONLINE:
                    continue
                if now - session.last_heartbeat > self.heartbeat_timeout_sec:
                    LOGGER.warning(
                        "模块 %s 心跳超时（%.1fs 未报活），判定异常下线",
                        session.module_name,
                        now - session.last_heartbeat,
                    )
                    await self._drop_module(session.module_name, "心跳超时", session=session)

    async def _close(self, websocket: Any, code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await websocket.close(code=code, reason=reason)


class _ProxyCallFailed(Exception):
    """中心代理动作查询失败。"""


__all__ = ["HubServer", "ModuleSession", "RegisteredProtocol", "STATUS_OFFLINE", "STATUS_ONLINE"]
