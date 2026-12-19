"""记忆组件服务：写入、四路召回、关系/态度展开、画像读写与归并拆分。

所有记忆数据落在机器人私有目录 ``runtime_data/bot_core/personas/{persona_id}/memory.db``，
严禁写入数据存储模块。本文件只在需要同一人组展开时通过 HubClient 调 ``data.query_user``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import struct
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

import jieba

from common.embedding_client import EmbeddingClient
from common.hub_client import HubClient

from . import ebbinghaus, recall, schema
from .profile_manager import ProfileError, ProfileIntegrationUnavailable, ProfileManager

LOGGER = logging.getLogger("bot_core.memory")

MASTER_KINDS = {"主人", "master", "owner"}
FACT_SOURCES = {"dialog", "diary", "seed", "self", "core"}
EMBEDDING_DIMENSION = 1024
EMBEDDING_VERSION = "bge-m3-v1"


class MemoryValidationError(ValueError):
    """记忆组件入参或状态错误。"""


class MemoryServiceError(RuntimeError):
    """记忆组件的依赖（数据模块/向量服务）不可用。"""


class DataGateway:
    """只通过数据流转中心访问数据存储模块的最小网关。"""

    def __init__(self, client: HubClient, *, timeout: float = 15.0) -> None:
        self._client = client
        self._timeout = timeout

    async def query_user(self, account: str) -> dict[str, Any]:
        platform, ref = _split_account(account)
        try:
            response = await self._client.call_action(
                "data",
                "data.query_user",
                {"platform": platform, "ref": ref},
                timeout=self._timeout,
            )
        except Exception as exc:  # noqa: BLE001 - 统一转换为记忆组件的依赖错误
            raise MemoryServiceError(f"查询同一人组失败: {type(exc).__name__}: {exc}") from exc
        if not isinstance(response, dict) or not response.get("ok", False):
            raise MemoryServiceError(f"数据模块拒绝查询同一人组: {response!r}")
        return response

    async def linked_accounts(self, account: str) -> list[str]:
        response = await self.query_user(account)
        accounts = [
            str(item["account"])
            for item in response.get("linked_accounts") or []
            if isinstance(item, dict) and item.get("account")
        ]
        if account not in accounts:
            accounts.append(account)
        return accounts

    async def group_key(self, account: str) -> str:
        response = await self.query_user(account)
        group_key = response.get("group_key")
        return str(group_key) if isinstance(group_key, str) and group_key else account


def _split_account(account: str) -> tuple[str, str]:
    if not isinstance(account, str) or ":" not in account:
        raise MemoryValidationError(f"账号必须形如 platform:ref: {account!r}")
    platform, ref = account.split(":", 1)
    if not platform or not ref:
        raise MemoryValidationError(f"账号必须形如 platform:ref: {account!r}")
    return platform, ref


def _normalize_subjects(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise MemoryValidationError(f"subject 必须是字符串或字符串数组: {value!r}")
    normalized: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise MemoryValidationError(f"subject 必须是字符串: {item!r}")
        _split_account(item)
        normalized.append(item)
    return normalized


def _is_master_text(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    return any(marker in normalized for marker in ("主人", "master", "owner"))


def _coerce_roles(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str):
        if raw.strip() == "":
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise MemoryValidationError("relation.roles_json 必须是合法 JSON") from exc
    else:
        raise MemoryValidationError("relation.roles 必须是对象")
    if not isinstance(data, dict):
        raise MemoryValidationError("relation.roles 必须是对象")
    return {
        str(key): str(value).strip()
        for key, value in data.items()
        if value is not None and str(value).strip()
    }


def _normalize_event_time(value: Any) -> Any:
    """写入 facts 的事件时间：缺省当前 ISO，兼容旧版数值时间戳与 ISO 字符串。"""

    if value is None:
        return datetime.now().astimezone().isoformat()
    if isinstance(value, bool):
        raise MemoryValidationError("facts.event_time 必须是 ISO 时间字符串或数值时间戳")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise MemoryValidationError("facts.event_time 不能为空字符串")
        normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        try:
            datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise MemoryValidationError(
                f"facts.event_time 必须是 ISO 时间字符串或数值时间戳: {value!r}"
            ) from exc
        return text
    raise MemoryValidationError("facts.event_time 必须是 ISO 时间字符串或数值时间戳")


def _validate_relation(relation: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(relation, dict):
        raise MemoryValidationError("relation 必须是对象")
    kind = relation.get("kind") or relation.get("relation_type")
    if not isinstance(kind, str) or kind.strip() == "":
        raise MemoryValidationError("relation.kind 不能为空")
    source = relation.get("source", "self")
    if source not in ("seed", "self", "core"):
        raise MemoryValidationError(f"relation.source 非法: {source!r}")
    from_subject = relation.get("from_subject")
    to_subject = relation.get("to_subject")
    _split_account(from_subject)
    _split_account(to_subject)
    raw_roles_input = relation.get("roles")
    if raw_roles_input is None and relation.get("roles_json") is not None:
        raw_roles_input = relation.get("roles_json")
    roles = _coerce_roles(raw_roles_input)
    if any(key not in (from_subject, to_subject) for key in roles):
        raise MemoryValidationError("relation.roles 的键必须是关系双方账号")
    raw_from_role = relation.get("from_role")
    raw_to_role = relation.get("to_role")
    if raw_from_role is not None and not isinstance(raw_from_role, str):
        raise MemoryValidationError("relation.from_role 必须是字符串")
    if raw_to_role is not None and not isinstance(raw_to_role, str):
        raise MemoryValidationError("relation.to_role 必须是字符串")
    if source != "seed" and any(
        _is_master_text(item)
        for item in (kind, raw_from_role, raw_to_role, *roles.values())
    ):
        # 铁律：主人关系只能由种子录入，运行时写入一律硬拒绝。
        raise PermissionError("主人关系只能由种子配置写入，运行时禁止新增或篡改")
    from_role = (raw_from_role or "").strip() or roles.get(from_subject, "") or kind
    to_role = (raw_to_role or "").strip() or roles.get(to_subject, "") or kind
    weight = relation.get("weight", 1.0)
    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        raise MemoryValidationError("relation.weight 必须是数值")
    return {
        # 保留主客体原始方向，仅在读取归并时把 (A, B, kind) 与 (B, A, kind)
        # 视为同一对关系；不得按字典序交换双方导致双端角色错位。
        "from_subject": from_subject,
        "to_subject": to_subject,
        "kind": kind,
        "from_role": from_role,
        "to_role": to_role,
        "roles": roles,
        "weight": float(weight),
        "source": source,
        "event_time": relation.get("event_time"),
    }


class MemoryService:
    def __init__(
        self,
        root: Path,
        embedding: EmbeddingClient,
        gateway: DataGateway | None = None,
        *,
        params: recall.RecallParams = recall.DEFAULT_PARAMS,
        profile_manager: ProfileManager | None = None,
        embedding_version: str = EMBEDDING_VERSION,
    ) -> None:
        self.root = Path(root)
        self.embedding = embedding
        self.gateway = gateway
        self.params = params
        self.profile_manager = profile_manager or ProfileManager()
        self.embedding_version = embedding_version
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------

    def _db_path(self, persona_id: str) -> Path:
        schema.validate_persona_id(persona_id)
        return schema.memory_db_path(self.root, persona_id)

    def _connect(self, persona_id: str) -> sqlite3.Connection:
        path = self._db_path(persona_id)
        if not path.exists():
            schema.initialize(self.root, persona_id)
        return schema.open_database(path)

    async def linked_accounts(self, account: str) -> list[str]:
        if self.gateway is None:
            _split_account(account)
            return [account]
        return await self.gateway.linked_accounts(account)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    async def write(
        self,
        persona_id: str,
        facts: Sequence[dict[str, Any]],
        edges: Sequence[dict[str, Any]] | None = None,
        relations: Sequence[dict[str, Any]] | None = None,
        attitudes: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(facts, list) or not facts:
            raise MemoryValidationError("facts 必须是非空数组")
        now = time.time()
        prepared: list[dict[str, Any]] = []
        texts: list[str] = []
        for index, fact in enumerate(facts):
            if not isinstance(fact, dict):
                raise MemoryValidationError(f"facts[{index}] 必须是对象")
            content = fact.get("content")
            if not isinstance(content, str) or content.strip() == "":
                raise MemoryValidationError(f"facts[{index}].content 不能为空")
            source = fact.get("source", "dialog")
            if source not in FACT_SOURCES:
                raise MemoryValidationError(f"facts[{index}].source 非法: {source!r}")
            subjects = _normalize_subjects(fact.get("subject"))
            topic = fact.get("topic")
            if topic is not None and not isinstance(topic, str):
                raise MemoryValidationError(f"facts[{index}].topic 必须是字符串")
            if not subjects and not (isinstance(topic, str) and topic.strip()):
                raise MemoryValidationError(f"facts[{index}] 的 subject 与 topic 至少一个非空")
            event_time = _normalize_event_time(fact.get("event_time"))
            prepared.append(
                {
                    "fact_id": fact.get("fact_id") or uuid.uuid4().hex,
                    "persona_id": persona_id,
                    "subjects": subjects,
                    "topic": topic.strip() if isinstance(topic, str) else None,
                    "content": content.strip(),
                    "source": source,
                    "event_time": event_time,
                    "timestamp": now,
                }
            )
            if source != "core":
                texts.append(self._embedding_text(prepared[-1]))

        vectors: list[list[float]] = []
        if texts:
            try:
                vectors = await self.embedding.embed(texts)
            except Exception as exc:  # noqa: BLE001
                raise MemoryServiceError(f"记忆向量化失败: {type(exc).__name__}: {exc}") from exc

        normalized_edges = [self._normalize_edge(edge) for edge in (edges or [])]
        normalized_relations = [_validate_relation(relation) for relation in (relations or [])]
        normalized_attitudes = [self._normalize_attitude(attitude) for attitude in (attitudes or [])]
        fact_ids = await asyncio.to_thread(
            self._insert_all,
            persona_id,
            prepared,
            vectors,
            normalized_edges,
            normalized_relations,
            normalized_attitudes,
            now,
        )
        return {"fact_ids": fact_ids}

    @staticmethod
    def _embedding_text(fact: dict[str, Any]) -> str:
        parts = [fact["content"]]
        if fact["topic"]:
            parts.append(fact["topic"])
        return " ".join(parts)

    @staticmethod
    def _normalize_edge(edge: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(edge, dict):
            raise MemoryValidationError("edge 必须是对象")
        from_fact = edge.get("from_fact")
        to_fact = edge.get("to_fact")
        relation = edge.get("relation")
        if not isinstance(from_fact, str) or not isinstance(to_fact, str):
            raise MemoryValidationError("edge 必须包含 from_fact/to_fact")
        if relation not in ("causal", "temporal", "topical", "co_occurrence"):
            raise MemoryValidationError(f"edge.relation 非法: {relation!r}")
        weight = edge.get("weight", 1.0)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise MemoryValidationError("edge.weight 必须是数值")
        return {"from_fact": from_fact, "to_fact": to_fact, "relation": relation, "weight": float(weight)}

    @staticmethod
    def _normalize_attitude(attitude: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(attitude, dict):
            raise MemoryValidationError("attitude 必须是对象")
        subject = attitude.get("subject")
        _split_account(subject)
        kind = attitude.get("attitude")
        if not isinstance(kind, str) or kind.strip() == "":
            raise MemoryValidationError("attitude.attitude 不能为空")
        source = attitude.get("source", "self")
        if source not in ("seed", "self", "core"):
            raise MemoryValidationError(f"attitude.source 非法: {source!r}")
        weight = attitude.get("weight", 1.0)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise MemoryValidationError("attitude.weight 必须是数值")
        return {"subject": subject, "attitude": kind, "weight": float(weight), "source": source}

    def _insert_all(
        self,
        persona_id: str,
        facts: list[dict[str, Any]],
        vectors: list[list[float]],
        edges: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        attitudes: list[dict[str, Any]],
        now: float,
    ) -> list[str]:
        vector_map = {fact["fact_id"]: vector for fact, vector in zip([f for f in facts if f["source"] != "core"], vectors)}
        fact_ids: list[str] = []
        with self._lock, self._connect(persona_id) as connection:
            for fact in facts:
                fact_id = fact["fact_id"]
                fact_ids.append(fact_id)
                connection.execute(
                    "INSERT INTO facts(fact_id, persona_id, subject_json, topic, content, source, S, "
                    "last_reinforce, access_count, timestamp, event_time, emb_version) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        fact_id,
                        persona_id,
                        json.dumps(fact["subjects"], ensure_ascii=False),
                        fact["topic"],
                        fact["content"],
                        fact["source"],
                        ebbinghaus.INITIAL_STABILITY,
                        now,
                        0,
                        fact["timestamp"],
                        fact["event_time"],
                        self.embedding_version,
                    ),
                )
                if fact["source"] != "core":
                    vector = vector_map[fact_id]
                    connection.execute(
                        "INSERT INTO vec_facts(fact_id, embedding) VALUES (?,?)",
                        (fact_id, struct.pack(f"{EMBEDDING_DIMENSION}f", *vector)),
                    )
                    tokenized = " ".join(self._tokenize(self._embedding_text(fact)))
                    connection.execute(
                        "INSERT INTO fts_facts(fact_id, tokenized_text) VALUES (?,?)", (fact_id, tokenized)
                    )
            for edge in edges:
                for fact_key in ("from_fact", "to_fact"):
                    exists = connection.execute(
                        "SELECT 1 FROM facts WHERE fact_id = ?", (edge[fact_key],)
                    ).fetchone()
                    if exists is None:
                        raise MemoryValidationError(f"记忆边引用了不存在的 fact: {edge[fact_key]}")
                connection.execute(
                    "INSERT INTO fact_edges(persona_id, from_fact, to_fact, relation, weight, ts) VALUES (?,?,?,?,?,?)",
                    (persona_id, edge["from_fact"], edge["to_fact"], edge["relation"], edge["weight"], now),
                )
            for relation in relations:
                connection.execute(
                    "INSERT INTO relations(persona_id, from_subject, to_subject, kind, from_role, "
                    "to_role, roles_json, event_time, weight, source, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        persona_id,
                        relation["from_subject"],
                        relation["to_subject"],
                        relation["kind"],
                        relation["from_role"],
                        relation["to_role"],
                        json.dumps(relation["roles"], ensure_ascii=False),
                        relation.get("event_time"),
                        relation["weight"],
                        relation["source"],
                        now,
                    ),
                )
            for attitude in attitudes:
                connection.execute(
                    "INSERT INTO attitudes(persona_id, subject, attitude, weight, source, ts) VALUES (?,?,?,?,?,?)",
                    (
                        persona_id,
                        attitude["subject"],
                        attitude["attitude"],
                        attitude["weight"],
                        attitude["source"],
                        now,
                    ),
                )
            connection.commit()
        return fact_ids

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        tokens = [token.strip().lower() for token in jieba.cut_for_search(text) if token.strip()]
        return tokens

    def core_facts(self, persona_id: str) -> list[dict[str, Any]]:
        """常驻系统提示的核心记忆（source='core'），不参与召回。"""

        with self._lock, self._connect(persona_id) as connection:
            rows = connection.execute(
                "SELECT * FROM facts WHERE persona_id = ? AND source = 'core' ORDER BY timestamp ASC",
                (persona_id,),
            ).fetchall()
        return [recall.fact_to_dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 关系写入（含主人硬拦截）
    # ------------------------------------------------------------------

    def update_relation(self, persona_id: str, relation: dict[str, Any]) -> dict[str, Any]:
        normalized = _validate_relation(relation)
        now = time.time()
        with self._lock, self._connect(persona_id) as connection:
            connection.execute(
                "INSERT INTO relations(persona_id, from_subject, to_subject, kind, from_role, "
                "to_role, roles_json, event_time, weight, source, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    persona_id,
                    normalized["from_subject"],
                    normalized["to_subject"],
                    normalized["kind"],
                    normalized["from_role"],
                    normalized["to_role"],
                    json.dumps(normalized["roles"], ensure_ascii=False),
                    normalized.get("event_time"),
                    normalized["weight"],
                    normalized["source"],
                    now,
                ),
            )
            connection.commit()
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # 召回
    # ------------------------------------------------------------------

    async def query(
        self,
        persona_id: str,
        *,
        context: str | None = None,
        subject: str | None = None,
        time_value: float | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if context is None and subject is None:
            raise MemoryValidationError("memory.query 的 context 与 subject 至少提供一个")
        if context is not None and (not isinstance(context, str) or context.strip() == ""):
            raise MemoryValidationError("context 必须是非空字符串")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
            raise MemoryValidationError("limit 必须是正整数")
        now = float(time_value) if time_value is not None else time.time()
        accounts = await self.linked_accounts(subject) if subject is not None else None
        effective_limit = limit or self.params.final_top_n

        query_vector: list[float] | None = None
        tokens: list[str] = []
        if context is not None:
            try:
                query_vector = await self.embedding.embed_one(context)
            except Exception as exc:  # noqa: BLE001
                raise MemoryServiceError(f"查询向量化失败: {type(exc).__name__}: {exc}") from exc
            tokens = self._tokenize(context)

        def _run() -> list[dict[str, Any]]:
            with self._lock, self._connect(persona_id) as connection:
                if query_vector is not None:
                    params = recall.RecallParams(
                        semantic_top_k=self.params.semantic_top_k,
                        bm25_top_k=self.params.bm25_top_k,
                        recent_count=self.params.recent_count,
                        edge_per_node=self.params.edge_per_node,
                        final_top_n=effective_limit,
                        per_subject_cap=self.params.per_subject_cap,
                        mmr_lambda=self.params.mmr_lambda,
                    )
                    return recall.recall(
                        connection,
                        query_vector=query_vector,
                        tokens=tokens,
                        params=params,
                        now=now,
                        persona_id=persona_id,
                        subject_accounts=set(accounts) if accounts is not None else None,
                    )
                assert accounts is not None
                return recall.query_by_subject(
                    connection,
                    persona_id=persona_id,
                    subject_accounts=set(accounts),
                    now=now,
                    limit=effective_limit,
                )

        facts = await asyncio.to_thread(_run)
        return {"facts": facts}

    # ------------------------------------------------------------------
    # 关系与态度展开
    # ------------------------------------------------------------------

    async def context(
        self,
        persona_id: str,
        subjects: str | Sequence[str] | None = None,
        *,
        subject: str | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """全量展开涉事主体各自同一人组的社会关系与态度。

        兼容 ``context(persona_id, "qq:1")``、``context(persona_id, subjects=[...])``
        与 ``context(persona_id, subject="qq:1")``；每个主体分别调用 data.query_user
        独立展开同一人组，不把不同主体混进同一组，也不按关系 kind 字面过滤。
        """

        raw_items: list[Any] = []
        if subjects is not None:
            if isinstance(subjects, str):
                raw_items.append(subjects)
            else:
                raw_items.extend(_normalize_subjects(subjects))
        if subject is not None:
            if isinstance(subject, str):
                raw_items.append(subject)
            else:
                raw_items.extend(_normalize_subjects(subject))
        normalized = list(dict.fromkeys(_normalize_subjects(raw_items)))
        if not normalized:
            return {"relations": [], "attitudes": []}

        account_set: set[str] = set()
        for item in normalized:
            # 每个涉事主体独立展开自己的同一人组后再取并集。
            account_set.update(await self.linked_accounts(item))
        if not account_set:
            return {"relations": [], "attitudes": []}
        account_list = sorted(account_set)
        placeholders = ",".join("?" for _ in account_list)
        relation_params = [persona_id, *account_list, *account_list]
        attitude_params = [persona_id, *account_list]

        def _run() -> dict[str, Any]:
            with self._lock, self._connect(persona_id) as connection:
                relation_rows = connection.execute(
                    "SELECT from_subject, to_subject, kind, from_role, to_role, roles_json, "
                    "weight, source, ts FROM relations "
                    f"WHERE persona_id = ? AND (from_subject IN ({placeholders}) "
                    f"OR to_subject IN ({placeholders})) "
                    "ORDER BY ts DESC, relation_id DESC",
                    relation_params,
                ).fetchall()
                latest_relations: dict[tuple[str, str, str], dict[str, Any]] = {}
                for row in relation_rows:
                    from_subject = str(row["from_subject"])
                    to_subject = str(row["to_subject"])
                    kind = str(row["kind"])
                    # 唯一性判重时把 (A, B, kind) 与 (B, A, kind) 视为同一对关系，
                    # 保留最新一条记录的原始主客体方向与双端角色。
                    key = (min(from_subject, to_subject), max(from_subject, to_subject), kind)
                    if key in latest_relations:
                        continue
                    try:
                        roles = _coerce_roles(row["roles_json"])
                    except MemoryValidationError:
                        roles = {}
                    latest_relations[key] = {
                        "from_subject": from_subject,
                        "to_subject": to_subject,
                        "kind": kind,
                        "from_role": str(row["from_role"] or "").strip()
                        or roles.get(from_subject, "")
                        or kind,
                        "to_role": str(row["to_role"] or "").strip()
                        or roles.get(to_subject, "")
                        or kind,
                        "roles": roles,
                        "weight": row["weight"],
                        "source": row["source"],
                        "ts": row["ts"],
                    }
                attitude_rows = connection.execute(
                    "SELECT subject, attitude, weight, source, ts FROM attitudes "
                    f"WHERE persona_id = ? AND subject IN ({placeholders}) "
                    "ORDER BY ts DESC, attitude_id DESC",
                    attitude_params,
                ).fetchall()
                latest_attitudes: dict[tuple[str, str], dict[str, Any]] = {}
                for row in attitude_rows:
                    key = (str(row["subject"]), str(row["attitude"]))
                    if key not in latest_attitudes:
                        latest_attitudes[key] = dict(row)
                return {
                    "relations": list(latest_relations.values()),
                    "attitudes": list(latest_attitudes.values()),
                }

        return await asyncio.to_thread(_run)

    # ------------------------------------------------------------------
    # 画像
    # ------------------------------------------------------------------

    async def _group_key(self, account: str) -> str:
        if self.gateway is None:
            _split_account(account)
            return account
        return await self.gateway.group_key(account)

    async def profile_query(self, persona_id: str, subject: str) -> dict[str, Any]:
        group_key = await self._group_key(subject)
        content = await asyncio.to_thread(self._read_profile, persona_id, group_key)
        return {"content": content, "group_key": group_key}

    def _read_profile(self, persona_id: str, group_key: str) -> str:
        with self._lock, self._connect(persona_id) as connection:
            return self.profile_manager.get(connection, persona_id, group_key) or ""

    async def profile_update(self, persona_id: str, subject: str, content: str) -> dict[str, Any]:
        prepared = await self.profile_manager.prepare_content(content)
        group_key = await self._group_key(subject)

        def _write() -> None:
            with self._lock, self._connect(persona_id) as connection:
                self.profile_manager.upsert(connection, persona_id, group_key, prepared)
                connection.commit()

        await asyncio.to_thread(_write)
        return {"status": "ok", "group_key": group_key}

    async def merge_profile(
        self,
        persona_id: str,
        account_a: str,
        account_b: str,
        previous_group_keys: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        group_key = await self._group_key(account_a)
        legacy = list(previous_group_keys or [])
        keys = list(dict.fromkeys([account_a, account_b, group_key, await self._group_key(account_b), *legacy]))
        existing = await asyncio.to_thread(self._fetch_profiles, persona_id, keys)
        if not existing:
            raise MemoryValidationError("两个账号都没有画像，无法归并")
        contents = [existing[key] for key in keys if key in existing]
        merged = contents[0] if len(contents) == 1 else await self.profile_manager.merge_contents(contents)

        def _write() -> None:
            with self._lock, self._connect(persona_id) as connection:
                self.profile_manager.upsert(connection, persona_id, group_key, merged)
                self.profile_manager.delete_many(
                    connection, persona_id, [key for key in keys if key != group_key]
                )
                connection.commit()

        await asyncio.to_thread(_write)
        return {"status": "ok", "group_key": group_key}

    async def split_profile(
        self,
        persona_id: str,
        account_a: str,
        account_b: str,
        previous_group_keys: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        key_a = await self._group_key(account_a)
        key_b = await self._group_key(account_b)
        legacy = list(previous_group_keys or [])
        keys = list(dict.fromkeys([account_a, account_b, key_a, key_b, *legacy]))
        existing = await asyncio.to_thread(self._fetch_profiles, persona_id, keys)
        if not existing:
            raise MemoryValidationError("没有可拆分的合并画像")
        merged = next(iter(existing.values()))
        facts_a = await asyncio.to_thread(self._facts_for_account, persona_id, account_a)
        facts_b = await asyncio.to_thread(self._facts_for_account, persona_id, account_b)
        first, second = await self.profile_manager.split_content(merged, facts_a, facts_b)

        def _write() -> None:
            with self._lock, self._connect(persona_id) as connection:
                self.profile_manager.upsert(connection, persona_id, key_a, first)
                self.profile_manager.upsert(connection, persona_id, key_b, second)
                self.profile_manager.delete_many(
                    connection, persona_id, [key for key in keys if key not in (key_a, key_b)]
                )
                connection.commit()

        await asyncio.to_thread(_write)
        return {"status": "ok", "group_keys": [key_a, key_b]}

    def _fetch_profiles(self, persona_id: str, keys: Sequence[str]) -> dict[str, str]:
        with self._lock, self._connect(persona_id) as connection:
            return self.profile_manager.fetch_many(connection, persona_id, keys)

    def _facts_for_account(self, persona_id: str, account: str) -> list[str]:
        with self._lock, self._connect(persona_id) as connection:
            rows = connection.execute(
                "SELECT subject_json, content FROM facts WHERE persona_id = ? ORDER BY timestamp DESC LIMIT 500",
                (persona_id,),
            ).fetchall()
        results: list[str] = []
        for row in rows:
            try:
                subjects = json.loads(row["subject_json"])
            except (TypeError, ValueError):
                continue
            if account in subjects:
                results.append(row["content"])
            if len(results) >= 50:
                break
        return results


__all__ = [
    "DataGateway",
    "MemoryValidationError",
    "MemoryService",
    "MemoryServiceError",
    "ProfileError",
    "ProfileIntegrationUnavailable",
]
