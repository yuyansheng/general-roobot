"""M4 验收测试：记忆四路召回/MMR/主人拦截、长会话隐私与四态、白名单、画像归并拆分、费用。

覆盖实现方案 8.3 的 4、5 两条必过断言，并补充画像与白名单用例。
记忆向量化与同一人组展开使用真实本地小模型服务 + 真实数据存储模块，不做模型级 mock。
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import httpx
import pytest
import pytest_asyncio

from modules.bot_core.cost.tracker import CostTracker
from modules.bot_core.memory.profile_manager import ProfileManager
from modules.bot_core.memory.service import DataGateway, MemoryService
from modules.bot_core.session.manager import SessionError, SessionManager
from modules.bot_core.whitelist.manager import WhitelistManager
from common.embedding_client import EmbeddingClient
from common.hub_client import HubClient
from hub.server import HubServer
from modules.data_store.handlers import register_actions as register_data_actions
from modules.data_store.repository import DataStoreRepository

MODEL_PORT = 18795
HOST = "127.0.0.1"
PERSONA = "persona_alpha"


# ---------------------------------------------------------------------------
# 真实本地小模型服务（模块级）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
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
# Hub + 数据模块 + 记忆组件
# ---------------------------------------------------------------------------


class M4Cluster:
    def __init__(self, server: HubServer) -> None:
        self.server = server
        self.clients: list[HubClient] = []
        self.embedding: EmbeddingClient | None = None
        self.data: HubClient | None = None
        self.memory: MemoryService | None = None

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
    instance = M4Cluster(server)
    embedding = EmbeddingClient(model_service, timeout=30.0)
    repository = DataStoreRepository(tmp_path / "data" / "data.db", embedding)
    data = await instance.client("data")
    register_data_actions(data, repository)
    instance.embedding = embedding
    instance.data = data
    instance.memory = MemoryService(
        tmp_path / "bot_core",
        embedding,
        DataGateway(data),
        profile_manager=ProfileManager(
            max_chars=1500,
            compressor=_deterministic_compressor,
            merger=_deterministic_merger,
            splitter=_deterministic_splitter,
        ),
    )
    try:
        yield instance, tmp_path
    finally:
        await instance.stop()
        await server.stop()


async def _deterministic_compressor(content: str) -> str:
    """测试替身：真实实现由组装层在 M5 注入大模型压缩调用。"""

    return content[:1500]


async def _deterministic_merger(contents: list[str]) -> str:
    """测试替身：真实实现由组装层在 M5 注入大模型认知整合。"""

    return "；".join(part for part in contents if part)


async def _deterministic_splitter(content: str, facts_a: list[str], facts_b: list[str]) -> tuple[str, str]:
    """测试替身：按两份事实的规模拆回两份画像。"""

    return ("画像A：" + content.split("；")[0], "画像B：" + (content.split("；")[-1] if "；" in content else content))


# ---------------------------------------------------------------------------
# 8.3 必过断言 4：四路召回 + MMR + 主人硬拦截
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_memory_four_way_recall_mmr_and_master_guard(cluster, tmp_path) -> None:
    instance, _ = cluster
    memory = instance.memory
    assert memory is not None

    cat = await memory.write(
        PERSONA,
        [{"content": "猫喜欢在沙发上睡觉", "subject": "qq:111", "source": "dialog"}],
    )
    edge_fact = await memory.write(
        PERSONA,
        [{"content": "老王住在杭州西湖边", "subject": "qq:333", "source": "dialog"}],
    )
    await memory.write(
        PERSONA,
        [{"content": "项目代号 QuantumLeapX 的密钥已经更换", "subject": "qq:222", "source": "dialog"}],
    )
    await memory.write(
        PERSONA,
        [{"content": "阿伟今天在杭州开会", "subject": "qq:444", "source": "dialog"}],
        edges=[
            {
                "from_fact": cat["fact_ids"][0],
                "to_fact": edge_fact["fact_ids"][0],
                "relation": "topical",
                "weight": 0.9,
            }
        ],
    )
    # 足够多的后续记忆，把“最近记忆”路径挤到填充条目上，便于区分四路来源。
    fillers = [
        {"content": f"日常填充记录第{i}条：今天没有特别的事情", "subject": f"qq:30{i}", "source": "dialog"}
        for i in range(12)
    ]
    await memory.write(PERSONA, fillers)

    result = await memory.query(PERSONA, context="猫在沙发上睡觉 QuantumLeapX", limit=15)
    contents = [item["content"] for item in result["facts"]]
    assert any("猫喜欢" in content for content in contents), contents  # 语义路径
    assert any("QuantumLeapX" in content for content in contents), contents  # BM25 路径
    assert any("日常填充记录" in content for content in contents), contents  # 最近记忆路径
    assert any("老王住在杭州" in content for content in contents), contents  # 记忆边联想路径

    # MMR 同一认知对象硬上限：7 条关于同一个人，最终不超过 per_subject_cap=5
    same_subject = [
        {"content": f"小明相关记忆第{i}条：他最近在准备考试", "subject": "qq:777", "source": "dialog"}
        for i in range(7)
    ]
    await memory.write(PERSONA, same_subject)
    capped = await memory.query(PERSONA, context="小明准备考试", limit=15)
    xiaoming = [item for item in capped["facts"] if "小明相关记忆" in item["content"]]
    assert 0 < len(xiaoming) <= 5, len(xiaoming)

    # 命中强化：再次召回后 S 与 access_count 递增
    before = next(item for item in capped["facts"] if "小明相关记忆" in item["content"])
    again = await memory.query(PERSONA, context="小明准备考试", limit=15)
    after = next(item for item in again["facts"] if item["fact_id"] == before["fact_id"])
    assert after["access_count"] > before["access_count"]
    assert after["stability"] > before["stability"]
    assert after["last_accessed"] >= before["last_accessed"]

    # 主人关系硬拦截：memory.write 与 memory.update_relation 都必须拒绝且不落库
    master = {
        "from_subject": "qq:999",
        "to_subject": "bot:p1",
        "kind": "主人",
        "source": "self",
    }
    with pytest.raises(PermissionError):
        await memory.write(PERSONA, [{"content": "尝试认主", "topic": "关系", "source": "self"}], relations=[master])
    with pytest.raises(PermissionError):
        memory.update_relation(PERSONA, master)
    context = await memory.context(PERSONA, "qq:999")
    assert context["relations"] == []

    # 种子来源的主人关系允许写入
    seeded = memory.update_relation(PERSONA, {**master, "source": "seed"})
    assert seeded["status"] == "ok"
    seeded_context = await memory.context(PERSONA, "qq:999")
    assert any(item["kind"] == "主人" for item in seeded_context["relations"])


# ---------------------------------------------------------------------------
# 8.3 必过断言 5：长会话四态 + 私人/公开单向隐私
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_four_states_and_one_way_privacy(tmp_path) -> None:
    manager = SessionManager(tmp_path / "sessions.db", inactive_days=7, archive_days=90)
    private = (await manager.create(PERSONA, "qq:1", "long_task", "qq:private:1", "private", "私人任务"))["session_id"]
    public = (await manager.create(PERSONA, "qq:1", "open_collab", "qq:group:9", "public", "公开协作"))["session_id"]

    with pytest.raises(PermissionError):
        await manager.activate(private, "qq:1", "qq:group:9")
    activated = await manager.activate(private, "qq:1", "qq:group:9", force_cross_scene=True)
    assert activated["status"] == "activated"

    # 公开创建的可在私人场景激活，并让同一参与人的旧激活会话退回 active
    switched = await manager.activate(public, "qq:1", "qq:private:1")
    assert switched["status"] == "activated"
    assert private in switched["deactivated"]
    statuses = {item["session_id"]: item["status"] for item in (await manager.list(PERSONA, "qq:1"))["items"]}
    assert statuses[public] == "activated"
    assert statuses[private] == "active"

    await manager.update_context(public, {"summary": "已完成一半", "recent": [{"role": "user", "text": "继续"}]})
    await manager.append_message(public, "record-1")
    assert (await manager.get_messages(public))["record_ids"] == ["record-1"]
    exported = (await manager.export(public))["exported"]
    assert "已完成一半" in exported and "公开协作" in exported

    # 自动降级：活跃 → 不活跃 → 归档；归档不可激活
    now = time.time()
    with sqlite3.connect(manager.db_path) as connection:
        connection.execute("UPDATE sessions SET last_active = ? WHERE session_id = ?", (now - 8 * 86400, private))
        connection.commit()
    downgraded = await manager.downgrade_stale(now=now)
    assert downgraded["deactivated"] >= 1
    view = (await manager.view(private))["detail"]
    assert view["status"] == "inactive"

    await manager.deactivate(public)
    with sqlite3.connect(manager.db_path) as connection:
        connection.execute("UPDATE sessions SET last_active = ? WHERE session_id = ?", (now - 91 * 86400, public))
        connection.commit()
    archived = await manager.downgrade_stale(now=now)
    assert archived["archived"] >= 1
    with pytest.raises(SessionError):
        await manager.activate(public, "qq:1", "qq:private:1")


# ---------------------------------------------------------------------------
# 画像归并/拆分、白名单同一人组展开、费用记录
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_merge_split_whitelist_and_cost(cluster, tmp_path) -> None:
    instance, _ = cluster
    memory = instance.memory
    data = instance.data
    assert memory is not None and data is not None

    # 先各自建立独立画像，再建立同一人关联并归并
    await memory.profile_update(PERSONA, "qq:1", "A 喜欢猫，是程序员")
    await memory.profile_update(PERSONA, "desktop:2", "B 住在杭州，喜欢爬山")
    assert (await memory.profile_query(PERSONA, "qq:1"))["content"] == "A 喜欢猫，是程序员"

    await data.call_action(
        "data", "data.link_identity", {"account_a": "qq:1", "account_b": "desktop:2", "reason": "测试"}
    )
    merged = await memory.merge_profile(PERSONA, "qq:1", "desktop:2")
    merged_content = (await memory.profile_query(PERSONA, "qq:1"))["content"]
    assert "A 喜欢猫" in merged_content and "B 住在杭州" in merged_content
    assert (await memory.profile_query(PERSONA, "desktop:2"))["content"] == merged_content
    assert merged["group_key"] in ("qq:1", "desktop:2")

    # 撤销关联后拆分回两份
    await data.call_action(
        "data", "data.unlink_identity", {"account_a": "qq:1", "account_b": "desktop:2", "reason": "测试"}
    )
    await memory.split_profile(PERSONA, "qq:1", "desktop:2")
    first = (await memory.profile_query(PERSONA, "qq:1"))["content"]
    second = (await memory.profile_query(PERSONA, "desktop:2"))["content"]
    assert first != second
    assert first.startswith("画像A") and second.startswith("画像B")

    # 费用：按每千 token 单价计算并可按场景统计
    costs = CostTracker(
        tmp_path / "costs.db",
        {"model-x": {"input": 2.0, "output": 4.0}},
    )
    recorded = costs.record("model-x", 1000, 500, "external_message", ref="record-1")
    assert recorded["cost"] == 4.0
    summary = costs.query(scene="external_message")["summary"]
    assert summary == {"count": 1, "total_cost": 4.0, "input_tokens": 1000, "output_tokens": 500}
    with pytest.raises(ValueError):
        costs.record("unknown-model", 1, 1, "external_message")


@pytest.mark.asyncio
async def test_whitelist_default_open_when_unconfigured(tmp_path) -> None:
    whitelist = WhitelistManager(tmp_path / "whitelist.db")

    class Lookup:
        async def linked_accounts(self, account: str) -> list[str]:
            if account in ("qq:master", "desktop:master"):
                return ["qq:master", "desktop:master"]
            return [account]

    lookup = Lookup()
    assert await whitelist.is_allowed("p1", "recognize_image", "qq:guest", lookup) is True
    assert await whitelist.is_allowed("p1", "create_tool", "qq:guest", lookup) is True

    whitelist.set("p1", "exec_code", ["qq:master"], [])
    assert await whitelist.is_allowed("p1", "exec_code", "qq:master", lookup) is True
    assert await whitelist.is_allowed("p1", "exec_code", "desktop:master", lookup) is True
    assert await whitelist.is_allowed("p1", "exec_code", "qq:guest", lookup) is False

    whitelist.set("p1", "web_search", [], ["qq:bad_user"])
    assert await whitelist.is_allowed("p1", "web_search", "qq:bad_user", lookup) is False
    assert await whitelist.is_allowed("p1", "web_search", "qq:guest", lookup) is True

    whitelist.set("p1", "web_search", [], [])
    assert await whitelist.is_allowed("p1", "web_search", "qq:bad_user", lookup) is True
