"""M1 验收测试：公共协议、数据流转中心与模块客户端 SDK。

覆盖实现方案 8.3 的 M1 必过断言：
- 任意发往 bot 的 proto.message / proto.action（排除发往 data 自身）都会让 data 收到
  from_module="hub" 的留痕副本；
- hop_count 超过上限的信包被中心丢弃并记告警日志；
- 5 个控制接口、4 条内置协议路由、不可达反馈、心跳超时、动态协议注册与失效通知；
- 信包五字段 Schema 校验与公共路径/向量客户端工具。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest
import pytest_asyncio
import websockets

from common.embedding_client import EmbeddingClient, EmbeddingServiceError
from common.hub_client import (
    HubClient,
    HubRegistrationError,
    HubUnreachableError,
)
from common.packet import (
    ACTION_KIND_REQUEST,
    ERROR_BAD_PAYLOAD,
    HUB_MODULE_NAME,
    MAX_HOP_COUNT,
    PROTOCOL_ACTION,
    PROTOCOL_HUB_CONTROL,
    PROTOCOL_MESSAGE,
    PROTOCOL_TRACE_PUSH,
    Packet,
    PacketValidationError,
    action_ok,
    make_hub_control,
    make_trace_push,
    now_ts,
)
from common.path_utils import (
    PathSecurityError,
    normalize_rel_path,
    read_text_utf8,
    safe_resolve_path,
    write_text_utf8,
)
from hub.server import HubServer

HOST = "127.0.0.1"


# ---------------------------------------------------------------------------
# 测试工具
# ---------------------------------------------------------------------------


class Collector:
    """把回调收到的信包放进 asyncio.Queue，便于断言。"""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Packet] = asyncio.Queue()

    def __call__(self, packet: Packet) -> None:
        self.queue.put_nowait(packet)

    async def next(self, *, timeout: float = 5.0, predicate: Callable[[Packet], bool] | None = None) -> Packet:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("等待期望的信包超时")
            packet = await asyncio.wait_for(self.queue.get(), timeout=remaining)
            if predicate is None or predicate(packet):
                return packet

    async def drain(self, *, wait: float = 0.3) -> list[Packet]:
        await asyncio.sleep(wait)
        packets: list[Packet] = []
        while not self.queue.empty():
            packets.append(self.queue.get_nowait())
        return packets


def message_payload(
    *,
    text: str = "你好",
    session: str = "900001",
    sender_ref: str = "10001",
    receiver_ref: str = "persona_alpha",
    sender_kind: str = "user",
) -> dict[str, Any]:
    return {
        "platform": "qq",
        "scene": "group",
        "session_id": session,
        "message_id": f"msg-{time.time_ns()}",
        "sender": {"platform": "qq", "ref": sender_ref, "name": "群友", "kind": sender_kind},
        "receiver": {"platform": "qq", "ref": receiver_ref, "name": "人格", "kind": "persona"},
        "segments": [{"type": "text", "content": text}],
        "raw": {"post_type": "message"},
    }


class HubFixture:
    def __init__(self, server: HubServer) -> None:
        self.server = server
        self.clients: list[HubClient] = []
        self.raw_connections: list[Any] = []

    @property
    def url(self) -> str:
        return f"ws://{HOST}:{self.server.port}"

    async def client(
        self,
        module_name: str,
        *,
        trace_subscriber: bool = False,
        description: str | None = None,
    ) -> HubClient:
        client = HubClient(
            module_name,
            description or f"{module_name} 测试模块",
            self.url,
            trace_subscriber=trace_subscriber,
            heartbeat_interval_sec=0.2,
            reconnect_backoff_sec=(0.1, 0.2),
            request_timeout_sec=5.0,
        )
        await client.start(timeout=10.0)
        self.clients.append(client)
        return client

    async def raw_connect(self) -> Any:
        websocket = await websockets.connect(self.url, ping_interval=None)
        self.raw_connections.append(websocket)
        return websocket

    async def raw_register(self, module_name: str, *, trace_subscriber: bool = False, description: str = "raw") -> Any:
        websocket = await self.raw_connect()
        packet = make_hub_control(
            module_name,
            "register",
            {"module_name": module_name, "description": description, "trace_subscriber": trace_subscriber},
            to_module=HUB_MODULE_NAME,
        )
        await websocket.send(packet.to_json())
        raw_ack = await asyncio.wait_for(websocket.recv(), timeout=5.0)
        ack = Packet.from_json(raw_ack)
        assert ack.type == PROTOCOL_HUB_CONTROL and ack.payload["op"] == "register_ack"
        assert ack.payload["ok"] is True
        return websocket

    async def close(self) -> None:
        for client in reversed(self.clients):
            await client.stop()
        self.clients.clear()
        for websocket in self.raw_connections:
            with contextlib.suppress(Exception):
                await websocket.close()
        self.raw_connections.clear()


@pytest_asyncio.fixture
async def hub_fixture():
    server = HubServer(
        host=HOST,
        port=0,
        heartbeat_interval_sec=0.2,
        heartbeat_timeout_sec=1.0,
        sweep_interval_sec=0.05,
        list_actions_timeout_sec=5.0,
    )
    await server.start()
    fixture = HubFixture(server)
    try:
        yield fixture
    finally:
        await fixture.close()
        await server.stop()


# ---------------------------------------------------------------------------
# 8.3 必过断言 1：自动留痕 + 环路保护
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hub_auto_trace_and_loop_guard(hub_fixture: HubFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="hub.server")

    data = await hub_fixture.client("data", trace_subscriber=True)
    bot = await hub_fixture.client("bot")
    qq = await hub_fixture.client("qq_sdk")

    traces = Collector()
    data.on_trace(traces)
    inbound = Collector()
    bot.on_message(inbound)

    @bot.register_action(
        "ping",
        "测试用回显动作",
        params={"type": "object", "properties": {"value": {"type": "integer"}}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    )
    async def _ping(payload: dict[str, Any]) -> dict[str, Any]:
        return action_ok(value=payload.get("value"), echoed=True)

    # 1) proto.message 留痕：data 收到 from_module="hub" 的副本
    await qq.send_message("bot", message_payload(text="留痕消息"))
    received = await inbound.next(predicate=lambda packet: packet.type == PROTOCOL_MESSAGE)
    assert received.payload["segments"][0]["content"] == "留痕消息"
    trace = await traces.next(predicate=lambda packet: packet.payload.get("packet", {}).get("type") == PROTOCOL_MESSAGE)
    assert trace.type == PROTOCOL_TRACE_PUSH
    assert trace.from_module == "hub"
    assert trace.to_module == "data"
    inner = trace.payload["packet"]
    assert inner["from_module"] == "qq_sdk"
    assert inner["to_module"] == "bot"
    assert inner["payload"]["segments"][0]["content"] == "留痕消息"

    # 2) proto.action 请求与回喂都留痕
    result = await qq.call_action("bot", "ping", {"value": 7}, timeout=5.0)
    assert result is not None and result["ok"] is True and result["value"] == 7

    request_trace = await traces.next(
        predicate=lambda packet: packet.payload.get("packet", {}).get("type") == PROTOCOL_ACTION
        and packet.payload["packet"]["payload"].get("kind") == ACTION_KIND_REQUEST
    )
    assert request_trace.from_module == "hub"
    assert request_trace.payload["packet"]["payload"]["action_name"] == "ping"
    response_trace = await traces.next(
        predicate=lambda packet: packet.payload.get("packet", {}).get("type") == PROTOCOL_ACTION
        and packet.payload["packet"]["payload"].get("kind") == "response"
    )
    assert response_trace.payload["packet"]["payload"]["payload"]["value"] == 7

    # 3) 发往 data 自身的信包不再回推留痕副本（避免自我留痕）
    await traces.drain(wait=0.2)
    data_messages = Collector()
    data.on_message(data_messages)
    await qq.send_message("data", message_payload(text="发给 data 的消息"))
    delivered_to_data = await data_messages.next()
    assert delivered_to_data.to_module == "data"
    assert delivered_to_data.payload["segments"][0]["content"] == "发给 data 的消息"
    stragglers = await traces.drain(wait=0.3)
    assert all(
        item.payload.get("packet", {}).get("to_module") != "data" for item in stragglers
    ), "发往 data 自身的信包不应再收到留痕副本"

    # 4) 环路保护：hop_count=8 的信包被丢弃并告警，且不产生留痕副本
    await traces.drain(wait=0.2)
    hop_packet = Packet(
        type=PROTOCOL_MESSAGE,
        from_module="qq_sdk",
        to_module="bot",
        payload={**message_payload(text="环路包"), "hop_count": MAX_HOP_COUNT},
        timestamp=now_ts(),
    )
    await qq.send_packet(hop_packet)
    await asyncio.sleep(0.3)
    assert inbound.queue.empty(), "hop_count 超限的信包不应投递给 bot"
    assert any("环路保护丢弃信包" in record.message for record in caplog.records)
    assert await traces.drain(wait=0.2) == [], "被丢弃的信包不应产生留痕副本"


# ---------------------------------------------------------------------------
# 控制接口：注册 / 注销 / 模块清单 / 动态协议 / 动作清单
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hub_control_interfaces_and_dynamic_protocol(hub_fixture: HubFixture) -> None:
    await hub_fixture.client("data", trace_subscriber=True)
    bot = await hub_fixture.client("bot")
    qq = await hub_fixture.client("qq_sdk")

    modules = await bot.list_modules()
    names = {item["module_name"] for item in modules}
    assert {"data", "bot", "qq_sdk"} <= names
    assert next(item for item in modules if item["module_name"] == "data")["description"] == "data 测试模块"

    @bot.register_action(
        "echo",
        "回显动作",
        params={"type": "object", "properties": {"text": {"type": "string"}}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}, "text": {"type": "string"}}},
    )
    async def _echo(payload: dict[str, Any]) -> dict[str, Any]:
        return action_ok(text=payload.get("text", ""))

    actions = await qq.list_actions("bot")
    action_names = {item["action_name"] for item in actions}
    assert {"list_actions", "echo"} <= action_names
    assert (await qq.call_action("bot", "echo", {"text": "hi"}))["text"] == "hi"

    # 动态协议注册：编号格式 {module}.{sub_id}，重复注册幂等
    schema = {"type": "object", "properties": {"kind": {"type": "string"}}}
    protocol_id = await qq.register_protocol("observation", schema)
    assert protocol_id == "qq_sdk.1"
    assert await qq.register_protocol("observation", schema) == protocol_id
    second_id = await qq.register_protocol("emotion", {"type": "object"})
    assert second_id == "qq_sdk.2"

    # 握手：接收方取格式说明，注册方记录握手对端
    assert await bot.handshake_protocol("qq_sdk", protocol_id) == schema

    # 注销：模块下线 -> 协议失效通知推给握过手的 bot，模块清单同步移除
    invalidation_task = asyncio.create_task(wait_control(bot, op="protocol_invalidated"))
    await asyncio.sleep(0)  # 让回调先挂上，再触发注销
    await qq.stop()
    invalidation = await invalidation_task
    assert invalidation.payload["module_name"] == "qq_sdk"
    assert protocol_id in invalidation.payload["protocols"]
    assert "qq_sdk" not in {item["module_name"] for item in await bot.list_modules()}

    # 工作连接保持可用
    assert (await bot.call_action("bot", "echo", {"text": "self"}))["text"] == "self"


async def wait_control(client: HubClient, *, op: str, timeout: float = 5.0) -> Packet:
    future: asyncio.Future[Packet] = asyncio.get_running_loop().create_future()

    def _on_control(packet: Packet) -> None:
        if packet.payload.get("op") == op and not future.done():
            future.set_result(packet)

    client.on_control(_on_control)
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    finally:
        client._control_callbacks.remove(_on_control)  # noqa: SLF001 - 测试需要临时回调


@pytest.mark.asyncio
async def test_duplicate_registration_rejected(hub_fixture: HubFixture) -> None:
    await hub_fixture.client("dup")
    second = HubClient("dup", "重复模块", hub_fixture.url, heartbeat_interval_sec=0.2)
    with pytest.raises(HubRegistrationError):
        await second.start(timeout=10.0)
    await second.stop()


@pytest.mark.asyncio
async def test_unreachable_feedback_is_immediate(hub_fixture: HubFixture) -> None:
    qq = await hub_fixture.client("qq_sdk")
    started = time.monotonic()
    with pytest.raises(HubUnreachableError):
        await qq.call_action("ghost", "say", {"text": "hi"}, timeout=10.0)
    assert time.monotonic() - started < 3.0, "不可达必须由中心立即反馈，而不是等超时"


@pytest.mark.asyncio
async def test_broadcast_and_single_direction_action(hub_fixture: HubFixture) -> None:
    data = await hub_fixture.client("data", trace_subscriber=True)
    bot = await hub_fixture.client("bot")
    desktop = await hub_fixture.client("desktop_pet")

    bot_messages = Collector()
    data_messages = Collector()
    bot.on_message(bot_messages)
    data.on_message(data_messages)

    await desktop.send_message(None, message_payload(text="广播"))
    assert (await bot_messages.next()).payload["segments"][0]["content"] == "广播"
    assert (await data_messages.next()).payload["segments"][0]["content"] == "广播"

    whisper_calls: list[dict[str, Any]] = []

    @desktop.register_action(
        "desktop_whisper",
        "桌宠嘀咕（单向动作，无出参）",
        params={"type": "object", "properties": {"text": {"type": "string"}}},
        returns=None,
    )
    async def _whisper(payload: dict[str, Any]) -> None:
        whisper_calls.append(payload)

    await bot.list_actions("desktop_pet")
    started = time.monotonic()
    result = await bot.call_action("desktop_pet", "desktop_whisper", {"text": "好困"}, timeout=10.0)
    assert result is None, "单向动作不应等待回喂"
    assert time.monotonic() - started < 1.0
    for _ in range(100):
        if whisper_calls:
            break
        await asyncio.sleep(0.02)
    assert whisper_calls == [{"text": "好困"}]


@pytest.mark.asyncio
async def test_heartbeat_timeout_marks_module_offline(hub_fixture: HubFixture) -> None:
    bot = await hub_fixture.client("bot")
    await hub_fixture.raw_register("silent")
    assert "silent" in {item["module_name"] for item in await bot.list_modules()}

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        names = {item["module_name"] for item in await bot.list_modules()}
        if "silent" not in names:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("心跳超时的模块未被中心摘除")


@pytest.mark.asyncio
async def test_dynamic_protocol_routing_and_schema_guard(hub_fixture: HubFixture) -> None:
    bot = await hub_fixture.client("bot")
    pet = await hub_fixture.client("desktop_pet")
    protocol_id = await pet.register_protocol("observation", {"type": "object"})

    observed = Collector()
    bot.on_protocol(protocol_id, observed)

    packet = Packet(
        type=protocol_id,
        from_module="desktop_pet",
        to_module="bot",
        payload={"origin": "observation", "kind": "gaze", "sensitivity": "public", "ts": now_ts()},
        timestamp=now_ts(),
    )
    await pet.send_packet(packet)
    received = await observed.next()
    assert received.type == protocol_id
    assert received.payload["kind"] == "gaze"

    # 非法信包（缺字段/多字段）在客户端侧就被拒绝，不可能进入路由。
    with pytest.raises(PacketValidationError):
        Packet.from_dict({"type": PROTOCOL_MESSAGE, "from_module": "bot", "to_module": "data", "timestamp": now_ts()})
    with pytest.raises(PacketValidationError):
        Packet.from_dict(
            {
                "type": PROTOCOL_MESSAGE,
                "from_module": "bot",
                "to_module": "data",
                "payload": {},
                "timestamp": now_ts(),
                "extra_field": 1,
            }
        )

    # 非法负载在 HubClient 侧被拒绝
    with pytest.raises(Exception):
        await pet.send_message("bot", {"platform": "qq"})


@pytest.mark.asyncio
async def test_protocol_sub_id_persists_across_restart(hub_fixture: HubFixture, tmp_path: Path) -> None:
    store = tmp_path / "protocol_sub_ids.json"
    watcher = await hub_fixture.client("bot")
    first = HubClient(
        "persist_mod",
        "持久化测试",
        hub_fixture.url,
        heartbeat_interval_sec=0.2,
        protocol_store_path=store,
    )
    await first.start(timeout=10.0)
    protocol_id = await first.register_protocol("obs", {"type": "object"})
    await first.stop()
    assert json.loads(store.read_text(encoding="utf-8")) == {"obs": 1}

    # 注销是异步生效的：等中心确认下线后再以同名模块重连，验证子编号恢复。
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if "persist_mod" not in {item["module_name"] for item in await watcher.list_modules()}:
            break
        await asyncio.sleep(0.02)
    else:
        pytest.fail("模块注销后未从中心下线")

    second = HubClient(
        "persist_mod",
        "持久化测试",
        hub_fixture.url,
        heartbeat_interval_sec=0.2,
        protocol_store_path=store,
    )
    await second.start(timeout=10.0)
    try:
        assert await second.register_protocol("obs", {"type": "object"}) == protocol_id
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_shared_trace_and_message_are_distinct(hub_fixture: HubFixture) -> None:
    data = await hub_fixture.client("data", trace_subscriber=True)
    bot = await hub_fixture.client("bot")
    traces = Collector()
    data.on_trace(traces)
    await bot.send_message("data", message_payload(text="直达"))
    direct = await wait_message(data)
    assert direct.to_module == "data"
    assert direct.payload["segments"][0]["content"] == "直达"

    # 直发 data 的信包不再产生副本；但其它信包仍会留痕。
    await bot.send_message(None, message_payload(text="广播"))
    trace = await traces.next()
    assert trace.payload["packet"]["payload"]["segments"][0]["content"] == "广播"


async def wait_message(client: HubClient, *, timeout: float = 5.0) -> Packet:
    queue: asyncio.Queue[Packet] = asyncio.Queue()

    def _collect(packet: Packet) -> None:
        queue.put_nowait(packet)

    client.on_message(_collect)
    try:
        return await asyncio.wait_for(queue.get(), timeout=timeout)
    finally:
        client._message_callbacks.remove(_collect)  # noqa: SLF001


# ---------------------------------------------------------------------------
# 公共工具：路径安全、UTF-8、向量客户端
# ---------------------------------------------------------------------------


def test_packet_shell_is_exactly_five_fields() -> None:
    packet = Packet(
        type=PROTOCOL_MESSAGE,
        from_module="bot",
        to_module=None,
        payload={"k": "v"},
        timestamp=now_ts(),
    )
    assert set(packet.model_dump()) == {"type", "from_module", "to_module", "payload", "timestamp"}
    assert packet.to_dict()["to_module"] is None
    # 空字符串 to_module 归一化为广播
    assert Packet.from_dict({**packet.to_dict(), "to_module": ""}).to_module is None
    assert Packet(type=PROTOCOL_MESSAGE, from_module="bot", to_module="", payload={}).to_module is None
    with pytest.raises(PacketValidationError):
        Packet.from_dict({**packet.to_dict(), "from_module": "bad name!"})
    with pytest.raises(PacketValidationError):
        Packet.from_dict({**packet.to_dict(), "timestamp": float("nan")})


def test_trace_envelope_wraps_original_packet() -> None:
    original = Packet(
        type=PROTOCOL_ACTION,
        from_module="bot",
        to_module="qq_sdk",
        payload={"action_name": "say", "call_id": "c1", "kind": "request", "payload": {}},
        timestamp=now_ts(),
    )
    envelope = make_trace_push(original)
    assert envelope.type == PROTOCOL_TRACE_PUSH
    assert envelope.from_module == "hub"
    assert envelope.to_module == "data"
    assert envelope.payload["packet"] == original.to_dict()


def test_path_utils_rejects_escape_and_keeps_utf8(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(PathSecurityError):
        normalize_rel_path("../outside.txt")
    with pytest.raises(PathSecurityError):
        normalize_rel_path("C:/Windows/system32/drivers/etc/hosts")
    with pytest.raises(PathSecurityError):
        normalize_rel_path("/etc/passwd")
    with pytest.raises(PathSecurityError):
        safe_resolve_path(root, "../escape.txt")

    assert normalize_rel_path("docs\\子目录\\笔记.md") == "docs/子目录/笔记.md"
    target = safe_resolve_path(root, "docs/子目录/笔记.md")
    write_text_utf8(target, "你好，世界\nline2")
    assert read_text_utf8(target) == "你好，世界\nline2"
    assert target.read_bytes().startswith("你好".encode("utf-8"))
    with pytest.raises(PathSecurityError):
        safe_resolve_path(root, "docs/../../escape.txt")


class _EmbeddingHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 规定的命名
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        texts = body.get("texts", [])
        embeddings = [[1.0] + [0.0] * 1023 for _ in texts]
        payload = json.dumps({"model_version": "bge-m3-v1", "embeddings": embeddings}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖标准库签名
        return


@pytest.mark.asyncio
async def test_embedding_client_normalizes_and_validates() -> None:
    server = ThreadingHTTPServer((HOST, 0), _EmbeddingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = EmbeddingClient(f"http://{HOST}:{server.server_address[1]}", max_retries=1)
    try:
        vectors = await client.embed(["记忆一", "记忆二"])
        assert len(vectors) == 2
        assert all(len(vector) == 1024 for vector in vectors)
        assert all(abs(sum(value * value for value in vector) - 1.0) < 1e-6 for vector in vectors)
        assert (await client.embed_one("记忆三"))[0] > 0

        with pytest.raises(EmbeddingServiceError):
            await client._parse_embeddings({"embeddings": [[1.0, 2.0]]}, expected=1, normalize=True)  # noqa: SLF001
    finally:
        await client.aclose()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_hub_control_packet_shape() -> None:
    packet = make_hub_control("bot", "list_modules", {"call_id": "abc"}, to_module="hub")
    assert packet.type == PROTOCOL_HUB_CONTROL
    assert packet.payload["op"] == "list_modules"
    assert packet.payload["call_id"] == "abc"
    error = make_hub_control("hub", "unreachable", {"ok": False, "error_kind": ERROR_BAD_PAYLOAD}, to_module="bot")
    assert error.payload["ok"] is False
