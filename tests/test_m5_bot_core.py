"""M5 验收测试：三断点组装、语音前置转写、单向动作、人格演化、校验器与 Windows 沙盒。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from common.hub_client import HubClient
from common.packet import action_ok
from hub.server import HubServer
from modules.bot_core.assembler import Assembler, ToolSpec
from modules.bot_core.cost.tracker import CostTracker
from modules.bot_core.llm_client import LLMClient, LLMResponse
from modules.bot_core.memory.service import DataGateway, MemoryService
from modules.bot_core.native_tools import NativeTools
from modules.bot_core.persona_manager import PersonaManager
from modules.bot_core.sandbox_win32 import SandboxLimits
from modules.bot_core.selfbuilt_tools import SelfbuiltToolManager
from modules.bot_core.session.manager import SessionManager
from modules.bot_core.validators import ToolValidationError
from modules.bot_core.whitelist.manager import WhitelistManager
from modules.data_store.handlers import register_actions as register_data_actions
from modules.data_store.repository import DataStoreRepository
from modules.file_store.handlers import register_actions as register_file_actions
from modules.file_store.storage import FileStore

HOST = "127.0.0.1"
MODEL_PORT = 18795
PERSONA = "persona_alpha"


# ---------------------------------------------------------------------------
# 真实本地小模型服务
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def model_service() -> str:
    import subprocess
    import sys

    base_url = f"http://{HOST}:{MODEL_PORT}"
    probe = httpx.Client(timeout=2.0)
    try:
        try:
            existing = probe.get(f"{base_url}/health")
        except httpx.HTTPError:
            existing = None
        if existing is not None and existing.status_code == 200 and existing.json().get("status") == "ok":
            yield base_url
            return
        process = subprocess.Popen(
            [sys.executable, "-m", "services.local_models.main", "--port", str(MODEL_PORT), "--log-level", "WARNING"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 240
            while time.time() < deadline:
                try:
                    response = probe.get(f"{base_url}/health", timeout=5.0)
                    if response.status_code == 200 and response.json().get("status") == "ok":
                        break
                except httpx.HTTPError:
                    response = None
                time.sleep(1.0)
            else:
                raise RuntimeError("本地小模型服务未在 240 秒内就绪")
            yield base_url
        finally:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    finally:
        probe.close()


class ScriptedLLM:
    """测试替身：按脚本返回固定的大模型响应，只用于替代外部付费 LLM。"""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []
        self.last_tools: list[dict[str, Any]] | None = None
        self.last_kwargs: dict[str, Any] = {}
        self.budget_tracker: Any | None = None

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kwargs: Any) -> LLMResponse:
        self.calls.append(messages)
        self.last_tools = tools
        self.last_kwargs = kwargs
        response = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if self.budget_tracker is not None:
            self.budget_tracker.record(
                str(response.get("model", "fake-llm")),
                12,
                4,
                scene=str(kwargs.get("scene", "external_message")),
            )
        calls: list[dict[str, Any]] = []
        for index, raw in enumerate(response.get("tool_calls", [])):
            function = raw.get("function") if isinstance(raw, dict) else None
            if not isinstance(function, dict):
                continue
            arguments = function.get("arguments") or {}
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
            calls.append(
                {
                    "id": str(raw.get("id", f"call-{index}")),
                    "name": str(function.get("name", "")),
                    "arguments": arguments,
                }
            )
        return LLMResponse(
            content=response.get("content", "") or "",
            tool_calls=calls,
            model=response.get("model", "fake-llm"),
            input_tokens=12,
            output_tokens=4,
        )

    async def aclose(self) -> None:
        return None


class StubNative(NativeTools):
    """测试替身：只替换 ASR 外部服务，识图/搜索/取网页仍走真实实现。"""

    def __init__(self, *args: Any, transcript: str = "你好，我是语音消息", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.transcript = transcript
        self.transcribed: list[dict[str, Any]] = []

    async def transcribe_audio(self, audio_ref: dict[str, Any]) -> dict[str, Any]:
        self.transcribed.append(audio_ref)
        return {"text": self.transcript, "language": "zh"}


class M5Cluster:
    def __init__(self, server: HubServer, root: Path) -> None:
        self.server = server
        self.root = root
        self.clients: list[HubClient] = []
        self.embedding = None
        self.llm = ScriptedLLM([{"content": "好的。"}])
        self.native: StubNative | None = None
        self.assembler: Assembler | None = None
        self.selfbuilt: SelfbuiltToolManager | None = None
        self.whitelist: WhitelistManager | None = None
        self.sessions: SessionManager | None = None
        self.persona: PersonaManager | None = None
        self.costs: CostTracker | None = None

    @property
    def url(self) -> str:
        return f"ws://{HOST}:{self.server.port}"

    async def client(self, name: str, **kwargs: Any) -> HubClient:
        client = HubClient(
            name,
            f"{name} 测试模块",
            self.url,
            heartbeat_interval_sec=0.2,
            reconnect_backoff_sec=(0.1, 0.2),
            request_timeout_sec=60.0,
            **kwargs,
        )
        await client.start(timeout=15.0)
        self.clients.append(client)
        return client

    async def stop(self) -> None:
        for client in reversed(self.clients):
            await client.stop()
        if self.native is not None:
            await self.native.aclose()
        if self.embedding is not None:
            await self.embedding.aclose()


@pytest_asyncio.fixture
async def cluster(tmp_path: Path, model_service: str):
    from common.embedding_client import EmbeddingClient

    server = HubServer(host=HOST, port=0, heartbeat_interval_sec=0.5, heartbeat_timeout_sec=15.0, sweep_interval_sec=0.2)
    await server.start()
    instance = M5Cluster(server, tmp_path)
    embedding = EmbeddingClient(model_service, timeout=30.0)
    repository = DataStoreRepository(tmp_path / "data" / "data.db", embedding)
    data = await instance.client("data", trace_subscriber=True)
    register_data_actions(data, repository)
    data.on_trace(repository.ingest_trace)
    file_client = await instance.client("file")
    register_file_actions(file_client, FileStore(tmp_path / "file_store"))

    desktop = await instance.client("desktop_pet")
    whisper_calls: list[dict[str, Any]] = []

    @desktop.register_action(
        "desktop_whisper",
        "桌宠嘀咕（单向动作）",
        params={"type": "object", "properties": {"text": {"type": "string"}}},
        returns=None,
    )
    async def _whisper(payload: dict[str, Any]) -> None:
        whisper_calls.append(payload)

    qq = await instance.client("qq_sdk")

    @qq.register_action(
        "say",
        "发送文本（回喂）",
        params={"type": "object", "properties": {"text": {"type": "string"}}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    )
    async def _say(payload: dict[str, Any]) -> dict[str, Any]:
        return action_ok(msg_id="m1", status="sent")

    personae = tmp_path / "bot_private"
    persona = PersonaManager(personae, embedding)
    persona.ensure_persona(PERSONA)
    persona.ensure_persona("persona_beta")
    memory = MemoryService(personae, embedding, DataGateway(data))
    whitelist = WhitelistManager(tmp_path / "whitelist.db")
    sessions = SessionManager(tmp_path / "sessions.db", data)
    costs = CostTracker(tmp_path / "costs.db", {"fake-llm": {"input": 1.0, "output": 2.0}})
    instance.llm.budget_tracker = costs
    native = StubNative(
        file_client,
        model_base_url=model_service,
        allowed_roots=[tmp_path],
    )
    generated = {
        "code": 'def run(params):\n    return {"echo": int(params.get("x", 0)) * 2}\n',
        "contract": {"params": {"type": "object"}, "returns": {"type": "object"}},
    }

    async def _generator(description: str, persona_id: str) -> dict[str, Any]:
        return generated

    selfbuilt = SelfbuiltToolManager(tmp_path / "selfbuilt.db", tmp_path / "selfbuilt", code_generator=_generator)
    assembler = Assembler(
        data,
        memory=memory,
        whitelist=whitelist,
        sessions=sessions,
        persona=persona,
        costs=costs,
        native=native,
        selfbuilt=selfbuilt,
        llm=instance.llm,
        enable_post_extraction=False,
    )
    instance.embedding = embedding
    instance.native = native
    instance.assembler = assembler
    instance.selfbuilt = selfbuilt
    instance.whitelist = whitelist
    instance.sessions = sessions
    instance.persona = persona
    instance.costs = costs
    instance.whisper_calls = whisper_calls  # type: ignore[attr-defined]
    instance.data = data  # type: ignore[attr-defined]
    instance.qq = qq  # type: ignore[attr-defined]
    try:
        yield instance
    finally:
        await instance.stop()
        await server.stop()


def _msg_payload(*, text: str = "你好", persona: str = PERSONA, audio_handle: str | None = None) -> dict[str, Any]:
    segments: list[dict[str, Any]] = [{"type": "text", "content": text}]
    if audio_handle:
        segments = [
            {
                "type": "file",
                "file_ref": {"category": "audio", "handle": audio_handle, "name": "voice.silk"},
            }
        ]
    return {
        "platform": "qq",
        "scene": "group",
        "session_id": "900001",
        "message_id": f"m-{time.time_ns()}",
        "sender": {"platform": "qq", "ref": "111", "name": "主人", "kind": "user"},
        "receiver": {"platform": "qq", "ref": persona, "name": "人格", "kind": "persona"},
        "segments": segments,
        "raw": {"post_type": "message", "self_id": "10001"},
    }


# ---------------------------------------------------------------------------
# 1. 三缓存断点 / 白名单 / 外部工具全量 / 自建工具 persona 隔离
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assembler_three_breakpoints_whitelist_and_tool_scope(cluster: M5Cluster) -> None:
    assert cluster.assembler is not None
    cluster.whitelist.set(PERSONA, "fetch_url", ["qq:other"], [])
    cluster.whitelist.set(PERSONA, "web_search", ["qq:111"], [])
    cluster.whitelist.set(PERSONA, "memory.query", ["qq:111"], [])

    await cluster.sessions.create(PERSONA, "qq:111", "long_task", "qq:group:900001", "public", "写报告")
    tool = await cluster.selfbuilt.create_tool(PERSONA, "回声工具")
    assert tool["status"] == "registered"
    cluster.whitelist.set(PERSONA, tool["tool_id"], ["qq:111"], [])
    cluster.whitelist.set("persona_beta", "web_search", ["qq:other"], [])
    cluster.whitelist.set("persona_beta", "fetch_url", ["qq:111"], [])

    messages, tools, specs = await cluster.assembler.build_prompt_messages(
        PERSONA,
        "qq:111",
        "qq:group:900001",
        "public",
        _msg_payload(text="帮我写报告"),
        message_text="帮我写报告",
        message_id="m-1",
    )
    assert [message["role"] for message in messages] == ["system", "system", "user"]
    assert "大肥鱼" in messages[0]["content"] and "[核心记忆]" in messages[0]["content"]
    assert "写报告" in messages[1]["content"]  # 活跃长会话标题在 B2
    assert "在线外部模块" in messages[1]["content"]
    assert "[来源：关系与态度]" in messages[2]["content"]
    assert "[来源：记忆条目]" in messages[2]["content"]
    assert "[来源：当前消息]" in messages[2]["content"]
    assert "qq:111" in messages[2]["content"] and "self_id=10001" in messages[2]["content"]

    names = {spec.name for spec in specs}
    assert {"web_search", "memory.query", "list_actions"} <= names
    assert "fetch_url" not in names  # 白名单禁止的内置工具不注入
    assert tool["tool_id"] in names
    # 外部工具全量注入，不受白名单限制
    assert "say" not in names and "desktop_whisper" not in names  # 外部工具初始不注入
    assert "list_actions" in names
    assert all(spec.module != "data" for spec in specs)  # 外部工具初始不注入，由 list_actions 动态发现

    beta_messages, beta_tools, beta_specs = await cluster.assembler.build_prompt_messages(
        "persona_beta",
        "qq:111",
        "qq:private:111",
        "private",
        _msg_payload(persona="persona_beta"),
        message_text="你好",
        message_id="m-2",
    )
    beta_names = {spec.name for spec in beta_specs}
    assert "fetch_url" in beta_names and "web_search" not in beta_names
    assert tool["tool_id"] not in beta_names  # p1 的自建工具对 p2 不可见
    await cluster.selfbuilt.retire_tool(PERSONA, tool["tool_id"])
    assert cluster.selfbuilt.list_my_tools(PERSONA)["tools"] == []


# ---------------------------------------------------------------------------
# 2. 语音前置转写 + 单向动作闭环
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_transcription_and_one_way_action(cluster: M5Cluster) -> None:
    assert cluster.assembler is not None and cluster.native is not None
    cluster.whisper_calls.clear()
    cluster.llm._responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "call-0",
                    "type": "function",
                    "function": {"name": "list_actions", "arguments": json.dumps({"module": "desktop_pet"})},
                }
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "desktop_whisper", "arguments": json.dumps({"text": "（小声）我在听"})},
                }
            ],
        },
        {"content": "", "tool_calls": []},
    ]
    payload = _msg_payload(persona=PERSONA, audio_handle="sha256:" + "a" * 64)
    packet = await cluster.qq.send_message("bot", payload)
    await wait_for_data_message(cluster.data, payload["message_id"])

    result = await cluster.assembler.handle_message(packet)
    assert cluster.native.transcribed and cluster.native.transcribed[0]["type"] == "attachment"
    assert any("[语音转写]" in json.dumps(message, ensure_ascii=False) for message in cluster.llm.calls[0])
    assert result["llm_calls"] == 3
    assert "list_actions" in result["tools"] and "desktop_whisper" in result["tools"]
    assert cluster.whisper_calls == [{"text": "（小声）我在听", "persona_id": "persona_alpha"}]

    stored = await cluster.data.call_action(
        "data", "data.query", {"type": "message", "message_id": payload["message_id"]}, timeout=10.0
    )
    assert stored["items"][0]["plain_text"] == "你好，我是语音消息"
    costs = cluster.costs.query(scene="external_message")["summary"]
    assert costs["count"] == 3


async def wait_for_data_message(data: HubClient, message_id: str, *, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = await data.call_action(
            "data", "data.query", {"type": "message", "message_id": message_id, "limit": 1}, timeout=10.0
        )
        if (result or {}).get("items"):
            return
        await asyncio.sleep(0.1)
    raise AssertionError("数据模块未在超时内收到消息留痕")


# ---------------------------------------------------------------------------
# 3. 受控演化：身份永冻 / 漂移拦截 / 全量版本 / 回滚
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persona_evolution_guards_versions_and_rollback(cluster: M5Cluster) -> None:
    persona = cluster.persona
    assert persona is not None
    seed_style = persona.read_files(PERSONA)["style.md"]
    identity_result = await persona.propose_update(PERSONA, "identity.md", "# 身份\n我被改了\n")
    assert identity_result["status"] == "rejected_core"
    assert persona.read_files(PERSONA)["identity.md"] != "# 身份\n我被改了\n"
    assert persona.current_version(PERSONA, "identity.md") == 0

    drift = await persona.propose_update(
        PERSONA,
        "style.md",
        "# 表达风格\n\n量子计算、股票市场与区块链是完全不同的话题，这段文本与原来的说话风格毫无关系。\n",
    )
    assert drift["status"] == "rejected_drift"
    assert persona.current_version(PERSONA, "style.md") == 0

    too_long = await persona.propose_update(
        PERSONA,
        "style.md",
        seed_style + "\n" + "x" * (persona.max_file_chars + 1),
        summary="超长",
    )
    assert too_long["status"] == "rejected_length"
    assert persona.current_version(PERSONA, "style.md") == 0

    first = await persona.propose_update(PERSONA, "style.md", seed_style + "\n- 多用短句。\n", summary="第一次微调")
    assert first["status"] == "committed" and first["version"] == 1
    second = await persona.propose_update(
        PERSONA, "style.md", seed_style + "\n- 多用短句。\n- 偶尔反问。\n", summary="第二次微调"
    )
    assert second["status"] == "committed" and second["version"] == 2
    versions = persona.list_versions(PERSONA, "style.md")
    assert [item["version"] for item in versions] == [0, 1, 2]
    assert versions[0]["content"] == seed_style

    rolled = await persona.rollback(PERSONA, "style.md", 0)
    assert rolled["version"] == 3 and rolled["content"] == seed_style
    assert [item["version"] for item in persona.list_versions(PERSONA, "style.md")] == [0, 1, 2, 3]
    assert persona.read_files(PERSONA)["style.md"] == seed_style


# ---------------------------------------------------------------------------
# 4. 运行时校验器
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validators_block_ssrf_and_path_traversal(cluster: M5Cluster, tmp_path: Path) -> None:
    native = cluster.native
    assert native is not None
    for url in ("http://127.0.0.1:18790/", "http://169.254.169.254/", "file:///C:/Windows/win.ini"):
        with pytest.raises(ToolValidationError):
            await native.fetch_url(url)
    with pytest.raises(ToolValidationError):
        await native.recognize_image({"type": "path", "ref": "../../Windows/System32/cmd.exe"})
    with pytest.raises(ToolValidationError):
        await native.recognize_image({"type": "path", "ref": str(tmp_path / "missing.png")})


# ---------------------------------------------------------------------------
# 5. AST 黑名单 + Windows Job Object 沙盒 + 自建工具生命周期
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ast_blocklist_and_job_object_sandbox(cluster: M5Cluster, tmp_path: Path) -> None:
    manager = cluster.selfbuilt
    assert manager is not None

    blocked = await manager.exec_code(PERSONA, "import subprocess\nsubprocess.run(['whoami'])\n")
    assert blocked["ok"] is False and blocked["error_kind"] == "permission_denied"
    blocked_eval = await manager.exec_code(PERSONA, "eval('1+1')\n")
    assert blocked_eval["ok"] is False and "AST" in blocked_eval["error_message"]

    limits = SandboxLimits(memory_mb=128, job_memory_mb=256, cpu_seconds=2, wall_seconds=2.0)
    started = time.monotonic()
    timeout = await manager.exec_code(PERSONA, "while True:\n    pass\n", limits=limits)
    assert timeout["ok"] is False and timeout.get("timeout") is True
    assert time.monotonic() - started < 12.0

    memory = await manager.exec_code(
        PERSONA, "a = bytearray(512 * 1024 * 1024)\nresult = {'size': len(a)}\n", limits=limits
    )
    assert memory["ok"] is False and (memory.get("memory") or "MemoryError" in memory["error_message"])

    created = await manager.create_tool(PERSONA, "把输入数字乘以二")
    assert created["status"] == "registered"
    invoked = await manager.invoke_tool(PERSONA, created["tool_id"], {"x": 21})
    assert invoked["ok"] is True and invoked["result"]["echo"] == 42
    assert [item["tool_id"] for item in manager.list_my_tools(PERSONA)["tools"]] == [created["tool_id"]]
    assert manager.list_my_tools("persona_beta")["tools"] == []
    retired = await manager.retire_tool(PERSONA, created["tool_id"])
    assert retired["status"] == "retired"
    assert manager.list_my_tools(PERSONA)["tools"] == []
    assert (await manager.invoke_tool(PERSONA, created["tool_id"], {}))["ok"] is False


@pytest.mark.asyncio
async def test_suffix_truncation_preserves_prefix_and_current(cluster: M5Cluster) -> None:
    assert cluster.assembler is not None
    original_budget = cluster.assembler.budget_tokens
    cluster.assembler.budget_tokens = 1200
    recent = [
        {"sender": "qq:111", "plain_text": f"OLDEST-{index}-" + "x" * 80}
        for index in range(200)
    ]
    try:
        messages, _, _ = await cluster.assembler.build_prompt_messages(
            PERSONA,
            "qq:111",
            "qq:private:111",
            "private",
            _msg_payload(text="当前消息不可截断"),
            message_text="当前消息不可截断",
            message_id="truncate-1",
            recent=recent,
        )
    finally:
        cluster.assembler.budget_tokens = original_budget
    assert "大肥鱼" in messages[0]["content"]
    assert "当前消息不可截断" in messages[2]["content"]
    assert "OLDEST-0-" not in messages[2]["content"]
    assert "[上下文长度提示]" in messages[2]["content"]


# ---------------------------------------------------------------------------
# TC-M5-01 ~ TC-M5-04：LLM 接入层、Schema 完整性、发送收尾与防重复
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_client_openai_compat_name_mapping_and_billing(tmp_path: Path) -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(
            200,
            json={
                "model": "main-model",
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "qq_sdk__say", "arguments": json.dumps({"text": "hi"})},
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    costs = CostTracker(
        tmp_path / "costs.db",
        {"main-model": {"input": 1.0, "output": 1.0}, "light-model": {"input": 1.0, "output": 1.0}},
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        "http://mock/v1",
        main_model="main-model",
        light_model="light-model",
        budget_tracker=costs,
        http_client=http_client,
    )
    try:
        result = await llm.chat(
            [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "old",
                            "type": "function",
                            "function": {"name": "memory.query", "arguments": "{}"},
                        }
                    ],
                },
            ],
            tools=[
                {"type": "function", "function": {"name": "memory.query", "description": "记忆查询", "parameters": {"type": "object", "properties": {}}}},
                {"type": "function", "function": {"name": "qq_sdk.say", "description": "QQ 发送", "parameters": {"type": "object", "properties": {}}}},
            ],
            scene="external_message",
        )
        assert requests[0]["tools"][0]["function"]["name"] == "memory__query"
        assert requests[0]["tools"][1]["function"]["name"] == "qq_sdk__say"
        assert all("." not in item["function"]["name"] for item in requests[0]["tools"])
        assert requests[0]["messages"][1]["content"] == ""
        assert result.content == ""
        assert result.tool_calls[0]["name"] == "qq_sdk.say"
        assert result.tool_calls[0]["arguments"] == {"text": "hi"}
        assert costs.query(scene="external_message")["summary"]["count"] == 1

        await llm.chat([{"role": "user", "content": "light"}], scene="memory_extract")
        assert requests[1]["model"] == "light-model"
        await http_client.aclose()
    finally:
        if not http_client.is_closed:
            await http_client.aclose()


@pytest.mark.asyncio
async def test_all_tools_have_non_empty_name_and_description(cluster: M5Cluster) -> None:
    assert cluster.assembler is not None
    specs, modules = await cluster.assembler._build_tools(PERSONA, "qq:111")
    schema = cluster.assembler.tool_schema(specs)
    for module in ("qq_sdk", "desktop_pet", "data", "file"):
        contracts = await cluster.qq.call_action(module, "list_actions", {}, timeout=10.0)
        external = [
            ToolSpec(
                item["action_name"],
                str(item.get("description", "")),
                dict(item.get("params") or {}),
                item.get("returns"),
                str(item.get("permission", "user")),
                module,
            )
            for item in contracts.get("actions", [])
        ]
        schema.extend(cluster.assembler.tool_schema(external))
    bad = ToolSpec(
        "bad_tool",
        "",
        {"type": "object", "properties": {"x": {"type": "string"}}},
        None,
        "user",
        "internal",
    )
    schema.extend(cluster.assembler.tool_schema([bad]))
    for tool in schema:
        function = tool["function"]
        assert tool["type"] == "function"
        assert function["name"]
        assert len(function["description"]) >= 6
        for name, parameter in function["parameters"]["properties"].items():
            assert name
            assert parameter.get("type")
            assert len(str(parameter.get("description", ""))) >= 2


@pytest.mark.asyncio
async def test_say_outbound_receipt_returns_to_react_loop(cluster: M5Cluster) -> None:
    assert cluster.assembler is not None
    cluster.llm._responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "c0",
                    "type": "function",
                    "function": {"name": "list_actions", "arguments": json.dumps({"module": "qq_sdk"})},
                }
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "say",
                        "arguments": json.dumps({"channel_ref": "1001", "self_id": "2001", "text": "你好呀"}),
                    },
                }
            ],
        },
        {"content": "已发送", "tool_calls": []},
    ]
    packet = await cluster.qq.send_message("bot", _msg_payload(text="你好"))
    result = await cluster.assembler.handle_message(packet)
    assert result["llm_calls"] == 3
    assert result["tools"][-1] == "say"
    assert result["outbound_msg_ids"] == ["m1"]


@pytest.mark.asyncio
async def test_react_duplicate_tool_call_dedup_guard(cluster: M5Cluster) -> None:
    assert cluster.assembler is not None
    say_call = {
        "id": "c1",
        "type": "function",
        "function": {
            "name": "say",
            "arguments": json.dumps({"channel_ref": "1001", "self_id": "2001", "text": "稍等"}),
        },
    }
    memory_call = {
        "id": "c2",
        "type": "function",
        "function": {"name": "memory.query", "arguments": json.dumps({"context": "稍等", "limit": 3})},
    }
    cluster.llm._responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "c0",
                    "type": "function",
                    "function": {"name": "list_actions", "arguments": json.dumps({"module": "qq_sdk"})},
                }
            ],
        },
        {"content": "", "tool_calls": [say_call, memory_call]},
        {"content": "", "tool_calls": [dict(say_call, id="c3"), dict(memory_call, id="c4")]},
    ]
    packet = await cluster.qq.send_message("bot", _msg_payload(text="请稍等"))
    result = await cluster.assembler.handle_message(packet)
    assert result["llm_calls"] == 3
    second_messages = cluster.llm.calls[2]
    assert any("请勿重复发送" in json.dumps(item, ensure_ascii=False) for item in second_messages), json.dumps(second_messages, ensure_ascii=False)
    assert len(result["tools"]) == 5
