"""M6 验收：QQ 扇出/过滤/高危开关、桌宠单向与隐私、启动器 CheckOnly。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time

import httpx
import pytest
import pytest_asyncio
import websockets

from common.hub_client import HubClient
from common.packet import MessagePayload, Packet
from hub.server import HubServer
from modules.bot_core.llm_client import LLMResponse
from modules.bot_core.main import BotService
from modules.bot_core.persona_manager import DEFAULT_SEED_FILES
from modules.desktop_pet.pet_module import DesktopPetService
from modules.qq_sdk.actions import QQActions
from modules.qq_sdk.main import QQService

HOST = "127.0.0.1"


@pytest_asyncio.fixture
async def cluster(tmp_path):
    server = HubServer(host=HOST, port=0, heartbeat_interval_sec=0.5, heartbeat_timeout_sec=15.0, sweep_interval_sec=0.2)
    await server.start()
    url = f"ws://{HOST}:{server.port}"
    config = {"hub": {"host": HOST, "port": server.port}}
    qq_config = {
        "reverse_ws_host": HOST,
        "reverse_ws_port": 0,
        "account_bindings": {"10001": "persona_alpha"},
        "group_bindings": {"900001": ["persona_alpha", "persona_beta"]},
        "social_action_config": {},
        "filter_config": {"system_msg": True, "self_echo": True, "pure_emoji": False},
        "pacing_config": {"base_delay_ms": 1, "ms_per_char": 0},
    }
    pet_config = {"channel_ref": "main", "owner_ref": "master_desktop", "owner_name": "主人", "personas_visible": ["persona_alpha", "persona_beta"]}
    qq = QQService(config, qq_config)
    pet = DesktopPetService(config, pet_config)
    qq.actions.register()
    await qq.client.start()
    await qq.server.start()
    await pet.connect()
    bot = HubClient("bot", "E2E 捕获", url, heartbeat_interval_sec=0.5)
    await bot.start()
    messages: asyncio.Queue = asyncio.Queue()
    observations: list = []
    bot.on_message(lambda packet: messages.put_nowait(packet))
    bot.on_protocol("desktop_pet.1", lambda packet: observations.append(packet))
    onebot_sent: list[dict] = []
    onebot = await websockets.connect(f"ws://{HOST}:{qq.server.bound_port}/onebot/v11/ws", additional_headers={"X-Self-ID": "10001"}, ping_interval=None)

    async def onebot_responder():
        async for raw in onebot:
            event = json.loads(raw)
            if "echo" in event:
                onebot_sent.append(event)
                await onebot.send(json.dumps({"status": "ok", "retcode": 0, "data": {"message_id": str(len(onebot_sent))}, "echo": event["echo"]}))

    responder = asyncio.create_task(onebot_responder())

    class Ctx:
        """测试上下文容器。"""

    ctx = Ctx()
    ctx.server, ctx.qq, ctx.pet, ctx.bot, ctx.onebot = server, qq, pet, bot, onebot
    ctx.messages, ctx.observations, ctx.sent, ctx.responder = messages, observations, onebot_sent, responder
    try:
        yield ctx
    finally:
        responder.cancel()
        await onebot.close()
        await bot.stop()
        await pet.client.stop()
        await qq.server.stop()
        await qq.client.stop()
        await server.stop()


async def send_event(ctx, event: dict) -> None:
    await ctx.onebot.send(json.dumps(event))


def group_event(message_id: str, text: str = "大家好", user_id: str = "222") -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "self_id": 10001,
        "group_id": 900001,
        "user_id": int(user_id),
        "message_id": message_id,
        "sender": {"user_id": int(user_id), "nickname": "群友"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


def private_event(message_id: str, text: str = "私聊") -> dict:
    return {
        "post_type": "message",
        "message_type": "private",
        "self_id": 10001,
        "user_id": 333,
        "message_id": message_id,
        "sender": {"user_id": 333, "nickname": "好友"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


@pytest.mark.asyncio
async def test_qq_fanout_filter_and_high_risk_guard(cluster) -> None:
    await send_event(cluster, group_event("m1"))
    first = await asyncio.wait_for(cluster.messages.get(), 5)
    second = await asyncio.wait_for(cluster.messages.get(), 5)
    receivers = {packet.payload["receiver"]["ref"] for packet in (first, second)}
    assert receivers == {"persona_alpha", "persona_beta"}
    assert first.payload["message_id"] == second.payload["message_id"] == "m1"
    assert first.type == "proto.message"

    await send_event(cluster, private_event("m2"))
    private = await asyncio.wait_for(cluster.messages.get(), 5)
    assert private.payload["scene"] == "private" and private.payload["receiver"]["ref"] == "persona_alpha"

    await send_event(cluster, group_event("m3", user_id="10001"))
    await send_event(cluster, {"post_type": "meta_event", "meta_event_type": "heartbeat"})
    await send_event(cluster, {"post_type": "notice", "notice_type": "group_increase", "user_id": 444})
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(cluster.messages.get(), 0.8)

    probe = HubClient("probe", "动作检查", f"ws://{HOST}:{cluster.server.port}", heartbeat_interval_sec=0.5)
    await probe.start()
    try:
        actions = {item["action_name"]: item for item in await probe.list_actions("qq_sdk")}
        assert {"say", "poke", "get_group_members"} <= set(actions)
        assert not {"kick_member", "mute_all", "set_admin"} & set(actions)
        assert "at_all" not in actions["say"]["params"]["properties"]
        rejected = await probe.call_action("qq_sdk", "say", {"channel_ref": "900001", "self_id": "10001", "text": "x", "at_all": True})
        assert rejected["ok"] is False and rejected["error_kind"] == "permission_denied"

        await probe.call_action("qq_sdk", "say", {"channel_ref": "900001", "self_id": "10001", "text": "第一句"})
        await probe.call_action("qq_sdk", "say", {"channel_ref": "900001", "self_id": "10001", "text": "第二句"})
        texts = [
            segment["data"]["text"]
            for event in cluster.sent
            for segment in event.get("params", {}).get("message", [])
            if segment.get("type") == "text"
        ]
        assert texts == ["第一句", "第二句"]
    finally:
        await probe.stop()


@pytest.mark.asyncio
async def test_qq_friend_request_event_flow(cluster) -> None:
    await send_event(
        cluster,
        {
            "post_type": "request",
            "request_type": "friend",
            "self_id": 10001,
            "user_id": 444,
            "flag": "req_01",
            "comment": "加个好友",
        },
    )
    request_packet = await asyncio.wait_for(cluster.messages.get(), 5)
    assert request_packet.payload["scene"] == "friend_request"
    assert request_packet.payload["receiver"]["ref"] == "persona_alpha"

    probe = HubClient("probe", "好友审批", f"ws://{HOST}:{cluster.server.port}", heartbeat_interval_sec=0.5)
    await probe.start()
    try:
        await probe.list_actions("qq_sdk")
        result = await probe.call_action(
            "qq_sdk",
            "agree_friend_request",
            {"self_id": "10001", "request_id": "req_01", "action": "agree"},
        )
        assert result["ok"] is True
    finally:
        await probe.stop()
    for _ in range(50):
        if any(event.get("action") == "set_friend_add_request" for event in cluster.sent):
            break
        await asyncio.sleep(0.05)
    approval = next(event for event in cluster.sent if event.get("action") == "set_friend_add_request")
    assert approval["params"]["flag"] == "req_01"
    assert approval["params"]["approve"] is True


@pytest.mark.asyncio
async def test_qq_per_channel_pacing_timing(cluster) -> None:
    cluster.qq.actions.pacing = {"base_delay_ms": 120, "ms_per_char": 0}
    probe = HubClient("probe", "节奏检查", f"ws://{HOST}:{cluster.server.port}", heartbeat_interval_sec=0.5)
    await probe.start()
    try:
        started = time.monotonic()
        for text in ("第一句", "第二句", "第三句"):
            await probe.call_action(
                "qq_sdk",
                "say",
                {"channel_ref": "900001", "self_id": "10001", "text": text, "scene": "group"},
                timeout=10.0,
            )
        elapsed = time.monotonic() - started
    finally:
        await probe.stop()
    texts = [
        segment["data"]["text"]
        for event in cluster.sent
        for segment in event.get("params", {}).get("message", [])
        if segment.get("type") == "text"
    ]
    assert texts == ["第一句", "第二句", "第三句"]
    assert elapsed >= 0.3


@pytest.mark.asyncio
async def test_qq_native_face_segment_is_preserved(cluster) -> None:
    event = group_event("m-face")
    event["message"] = [{"type": "face", "data": {"id": "14"}}]
    await send_event(cluster, event)
    packet = await asyncio.wait_for(cluster.messages.get(), 5)
    assert packet.payload["segments"] == [{"type": "text", "content": "[QQ原生表情:14]"}]


def test_high_risk_actions_are_configurable() -> None:
    class DummyClient:
        def __init__(self) -> None:
            self.specs = {}

        def register_action(self, name, description, **kwargs):
            def decorator(handler):
                self.specs[name] = kwargs
                return handler

            return decorator

    class DummyServer:
        """动作测试用空服务端。"""

    client = DummyClient()
    actions = QQActions(client, DummyServer(), {"social_action_config": {"at_all": True, "kick_member": True}})
    actions.register()
    assert "kick_member" in actions.action_names()
    assert "at_all" in client.specs["say"]["params"]["properties"]


@pytest.mark.asyncio
async def test_desktop_fanout_whisper_and_privacy(cluster) -> None:
    count = await cluster.pet.submit_input("主人你好")
    assert count == 2
    first = await asyncio.wait_for(cluster.messages.get(), 5)
    second = await asyncio.wait_for(cluster.messages.get(), 5)
    assert {first.payload["receiver"]["ref"], second.payload["receiver"]["ref"]} == {"persona_alpha", "persona_beta"}
    assert first.payload["platform"] == "desktop" and first.payload["scene"] == "private"

    await cluster.bot.list_actions("desktop_pet")
    result = await cluster.bot.call_action("desktop_pet", "desktop_whisper", {"persona_id": "persona_alpha", "channel_ref": "main", "text": "（小声）好困"}, timeout=5)
    assert result is None
    actions = {item["action_name"] for item in await cluster.bot.list_actions("desktop_pet")}
    assert {
        "desktop_say", "desktop_whisper", "desktop_clear_bubble", "desktop_play_anim",
        "desktop_move", "desktop_throw", "desktop_set_sleep", "desktop_get_pose",
        "desktop_sense_environment", "desktop_register_menu", "desktop_unregister_menu",
    } <= actions
    for _ in range(60):
        if cluster.pet.skin.whispers:
            break
        await asyncio.sleep(0.05)
    assert cluster.pet.skin.whispers and cluster.pet.skin.whispers[-1]["text"] == "（小声）好困"

    await cluster.pet.emit_observation({"kind": "gaze", "content": {"looking": True}})
    assert cluster.pet.skin.public_reactions == 1
    for _ in range(60):
        if cluster.observations:
            break
        await asyncio.sleep(0.05)
    assert len(cluster.observations) == 1 and cluster.observations[0].payload["sensitivity"] == "public"

    await cluster.pet.emit_observation({"kind": "screen_scene", "content": {"app": "Code", "title": "secret"}})
    assert cluster.pet.skin.public_reactions == 1  # private 不触发本地动画回调
    for _ in range(60):
        if len(cluster.observations) >= 2:
            break
        await asyncio.sleep(0.05)
    assert len(cluster.observations) == 2 and cluster.observations[1].payload["sensitivity"] == "private"


class ScriptedLLM:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def chat(self, messages, tools=None, **_kwargs):
        self.calls += 1
        response = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return LLMResponse(
            content=response.get("content", ""),
            tool_calls=response.get("tool_calls", []),
            model="fake-llm",
            input_tokens=10,
            output_tokens=5,
        )

    async def aclose(self) -> None:
        return None


@pytest.fixture(scope="module")
def model_service() -> str:
    base_url = f"http://{HOST}:18795"
    probe = httpx.Client(timeout=2.0)
    process = None
    try:
        try:
            existing = probe.get(f"{base_url}/health")
        except httpx.HTTPError:
            existing = None
        if existing is None or existing.status_code != 200 or existing.json().get("status") != "ok":
            for attempt in range(3):
                process = subprocess.Popen(
                    [sys.executable, "-m", "services.local_models.main", "--port", "18795", "--log-level", "WARNING"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.time() + 600
                while time.time() < deadline:
                    if process.poll() is not None:
                        break
                    try:
                        response = probe.get(f"{base_url}/health", timeout=5.0)
                        if response.status_code == 200 and response.json().get("status") == "ok":
                            break
                    except httpx.HTTPError:
                        response = None
                    time.sleep(1.0)
                else:
                    break
                if process.poll() is None:
                    break
                # 常见于上一模块的本地模型进程刚退出、GPU 还没释放；等一会重试。
                process.wait(timeout=10)
                process = None
                time.sleep(5 * (attempt + 1))
            if process is None or process.poll() is not None:
                returncode = None if process is None else process.returncode
                raise RuntimeError(f"本地小模型服务进程提前退出/未就绪: returncode={returncode}")
        yield base_url
    finally:
        probe.close()
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


@pytest_asyncio.fixture
async def hub_only():
    server = HubServer(host=HOST, port=0, heartbeat_interval_sec=0.5, heartbeat_timeout_sec=15.0, sweep_interval_sec=0.2)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_bot_timers_reflection_and_emotion_push(hub_only, model_service, tmp_path) -> None:
    config = {
        "hub": {"host": HOST, "port": hub_only.port},
        "local_models": {"base_url": model_service},
        "llm": {"base_url": "http://127.0.0.1:1/v1", "model": "fake-llm", "pricing": {"fake-llm": {"input": 1.0, "output": 2.0}}},
        "bot_core": {"scheduler": {"reflection_interval_sec": 99999, "spontaneous_interval_sec": 99999, "sleep_check_sec": 99999}},
        "paths": {"bot_private": str(tmp_path / "bot_private")},
    }
    service = BotService(config, tmp_path)
    service.persona.ensure_persona("persona_test", dict(DEFAULT_SEED_FILES))
    desktop = HubClient("desktop_pet", "情绪接收", f"ws://{HOST}:{hub_only.port}", heartbeat_interval_sec=0.5)
    await desktop.start()
    emotions: list = []
    desktop.on_protocol("bot.1", lambda packet: emotions.append(packet))
    try:
        await service.client.start()
        service.emotion_protocol = await service.client.register_protocol("emotion", {"type": "object"})
        service.persona.stage_thought("persona_test", "今天想起一件小事", "timer")

        reflection = {
            "diary": "今天主人提到了猫，我记下了这份偏爱。",
            "proposals": [],
        }
        extraction = {"facts": [{"content": "主人喜欢猫", "subject": ["qq:111"], "topic": None}]}
        service.llm = ScriptedLLM([{"content": json.dumps(reflection)}, {"content": json.dumps(extraction)}])
        service.assembler.llm = service.llm

        result = await service.trigger_reflection("persona_test", date="2026-12-12")
        assert result["extracted_facts"] == 1
        assert (tmp_path / "bot_private" / "persona_test" / "diaries" / "2026-12-12.md").is_file()
        assert service.persona.list_staged_thoughts("persona_test") == []
        facts = await service.memory.query("persona_test", context="猫", limit=5)
        assert any(fact["source"] == "diary" and "猫" in fact["content"] for fact in facts["facts"])

        spontaneous = {"emotion_delta": {"happy": 0.2}, "stage_thought": "想和主人聊聊", "want_to_act": False}
        service.llm = ScriptedLLM([{"content": json.dumps(spontaneous)}])
        service.assembler.llm = service.llm
        outcome = await service.trigger_spontaneous("persona_test")
        assert outcome["emotions"]["happy"] > 0
        assert service.persona.emotion_state("persona_test")["happy"] > 0
        assert [item["content"] for item in service.persona.list_staged_thoughts("persona_test")] == ["想和主人聊聊"]
        for _ in range(60):
            if emotions:
                break
            await asyncio.sleep(0.05)
        assert emotions and emotions[0].payload["persona_id"] == "persona_test"
        assert emotions[0].payload["emotions"]["happy"] > 0

        # TC-M6-09：1 秒节流窗口内第二次情绪推送必须被抑制
        service._last_emotion_push = 0.0
        before = len(emotions)
        await service.push_emotion("persona_test", {"happy": 0.9})
        for _ in range(60):
            if len(emotions) > before:
                break
            await asyncio.sleep(0.05)
        assert len(emotions) == before + 1
        await service.push_emotion("persona_test", {"happy": 0.95})
        await asyncio.sleep(0.2)
        assert len(emotions) == before + 1
    finally:
        await service.client.stop()
        await service.native.aclose()
        await service.embedding.aclose()
        await desktop.stop()


def test_launcher_check_only() -> None:
    from scripts.launcher import check_only

    assert check_only() == 0


@pytest.mark.asyncio
async def test_message_callback_can_call_actions_without_deadlock(hub_only) -> None:
    from common.packet import action_ok

    url = f"ws://{HOST}:{hub_only.port}"
    echo = HubClient("echo", "回显", url, heartbeat_interval_sec=0.5)
    bot = HubClient("bot", "回调内调用动作", url, heartbeat_interval_sec=0.5)

    @echo.register_action(
        "ping",
        "回显",
        params={"type": "object", "properties": {}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    )
    async def _ping(payload):
        return action_ok(pong=True)

    results: list = []

    async def on_message(packet):
        results.append(await bot.call_action("echo", "ping", {}, timeout=10.0))

    bot.on_message(on_message)
    await echo.start()
    await bot.start()
    try:
        payload = {
            "platform": "desktop",
            "scene": "private",
            "session_id": "s",
            "message_id": "cb-1",
            "sender": {"platform": "desktop", "ref": "u", "name": "u", "kind": "user"},
            "receiver": {"platform": "desktop", "ref": "p", "name": "p", "kind": "persona"},
            "segments": [{"type": "text", "content": "hi"}],
            "raw": {},
        }
        await echo.send_message("bot", payload)
        for _ in range(100):
            if results:
                break
            await asyncio.sleep(0.05)
        assert results and results[0]["pong"] is True
    finally:
        await bot.stop()
        await echo.stop()


def test_launcher_real_start_and_stop() -> None:
    from scripts.launcher import CORE, Launcher, wait_port

    spec = next(item for item in CORE if item["id"] == "hub")
    launcher = Launcher(sys.executable, "WARNING")
    assert wait_port(18790, 1.0) is False
    launcher.processes["hub"] = launcher.start_one(spec)
    try:
        assert wait_port(18790, 20.0) is True
    finally:
        launcher.stop_all()
    assert wait_port(18790, 3.0) is False


def test_desktop_pet_gui_window() -> None:
    from modules.desktop_pet.skin_ui import PetWindow

    window = PetWindow("modules/desktop_pet/assets/main-character.png")
    received: list[str] = []
    window.on_submitted(received.append)
    try:
        assert window._frames and "idle" in window._frames
        assert len(window._available) >= 100
        window.set_animation("点击回应-开心跃动")
        assert window._animation == "点击回应-开心跃动"
        window.consume_emotion("persona_alpha", {"happy": 0.8})
        assert window._animation == "happy"
        window.set_whisper("persona_alpha", "好困")
        assert "好困" in window.bubble.cget("text")
        window.show_input()
        window.input.insert(0, "你好")
        window._submit()
        assert received == ["你好"]
    finally:
        window.close()


def test_launcher_crash_recovery_restarts_module() -> None:
    import threading

    from scripts.launcher import CORE, Launcher, wait_port

    spec = next(item for item in CORE if item["id"] == "hub")
    launcher = Launcher(sys.executable, "WARNING")
    process = launcher.start_one(spec)
    launcher.processes["hub"] = process
    assert wait_port(18790, 20.0)
    thread = threading.Thread(target=launcher.monitor, daemon=True)
    thread.start()
    try:
        process.kill()
        process.wait(timeout=10)
        deadline = time.time() + 40.0
        while time.time() < deadline:
            current = launcher.processes.get("hub")
            if current is not None and current.pid != process.pid and wait_port(18790, 1.0):
                break
            time.sleep(0.5)
        else:
            raise AssertionError("launcher 未在 40 秒内重启崩溃的 hub")
        assert launcher.processes["hub"].pid != process.pid
    finally:
        launcher.stopping = True
        launcher.stop_all()
    assert wait_port(18790, 3.0) is False

