"""M3 验收测试：日志、文件、数据存储、表情包四个外部基础服务模块。

覆盖实现方案 8.3 的 M3 必过断言：
- 同一人 link/unlink 后 ``data.query_user`` 的 group_key 与 linked_accounts 正确变化；
- ``data.define_dataset`` + ``data.store`` + ``data.query(type="dataset")`` 完整闭环（含向量检索）；
- 未注册 tag 的 ``log.write`` 被拒，注册后可 write/add_tag/query 多 tag 交集；
- ``emoji.add`` 自动去重、识图打标、向量入库，``emoji.list`` 分页与 ``emoji.search`` 语义检索正确。

表情包/语义检索依赖真实的本地小模型服务（services.local_models），本文件会以子进程拉起它，
不做任何模型级 mock；前置条件是 Ollama 已加载 qwen2.5vl:7b。
"""

from __future__ import annotations

import asyncio
import base64
import io
import time
from typing import Any, Callable

import httpx
import pytest
import pytest_asyncio

from common.embedding_client import EmbeddingClient
from common.hub_client import HubClient
from hub.server import HubServer
from modules.data_store.handlers import register_actions as register_data_actions
from modules.data_store.repository import DataStoreRepository
from modules.emoji_store.handlers import LocalModelGateway
from modules.emoji_store.handlers import register_actions as register_emoji_actions
from modules.emoji_store.storage import EmojiStore
from modules.file_store.handlers import register_actions as register_file_actions
from modules.file_store.storage import FileStore
from modules.log_store.handlers import register_actions as register_log_actions
from modules.log_store.writer import LogStore

MODEL_PORT = 18795
HOST = "127.0.0.1"


# ---------------------------------------------------------------------------
# 真实本地小模型服务（子进程，模块级复用）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def model_service() -> str:
    import subprocess
    import sys

    base_url = f"http://{HOST}:{MODEL_PORT}"
    probe = httpx.Client(timeout=2.0)
    try:
        try:
            response = probe.get(f"{base_url}/health")
        except httpx.HTTPError:
            response = None
        if response is not None and response.status_code == 200 and response.json().get("status") == "ok":
            yield base_url
            return
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "services.local_models.main",
                "--port",
                str(MODEL_PORT),
                "--log-level",
                "WARNING",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 240
            last_error = "未就绪"
            while time.time() < deadline:
                try:
                    response = probe.get(f"{base_url}/health", timeout=5.0)
                    if response.status_code == 200 and response.json().get("status") == "ok":
                        break
                    last_error = response.text[:200]
                except httpx.HTTPError as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(1.0)
            else:
                raise RuntimeError(f"本地小模型服务未在 240 秒内就绪: {last_error}")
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


# ---------------------------------------------------------------------------
# 四模块集群（进程内实例，各自独立 SQLite 与 HubClient）
# ---------------------------------------------------------------------------


class Cluster:
    def __init__(self, server: HubServer, base: str) -> None:
        self.server = server
        self.base_url = base
        self.clients: dict[str, HubClient] = {}
        self.stores: dict[str, Any] = {}
        self.repository: DataStoreRepository | None = None
        self.embedding: EmbeddingClient | None = None
        self.gateway: LocalModelGateway | None = None

    @property
    def url(self) -> str:
        return f"ws://{HOST}:{self.server.port}"

    def client(self, name: str, **kwargs: Any) -> HubClient:
        return HubClient(
            name,
            f"{name} 测试模块",
            self.url,
            heartbeat_interval_sec=0.2,
            reconnect_backoff_sec=(0.1, 0.2),
            request_timeout_sec=60.0,
            **kwargs,
        )

    async def stop(self) -> None:
        for name in reversed(list(self.clients)):
            await self.clients[name].stop()
        if self.gateway is not None:
            await self.gateway.aclose()
        if self.embedding is not None:
            await self.embedding.aclose()


@pytest_asyncio.fixture
async def cluster(tmp_path, model_service: str):
    server = HubServer(
        host=HOST,
        port=0,
        heartbeat_interval_sec=0.2,
        heartbeat_timeout_sec=2.0,
        sweep_interval_sec=0.05,
    )
    await server.start()
    instance = Cluster(server, model_service)

    # 数据存储模块（trace_subscriber）
    embedding = EmbeddingClient(model_service, timeout=30.0)
    repository = DataStoreRepository(tmp_path / "data_store" / "data.db", embedding)
    data_client = instance.client("data", trace_subscriber=True)
    register_data_actions(data_client, repository)
    data_client.on_trace(repository.ingest_trace)
    await data_client.start()
    instance.clients["data"] = data_client
    instance.repository = repository
    instance.embedding = embedding

    # 文件模块
    file_client = instance.client("file")
    register_file_actions(file_client, FileStore(tmp_path / "file_store"))
    await file_client.start()
    instance.clients["file"] = file_client

    # 日志模块
    log_client = instance.client("log")
    register_log_actions(log_client, LogStore(tmp_path / "log_store" / "logs.db", tmp_path / "log_store" / "files"))
    await log_client.start()
    instance.clients["log"] = log_client

    # 表情包库模块
    gateway = LocalModelGateway(model_service)
    emoji_client = instance.client("emoji")
    register_emoji_actions(emoji_client, EmojiStore(tmp_path / "emoji_store" / "emoji.db"), gateway)
    await emoji_client.start()
    instance.clients["emoji"] = emoji_client
    instance.gateway = gateway

    # 消息源与接收方
    instance.clients["qq_sdk"] = instance.client("qq_sdk")
    await instance.clients["qq_sdk"].start()
    instance.clients["bot"] = instance.client("bot")
    await instance.clients["bot"].start()

    try:
        yield instance
    finally:
        await instance.stop()
        await server.stop()


def _message_payload(text: str, *, sender: str = "111", session: str = "900001") -> dict[str, Any]:
    return {
        "platform": "qq",
        "scene": "group",
        "session_id": session,
        "message_id": f"m-{time.time_ns()}",
        "sender": {"platform": "qq", "ref": sender, "name": "群友", "kind": "user"},
        "receiver": {"platform": "qq", "ref": "persona_alpha", "name": "人格", "kind": "persona"},
        "segments": [{"type": "text", "content": text}],
        "raw": {"post_type": "message"},
    }


async def wait_until(check: Callable[[], Any], *, timeout: float = 20.0, interval: float = 0.1) -> Any:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            result = check()
            if asyncio.iscoroutine(result):
                result = await result
            if result:
                return result
        except Exception as exc:  # noqa: BLE001 - 轮询期间的业务异常继续等待
            last_error = exc
        await asyncio.sleep(interval)
    raise AssertionError(f"等待条件超时: {last_error}")


# ---------------------------------------------------------------------------
# 8.3 必过断言 2：同一人 BFS + 动态数据集
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_data_same_person_bfs_and_dynamic_dataset(cluster: Cluster) -> None:
    data = cluster.clients["data"]
    qq = cluster.clients["qq_sdk"]

    await qq.send_message("bot", _message_payload("今天在写 Python 代码"))

    async def _message_ready() -> Any:
        response = await data.call_action("data", "data.query", {"type": "message", "platform": "qq"}, timeout=10.0)
        items = (response or {}).get("items") or []
        return items if any(item["plain_text"] == "今天在写 Python 代码" for item in items) else None

    items = await wait_until(_message_ready)
    assert items[0]["sender"]["ref"] == "111"
    assert items[0]["session"] == "900001"

    # 语义消息检索（验证 vec_messages 已异步写入）
    semantic = await wait_until(
        lambda: data.call_action(
            "data", "data.query", {"type": "message", "semantic_query": "编程写代码", "limit": 5}, timeout=30.0
        )
    )
    assert any("代码" in item["plain_text"] for item in semantic["items"]), semantic

    # 同一人 BFS：link 后同组，unlink 后恢复独立
    linked = await data.call_action(
        "data", "data.link_identity", {"account_a": "qq:111", "account_b": "desktop:master", "reason": "测试"}
    )
    assert linked["ok"] is True
    group_a = await data.call_action("data", "data.query_user", {"platform": "qq", "ref": "111"})
    group_b = await data.call_action("data", "data.query_user", {"platform": "desktop", "ref": "master"})
    assert group_a["group_key"] == group_b["group_key"]
    assert {item["account"] for item in group_a["linked_accounts"]} == {"qq:111", "desktop:master"}

    unlinked = await data.call_action(
        "data", "data.unlink_identity", {"account_a": "qq:111", "account_b": "desktop:master", "reason": "撤销"}
    )
    assert unlinked["ok"] is True
    after = await data.call_action("data", "data.query_user", {"platform": "qq", "ref": "111"})
    assert [item["account"] for item in after["linked_accounts"]] == ["qq:111"]
    assert after["group_key"] == "qq:111"

    # 动态数据集：建表 + 写入 + 精确过滤 + 语义检索
    definition = await data.call_action(
        "data",
        "data.define_dataset",
        {
            "dataset": "observation_events",
            "fields": [
                {"name": "kind", "type": "TEXT"},
                {"name": "sensitivity", "type": "TEXT"},
                {"name": "description", "type": "TEXT"},
                {"name": "content", "type": "JSON"},
            ],
            "indexes": [["kind", "ts"], ["sensitivity"]],
            "vector_field": "description",
        },
    )
    assert definition["ok"] is True and definition["has_vector"] is True

    first = await data.call_action(
        "data",
        "data.store",
        {
            "dataset": "observation_events",
            "data": {
                "kind": "gaze",
                "sensitivity": "public",
                "description": "我正在盯着代码编辑器写 Python 代码",
                "content": {"looking": True},
            },
        },
    )
    second = await data.call_action(
        "data",
        "data.store",
        {
            "dataset": "observation_events",
            "data": {
                "kind": "idle",
                "sensitivity": "public",
                "description": "我在看一个搞笑视频",
                "content": {"idle_seconds": 300},
            },
        },
    )
    assert first["ok"] and second["ok"]

    filtered = await data.call_action(
        "data",
        "data.query",
        {"type": "dataset", "dataset": "observation_events", "filters": {"kind": "gaze"}},
    )
    assert len(filtered["items"]) == 1
    assert filtered["items"][0]["content"] == {"looking": True}

    semantic_dataset = await data.call_action(
        "data",
        "data.query",
        {"type": "dataset", "dataset": "observation_events", "semantic_query": "写代码", "limit": 2},
    )
    assert semantic_dataset["items"][0]["kind"] == "gaze", semantic_dataset


# ---------------------------------------------------------------------------
# 8.3 必过断言 3（上半）：日志 tag 注册制
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_tag_registration_and_query(cluster: Cluster) -> None:
    log = cluster.clients["log"]

    rejected = await log.call_action("log", "log.write", {"level": "info", "tags": {"module": "x"}, "message": "nope"})
    assert rejected is not None and rejected["ok"] is False
    assert rejected["error_kind"] == "bad_payload"

    await log.call_action("log", "log.register_tag", {"tag_key": "module"})
    await log.call_action("log", "log.register_tag", {"tag_key": "event", "allowed_values": ["start", "end"]})

    first = await log.call_action(
        "log", "log.write", {"level": "info", "tags": {"module": "memory", "event": "start"}, "message": "开始召回"}
    )
    assert first["ok"] is True and first["log_id"]
    second = await log.call_action(
        "log", "log.write", {"level": "warn", "tags": {"module": "memory", "event": "end"}, "message": "召回结束"}
    )
    assert second["ok"] is True

    bad_value = await log.call_action(
        "log", "log.write", {"level": "info", "tags": {"event": "middle"}, "message": "非法枚举"}
    )
    assert bad_value["ok"] is False

    await log.call_action("log", "log.add_tag", {"log_id": first["log_id"], "tags": {"module": "memory"}})

    intersection = await log.call_action(
        "log", "log.query", {"tags": {"module": "memory", "event": "start"}}
    )
    assert [item["log_id"] for item in intersection["items"]] == [first["log_id"]]

    by_level = await log.call_action("log", "log.query", {"level": "warn"})
    assert [item["log_id"] for item in by_level["items"]] == [second["log_id"]]

    tags = await log.call_action("log", "log.list_tags", {})
    assert {"module", "event"} <= {item["tag_key"] for item in tags["items"]}


# ---------------------------------------------------------------------------
# 8.3 必过断言 3（下半）：表情包收录 / 分页 / 语义检索
# ---------------------------------------------------------------------------


def _make_png(text: str, background: tuple[int, int, int], mood: str) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (320, 300), background)
    draw = ImageDraw.Draw(image)
    draw.ellipse((90, 20, 230, 160), fill=(255, 230, 120))
    if mood == "sad":
        draw.arc((115, 55, 150, 85), 30, 150, fill=(0, 0, 0), width=5)
        draw.arc((170, 55, 205, 85), 30, 150, fill=(0, 0, 0), width=5)
        draw.arc((115, 125, 205, 175), 200, 340, fill=(0, 0, 0), width=5)
    else:
        draw.arc((115, 55, 150, 85), 200, 340, fill=(0, 0, 0), width=5)
        draw.arc((170, 55, 205, 85), 200, 340, fill=(0, 0, 0), width=5)
        draw.arc((115, 95, 205, 155), 20, 160, fill=(0, 0, 0), width=5)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 64)
    except OSError:
        try:
            font = ImageFont.load_default(size=72)
        except TypeError:  # 老版本 Pillow 不支持 size 参数
            font = ImageFont.load_default()
    draw.text((70, 200), text, fill=(0, 0, 0), font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_emoji_add_pagination_and_semantic_search(cluster: Cluster) -> None:
    file_client = cluster.clients["file"]
    emoji = cluster.clients["emoji"]

    handles: list[str] = []
    for text, color, mood in (("无语", (200, 200, 220), "sad"), ("开心", (220, 240, 200), "happy")):
        stored = await file_client.call_action(
            "file",
            "file.store",
            {
                "content": base64.b64encode(_make_png(text, color, mood)).decode("ascii"),
                "type": "image",
                "name": f"{text}.png",
            },
        )
        assert stored["ok"] is True
        handles.append(stored["handle"])

    first = await emoji.call_action(
        "emoji",
        "emoji.add",
        {"persona_id": "persona_alpha", "handle": handles[0], "tags": ["吐槽"]},
        timeout=300.0,
    )
    assert first["ok"] is True and first["description"].strip()
    second = await emoji.call_action(
        "emoji",
        "emoji.add",
        {"persona_id": "persona_alpha", "handle": handles[1], "tags": ["开心"]},
        timeout=300.0,
    )
    assert second["ok"] is True and second["emoji_id"] != first["emoji_id"]

    duplicate = await emoji.call_action(
        "emoji", "emoji.add", {"persona_id": "persona_alpha", "handle": handles[0]}
    )
    assert duplicate["emoji_id"] == first["emoji_id"]
    assert duplicate["created"] is False

    page1 = await emoji.call_action(
        "emoji", "emoji.list", {"persona_id": "persona_alpha", "page": 1, "page_size": 1}
    )
    assert page1["total"] == 2 and page1["has_more"] is True and len(page1["items"]) == 1
    page2 = await emoji.call_action(
        "emoji", "emoji.list", {"persona_id": "persona_alpha", "page": 2, "page_size": 1}
    )
    assert page2["has_more"] is False and len(page2["items"]) == 1

    filtered = await emoji.call_action(
        "emoji", "emoji.list", {"persona_id": "persona_alpha", "tag": "吐槽"}
    )
    assert filtered["total"] == 1 and filtered["items"][0]["emoji_id"] == first["emoji_id"]

    searched = await emoji.call_action(
        "emoji", "emoji.search", {"persona_id": "persona_alpha", "query": "无语吐槽的表情包", "limit": 5}
    )
    assert searched["items"], searched
    distances = [item["distance"] for item in searched["items"]]
    assert distances == sorted(distances)
    assert searched["items"][0]["tags"] == ["吐槽"], searched["items"]
    assert any("无语" in item["description"] for item in searched["items"]), searched["items"]

    detail = await emoji.call_action(
        "emoji", "emoji.get", {"persona_id": "persona_alpha", "emoji_id": first["emoji_id"]}
    )
    assert detail["handle"] == handles[0]

    deleted = await emoji.call_action(
        "emoji", "emoji.delete", {"persona_id": "persona_alpha", "emoji_id": first["emoji_id"]}
    )
    assert deleted["ok"] is True

    remaining = await emoji.call_action(
        "emoji", "emoji.list", {"persona_id": "persona_alpha", "page": 1, "page_size": 10}
    )
    assert remaining["total"] == 1 and remaining["items"][0]["emoji_id"] == second["emoji_id"]
