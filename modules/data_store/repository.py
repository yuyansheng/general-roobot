"""数据存储模块仓储层：留痕/消息/动作拆表、用户实体、同一人图与动态协议数据集。"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import struct
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from common.embedding_client import EmbeddingClient, EmbeddingServiceError
from common.packet import (
    ACTION_KIND_REQUEST,
    PROTOCOL_ACTION,
    PROTOCOL_MESSAGE,
    ActionPayload,
    MessagePayload,
    Packet,
    strip_routing_metadata,
)

from .schema import init_schema, open_database

LOGGER = logging.getLogger("data_store.repository")

EMBEDDING_DIMENSION = 1024
DATASET_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
FIELD_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
FIELD_TYPES = {"TEXT", "INTEGER", "REAL", "JSON"}
SYSTEM_COLUMNS = {"_row_id", "record_id", "ts"}
MAX_LIMIT = 1000


class DataStoreError(ValueError):
    """数据存储入参或状态错误。"""


class DatasetError(DataStoreError):
    """动态协议数据集定义/写入错误。"""


def pack_vector(vector: Iterable[float]) -> bytes:
    values = [float(value) for value in vector]
    if len(values) != EMBEDDING_DIMENSION:
        raise DataStoreError(f"向量维度必须是 {EMBEDDING_DIMENSION}，实际 {len(values)}")
    if not all(math.isfinite(value) for value in values):
        raise DataStoreError("向量包含非有限数值")
    return struct.pack(f"{EMBEDDING_DIMENSION}f", *values)


def account_key(platform: str, ref: str) -> str:
    return f"{platform}:{ref}"


def parse_account(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or ":" not in value:
        raise DataStoreError(f"账号必须形如 platform:ref: {value!r}")
    platform, ref = value.split(":", 1)
    if not platform or not ref:
        raise DataStoreError(f"账号必须形如 platform:ref: {value!r}")
    return platform, ref


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


class DataStoreRepository:
    def __init__(self, db_path: Path, embedding: EmbeddingClient) -> None:
        self.db_path = Path(db_path)
        self.embedding = embedding
        self._lock = threading.RLock()
        with self._connect() as connection:
            init_schema(connection)

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    # ------------------------------------------------------------------
    # 留痕入库
    # ------------------------------------------------------------------

    async def ingest_trace(self, envelope: Packet) -> None:
        """消费中心推送的留痕副本，拆 records/messages/actions/users 并异步向量化。"""

        inner_raw = envelope.payload.get("packet")
        if not isinstance(inner_raw, dict):
            raise DataStoreError("留痕副本缺少 packet 字段")
        inner = Packet.from_dict(inner_raw)
        record_id = uuid.uuid4().hex
        text = await asyncio.to_thread(self._insert_record, record_id, inner)
        if text:
            await self._vectorize_message(record_id, text)

    def _insert_record(self, record_id: str, packet: Packet) -> str | None:
        if packet.type == PROTOCOL_MESSAGE:
            return self._insert_message(record_id, packet)
        if packet.type == PROTOCOL_ACTION:
            self._insert_action(record_id, packet)
            return None
        self._insert_plain_record(record_id, packet, packet.type)
        return None

    @staticmethod
    def _ptype(packet: Packet) -> str:
        if packet.type == PROTOCOL_MESSAGE:
            return "message"
        if packet.type == PROTOCOL_ACTION:
            kind = packet.payload.get("kind")
            return "action" if kind == ACTION_KIND_REQUEST else "action_response"
        return packet.type

    def _insert_plain_record(self, record_id: str, packet: Packet, ptype: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO records(record_id, timestamp, ptype, from_module, to_module, packet_json) "
                "VALUES (?,?,?,?,?,?)",
                (
                    record_id,
                    packet.timestamp,
                    ptype,
                    packet.from_module,
                    packet.to_module,
                    packet.model_dump_json(),
                ),
            )
            connection.commit()

    def _insert_message(self, record_id: str, packet: Packet) -> str:
        payload = MessagePayload.model_validate(strip_routing_metadata(packet.payload))
        text = payload.plain_text()
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO records(record_id, timestamp, ptype, from_module, to_module, packet_json) "
                "VALUES (?,?,?,?,?,?)",
                (record_id, packet.timestamp, "message", packet.from_module, packet.to_module, packet.model_dump_json()),
            )
            connection.execute(
                "INSERT INTO messages(record_id, timestamp, platform, session, sender_platform, sender_ref, "
                "sender_name, sender_kind, receiver_platform, receiver_ref, receiver_name, receiver_kind, plain_text) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record_id,
                    packet.timestamp,
                    payload.platform,
                    payload.session_id,
                    payload.sender.platform,
                    payload.sender.ref,
                    payload.sender.name,
                    payload.sender.kind,
                    payload.receiver.platform,
                    payload.receiver.ref,
                    payload.receiver.name,
                    payload.receiver.kind,
                    text,
                ),
            )
            self._upsert_party(connection, payload.sender, packet.timestamp)
            self._upsert_party(connection, payload.receiver, packet.timestamp)
            self._upsert_group(connection, payload, packet.timestamp)
            if payload.scene == "group" and payload.sender.kind in ("user", "persona"):
                connection.execute(
                    "INSERT INTO memberships(platform, group_ref, user_ref, role, card, joined_at, raw_json, ts) "
                    "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(platform, group_ref, user_ref) DO UPDATE SET "
                    "role = excluded.role, card = excluded.card, raw_json = excluded.raw_json, ts = excluded.ts",
                    (
                        payload.platform,
                        payload.session_id,
                        payload.sender.ref,
                        "member",
                        payload.sender.name,
                        None,
                        json.dumps(payload.sender.model_dump(mode="python"), ensure_ascii=False),
                        packet.timestamp,
                    ),
                )
            connection.commit()
        return text

    def _upsert_party(self, connection: sqlite3.Connection, party: Any, ts: float) -> None:
        if party.kind == "event_source":
            return
        platform = "persona" if party.kind == "persona" else party.platform
        connection.execute(
            "INSERT INTO users(platform, ref, name, is_persona, raw_json, first_seen_ts, ts) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(platform, ref) DO UPDATE SET name = excluded.name, is_persona = excluded.is_persona, "
            "raw_json = excluded.raw_json, ts = excluded.ts",
            (
                platform,
                party.ref,
                party.name,
                1 if party.kind == "persona" else 0,
                json.dumps(party.model_dump(mode="python"), ensure_ascii=False),
                ts,
                ts,
            ),
        )

    def _upsert_group(self, connection: sqlite3.Connection, payload: MessagePayload, ts: float) -> None:
        if payload.scene == "observation":
            return
        connection.execute(
            "INSERT INTO groups(platform, ref, name, is_group, raw_json, ts) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(platform, ref) DO UPDATE SET name = excluded.name, is_group = excluded.is_group, "
            "raw_json = excluded.raw_json, ts = excluded.ts",
            (
                payload.platform,
                payload.session_id,
                payload.session_id,
                1 if payload.scene == "group" else 0,
                json.dumps({"scene": payload.scene}, ensure_ascii=False),
                ts,
            ),
        )

    def _insert_action(self, record_id: str, packet: Packet) -> None:
        payload = ActionPayload.model_validate(strip_routing_metadata(packet.payload))
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO records(record_id, timestamp, ptype, from_module, to_module, packet_json) "
                "VALUES (?,?,?,?,?,?)",
                (
                    record_id,
                    packet.timestamp,
                    self._ptype(packet),
                    packet.from_module,
                    packet.to_module,
                    packet.model_dump_json(),
                ),
            )
            connection.execute(
                "INSERT INTO actions(record_id, timestamp, action_name, call_id, kind, caller, callee) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    record_id,
                    packet.timestamp,
                    payload.action_name,
                    payload.call_id,
                    payload.kind,
                    packet.from_module,
                    packet.to_module or "",
                ),
            )
            connection.commit()

    async def _vectorize_message(self, record_id: str, text: str) -> None:
        if not text.strip():
            return
        try:
            vector = await self.embedding.embed_one(text)
        except EmbeddingServiceError as exc:
            LOGGER.warning("消息向量化失败，仅保留文本留痕: record_id=%s error=%s", record_id, exc)
            return
        await asyncio.to_thread(self._write_message_vector, record_id, vector)

    def _write_message_vector(self, record_id: str, vector: list[float]) -> None:
        packed = pack_vector(vector)
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM vec_messages WHERE record_id = ?", (record_id,))
            connection.execute("INSERT INTO vec_messages(record_id, embedding) VALUES (?,?)", (record_id, packed))
            connection.commit()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    async def query(self, params: dict[str, Any]) -> dict[str, Any]:
        query_type = params.get("type")
        if query_type == "packet":
            return await asyncio.to_thread(self._query_packets, params)
        if query_type == "message":
            return await self._query_messages(params)
        if query_type == "action":
            return await asyncio.to_thread(self._query_actions, params)
        if query_type == "dataset":
            return await self._query_dataset(params)
        raise DataStoreError(f"未知查询类型: {query_type!r}")

    @staticmethod
    def _int_param(params: dict[str, Any], key: str, default: int) -> int:
        value = params.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise DataStoreError(f"{key} 必须是整数")
        if value < 0 or value > MAX_LIMIT:
            raise DataStoreError(f"{key} 必须在 0~{MAX_LIMIT} 之间")
        return value

    def _query_packets(self, params: dict[str, Any]) -> dict[str, Any]:
        clauses: list[str] = []
        values: list[Any] = []
        if params.get("start_ts") is not None:
            clauses.append("timestamp >= ?")
            values.append(float(params["start_ts"]))
        if params.get("end_ts") is not None:
            clauses.append("timestamp <= ?")
            values.append(float(params["end_ts"]))
        if params.get("ptype") is not None:
            clauses.append("ptype = ?")
            values.append(str(params["ptype"]))
        if params.get("from_module") is not None:
            clauses.append("from_module = ?")
            values.append(str(params["from_module"]))
        if params.get("to_module") is not None:
            clauses.append("to_module = ?")
            values.append(str(params["to_module"]))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit = self._int_param(params, "limit", 50)
        offset = self._int_param(params, "offset", 0)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT record_id, timestamp, ptype, from_module, to_module, packet_json FROM records {where} "
                "ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                [*values, limit, offset],
            ).fetchall()
        items = [
            {
                "record_id": row["record_id"],
                "timestamp": row["timestamp"],
                "ptype": row["ptype"],
                "from_module": row["from_module"],
                "to_module": row["to_module"],
                "packet": json.loads(row["packet_json"]),
            }
            for row in rows
        ]
        return {"items": items}

    async def _query_messages(self, params: dict[str, Any]) -> dict[str, Any]:
        clauses: list[str] = []
        values: list[Any] = []
        if params.get("message_id") is not None:
            with self._lock, self._connect() as connection:
                record = connection.execute(
                    "SELECT record_id FROM records WHERE json_extract(packet_json, '$.payload.message_id') = ? "
                    "AND ptype = 'message' ORDER BY timestamp DESC LIMIT 1",
                    (str(params["message_id"]),),
                ).fetchone()
            if record is None:
                return {"items": []}
            clauses.append("record_id = ?")
            values.append(record["record_id"])
        for key, column in (("platform", "platform"), ("session", "session")):
            if params.get(key) is not None:
                clauses.append(f"{column} = ?")
                values.append(str(params[key]))
        if params.get("user") is not None:
            clauses.append("(sender_ref = ? OR receiver_ref = ?)")
            values.extend([str(params["user"]), str(params["user"])])
        if params.get("start_ts") is not None:
            clauses.append("timestamp >= ?")
            values.append(float(params["start_ts"]))
        if params.get("end_ts") is not None:
            clauses.append("timestamp <= ?")
            values.append(float(params["end_ts"]))
        limit = self._int_param(params, "limit", 50)
        offset = self._int_param(params, "offset", 0)
        semantic = params.get("semantic_query")
        if semantic:
            if not isinstance(semantic, str) or semantic.strip() == "":
                raise DataStoreError("semantic_query 必须是非空字符串")
            vector = await self.embedding.embed_one(semantic)
            packed = pack_vector(vector)
            inner_limit = min(max(limit + offset + 100, 200), MAX_LIMIT)
            inner = (
                "SELECT m.*, v.distance AS distance FROM vec_messages v "
                "JOIN messages m ON m.record_id = v.record_id "
                "WHERE v.embedding MATCH ? AND k = ? ORDER BY v.distance"
            )
            outer_where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._lock, self._connect() as connection:
                rows = connection.execute(
                    f"SELECT * FROM ({inner}) {outer_where} ORDER BY distance LIMIT ? OFFSET ?",
                    [packed, inner_limit, *values, limit, offset],
                ).fetchall()
        else:
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._lock, self._connect() as connection:
                rows = connection.execute(
                    f"SELECT m.* FROM messages m {where} ORDER BY m.timestamp DESC LIMIT ? OFFSET ?",
                    [*values, limit, offset],
                ).fetchall()
        return {"items": [self._message_item(row) for row in rows]}

    @staticmethod
    def _message_item(row: sqlite3.Row) -> dict[str, Any]:
        item = {
            "record_id": row["record_id"],
            "timestamp": row["timestamp"],
            "platform": row["platform"],
            "session": row["session"],
            "sender": {
                "platform": row["sender_platform"],
                "ref": row["sender_ref"],
                "name": row["sender_name"],
                "kind": row["sender_kind"],
            },
            "receiver": {
                "platform": row["receiver_platform"],
                "ref": row["receiver_ref"],
                "name": row["receiver_name"],
                "kind": row["receiver_kind"],
            },
            "plain_text": row["plain_text"],
        }
        keys = row.keys()
        if "distance" in keys:
            item["distance"] = row["distance"]
        return item

    def _query_actions(self, params: dict[str, Any]) -> dict[str, Any]:
        clauses: list[str] = []
        values: list[Any] = []
        for key in ("action_name", "call_id", "kind"):
            if params.get(key) is not None:
                clauses.append(f"{key} = ?")
                values.append(str(params[key]))
        for key in ("caller", "callee"):
            if params.get(key) is not None:
                clauses.append(f"{key} = ?")
                values.append(str(params[key]))
        if params.get("start_ts") is not None:
            clauses.append("timestamp >= ?")
            values.append(float(params["start_ts"]))
        if params.get("end_ts") is not None:
            clauses.append("timestamp <= ?")
            values.append(float(params["end_ts"]))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit = self._int_param(params, "limit", 50)
        offset = self._int_param(params, "offset", 0)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT record_id, timestamp, action_name, call_id, kind, caller, callee FROM actions {where} "
                "ORDER BY timestamp DESC LIMIT ? OFFSET ?",
                [*values, limit, offset],
            ).fetchall()
        return {
            "items": [
                {
                    "record_id": row["record_id"],
                    "timestamp": row["timestamp"],
                    "action_name": row["action_name"],
                    "call_id": row["call_id"],
                    "kind": row["kind"],
                    "caller": row["caller"],
                    "callee": row["callee"],
                }
                for row in rows
            ]
        }

    # ------------------------------------------------------------------
    # 用户 / 群 / 成员 / 同一人
    # ------------------------------------------------------------------

    def query_user(self, params: dict[str, Any]) -> dict[str, Any]:
        platform = params.get("platform")
        ref = params.get("ref")
        group_ref = params.get("group_ref")
        result: dict[str, Any] = {
            "user": None,
            "group": None,
            "memberships": [],
            "group_key": None,
            "linked_accounts": [],
        }
        with self._lock, self._connect() as connection:
            if platform is not None and ref is not None:
                row = connection.execute(
                    "SELECT * FROM users WHERE platform = ? AND ref = ?", (str(platform), str(ref))
                ).fetchone()
                result["user"] = dict(row) if row is not None else None
                component = self._same_person_component(connection, str(platform), str(ref))
                result["group_key"] = self._component_representative(connection, component)
                result["linked_accounts"] = self._accounts_detail(connection, component)
            if group_ref is not None:
                group_platform = str(platform) if platform is not None else None
                if group_platform is None:
                    raise DataStoreError("按 group_ref 查询时必须提供 platform")
                group_row = connection.execute(
                    "SELECT * FROM groups WHERE platform = ? AND ref = ?", (group_platform, str(group_ref))
                ).fetchone()
                result["group"] = dict(group_row) if group_row is not None else None
                membership_rows = connection.execute(
                    "SELECT m.*, u.name AS user_name, u.is_persona FROM memberships m "
                    "LEFT JOIN users u ON u.platform = m.platform AND u.ref = m.user_ref "
                    "WHERE m.platform = ? AND m.group_ref = ? ORDER BY m.user_ref",
                    (group_platform, str(group_ref)),
                ).fetchall()
                result["memberships"] = [dict(row) for row in membership_rows]
        return result

    def _same_person_component(self, connection: sqlite3.Connection, platform: str, ref: str) -> list[str]:
        origin = account_key(platform, ref)
        rows = connection.execute("SELECT * FROM same_person_edges ORDER BY ts ASC, edge_id ASC").fetchall()
        adjacency: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            a = account_key(row["account_a_platform"], row["account_a_ref"])
            b = account_key(row["account_b_platform"], row["account_b_ref"])
            if a == b:
                continue
            if row["kind"] == "link":
                adjacency[a].add(b)
                adjacency[b].add(a)
            elif row["kind"] == "unlink":
                adjacency[a].discard(b)
                adjacency[b].discard(a)
        visited = {origin}
        queue = [origin]
        while queue:
            node = queue.pop()
            for neighbour in adjacency.get(node, set()):
                if neighbour not in visited:
                    visited.add(neighbour)
                    queue.append(neighbour)
        return sorted(visited)

    def _component_representative(self, connection: sqlite3.Connection, component: list[str]) -> str:
        best_key: tuple[float, str] | None = None
        best_account = component[0]
        for account in component:
            platform, ref = parse_account(account)
            row = connection.execute(
                "SELECT first_seen_ts FROM users WHERE platform = ? AND ref = ?", (platform, ref)
            ).fetchone()
            first_seen = float(row["first_seen_ts"]) if row is not None else float("inf")
            key = (first_seen, account)
            if best_key is None or key < best_key:
                best_key = key
                best_account = account
        return best_account

    def _accounts_detail(self, connection: sqlite3.Connection, accounts: list[str]) -> list[dict[str, Any]]:
        details: list[dict[str, Any]] = []
        for account in accounts:
            platform, ref = parse_account(account)
            row = connection.execute(
                "SELECT name, is_persona, first_seen_ts FROM users WHERE platform = ? AND ref = ?", (platform, ref)
            ).fetchone()
            details.append(
                {
                    "account": account,
                    "platform": platform,
                    "ref": ref,
                    "name": row["name"] if row is not None else "",
                    "is_persona": bool(row["is_persona"]) if row is not None else False,
                    "first_seen_ts": row["first_seen_ts"] if row is not None else None,
                }
            )
        return details

    def link_identity(self, account_a: str, account_b: str, reason: str) -> dict[str, Any]:
        a = parse_account(account_a)
        b = parse_account(account_b)
        if not isinstance(reason, str):
            raise DataStoreError("reason 必须是字符串")
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO same_person_edges(account_a_platform, account_a_ref, account_b_platform, "
                "account_b_ref, kind, reason, ts) VALUES (?,?,?,?,?,?,?)",
                (a[0], a[1], b[0], b[1], "link", reason, time.time()),
            )
            connection.commit()
            component = self._same_person_component(connection, a[0], a[1])
            group_key = self._component_representative(connection, component)
        return {"status": "ok", "group_key": group_key, "linked_accounts": component}

    def unlink_identity(self, account_a: str, account_b: str, reason: str) -> dict[str, Any]:
        a = parse_account(account_a)
        b = parse_account(account_b)
        if not isinstance(reason, str):
            raise DataStoreError("reason 必须是字符串")
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO same_person_edges(account_a_platform, account_a_ref, account_b_platform, "
                "account_b_ref, kind, reason, ts) VALUES (?,?,?,?,?,?,?)",
                (a[0], a[1], b[0], b[1], "unlink", reason, time.time()),
            )
            connection.commit()
            component = self._same_person_component(connection, a[0], a[1])
            group_key = self._component_representative(connection, component)
        return {"status": "ok", "group_key": group_key, "linked_accounts": component}

    async def write_back_transcript(self, record_id: str, text: str) -> dict[str, Any]:
        if not isinstance(record_id, str) or record_id == "":
            raise DataStoreError("record_id 不能为空")
        if not isinstance(text, str):
            raise DataStoreError("text 必须是字符串")
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT record_id FROM messages WHERE record_id = ?", (record_id,)).fetchone()
            if row is None:
                raise DataStoreError(f"消息留痕不存在: {record_id}")
            connection.execute("UPDATE messages SET plain_text = ? WHERE record_id = ?", (text, record_id))
            connection.commit()
        if text.strip():
            try:
                vector = await self.embedding.embed_one(text)
            except EmbeddingServiceError as exc:
                raise DataStoreError(f"转写写回后向量化失败: {exc}") from exc
            await asyncio.to_thread(self._write_message_vector, record_id, vector)
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # 动态协议数据集
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_dataset_name(dataset: str) -> str:
        if not isinstance(dataset, str) or not DATASET_PATTERN.match(dataset):
            raise DatasetError(f"dataset 必须匹配 {DATASET_PATTERN.pattern}: {dataset!r}")
        return dataset

    def _dataset_meta(self, connection: sqlite3.Connection, dataset: str) -> dict[str, Any] | None:
        row = connection.execute("SELECT * FROM _dataset_schemas WHERE dataset = ?", (dataset,)).fetchone()
        if row is None:
            return None
        raw = json.loads(row["fields_json"])
        if isinstance(raw, dict):
            fields = raw.get("fields", [])
            vector_field = raw.get("vector_field")
        else:
            fields = raw
            vector_field = None
        return {
            "dataset": row["dataset"],
            "owner_module": row["owner_module"],
            "fields": fields,
            "indexes": json.loads(row["indexes_json"]),
            "has_vector": bool(row["has_vector"]),
            "vector_field": vector_field,
            "created_ts": row["created_ts"],
        }

    def define_dataset(
        self,
        dataset: str,
        fields: list[dict[str, Any]],
        indexes: list[Any] | None,
        vector_field: str | None,
        owner_module: str,
    ) -> dict[str, Any]:
        self._validate_dataset_name(dataset)
        if not isinstance(fields, list) or not fields:
            raise DatasetError("fields 必须是非空数组")
        normalized_fields: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in fields:
            if not isinstance(item, dict):
                raise DatasetError("fields 元素必须是对象")
            name = item.get("name")
            if not isinstance(name, str) or not FIELD_PATTERN.match(name):
                raise DatasetError(f"字段名必须匹配 {FIELD_PATTERN.pattern}: {name!r}")
            if name in SYSTEM_COLUMNS:
                raise DatasetError(f"字段名不能使用系统列: {name}")
            if name in seen:
                raise DatasetError(f"字段重复: {name}")
            seen.add(name)
            field_type = str(item.get("type", "")).upper()
            if field_type not in FIELD_TYPES:
                raise DatasetError(f"字段类型必须是 {FIELD_TYPES}: {field_type!r}")
            primary_key = bool(item.get("primary_key", False))
            not_null = bool(item.get("not_null", False))
            normalized_fields.append(
                {"name": name, "type": field_type, "primary_key": primary_key, "not_null": not_null}
            )
        if indexes is None:
            indexes = []
        if not isinstance(indexes, list):
            raise DatasetError("indexes 必须是数组")
        normalized_indexes: list[list[str]] = []
        for entry in indexes:
            columns = [entry] if isinstance(entry, str) else entry
            if not isinstance(columns, list) or not columns:
                raise DatasetError("indexes 的每一项必须是列名或列名数组")
            for column in columns:
                if not isinstance(column, str):
                    raise DatasetError("索引列名必须是字符串")
            normalized_indexes.append(list(columns))

        if vector_field is not None:
            if not isinstance(vector_field, str) or vector_field not in seen:
                raise DatasetError(f"vector_field 必须是已声明字段: {vector_field!r}")
            if next(f for f in normalized_fields if f["name"] == vector_field)["type"] != "TEXT":
                raise DatasetError("vector_field 必须是 TEXT 字段")

        table = f"ds_{dataset}"
        with self._lock, self._connect() as connection:
            existing = self._dataset_meta(connection, dataset)
            if existing is None:
                columns_sql = ["_row_id INTEGER PRIMARY KEY AUTOINCREMENT", "record_id TEXT", "ts REAL NOT NULL"]
                for field in normalized_fields:
                    columns_sql.append(self._column_sql(field))
                connection.execute(f"CREATE TABLE IF NOT EXISTS {_quote(table)} ({', '.join(columns_sql)})")
                merged_fields = normalized_fields
                merged_indexes = normalized_indexes
                has_vector = vector_field is not None
                connection.execute(
                    "INSERT INTO _dataset_schemas(dataset, owner_module, fields_json, indexes_json, has_vector, created_ts) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        dataset,
                        owner_module,
                        json.dumps({"fields": merged_fields, "vector_field": vector_field}, ensure_ascii=False),
                        json.dumps(merged_indexes, ensure_ascii=False),
                        1 if has_vector else 0,
                        time.time(),
                    ),
                )
            else:
                if existing["owner_module"] != owner_module:
                    raise DatasetError(
                        f"数据集 {dataset} 属于模块 {existing['owner_module']}，{owner_module} 无权修改"
                    )
                merged_fields = list(existing["fields"])
                known = {field["name"] for field in merged_fields}
                for field in normalized_fields:
                    if field["name"] not in known:
                        connection.execute(
                            f"ALTER TABLE {_quote(table)} ADD COLUMN {self._column_sql(field, with_not_null=False)}"
                        )
                        merged_fields.append(field)
                        known.add(field["name"])
                merged_indexes = list(existing["indexes"])
                for entry in normalized_indexes:
                    if entry not in merged_indexes:
                        merged_indexes.append(entry)
                has_vector = existing["has_vector"]
                if vector_field is not None:
                    if existing["vector_field"] not in (None, vector_field):
                        raise DatasetError(f"数据集 {dataset} 已有不同的 vector_field")
                    has_vector = True
                connection.execute(
                    "UPDATE _dataset_schemas SET fields_json = ?, indexes_json = ?, has_vector = ? WHERE dataset = ?",
                    (
                        json.dumps({"fields": merged_fields, "vector_field": vector_field or existing["vector_field"]}, ensure_ascii=False),
                        json.dumps(merged_indexes, ensure_ascii=False),
                        1 if has_vector else 0,
                        dataset,
                    ),
                )

            index_columns = {field["name"] for field in merged_fields} | {"record_id", "ts"}
            for position, entry in enumerate(merged_indexes):
                for column in entry:
                    if column not in index_columns:
                        raise DatasetError(f"索引列不存在: {column}")
                index_name = f"idx_ds_{dataset}_{position}"
                columns = ", ".join(_quote(column) for column in entry)
                connection.execute(f"CREATE INDEX IF NOT EXISTS {_quote(index_name)} ON {_quote(table)} ({columns})")

            if has_vector:
                connection.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS {_quote('vec_' + table)} USING vec0(embedding float[{EMBEDDING_DIMENSION}])"
                )
            connection.commit()
            meta = self._dataset_meta(connection, dataset)
        assert meta is not None
        return {
            "dataset": dataset,
            "table": table,
            "fields": meta["fields"],
            "indexes": meta["indexes"],
            "has_vector": meta["has_vector"],
            "vector_field": meta["vector_field"],
        }

    @staticmethod
    def _column_sql(field: dict[str, Any], *, with_not_null: bool = True) -> str:
        sql_type = "TEXT" if field["type"] == "JSON" else field["type"]
        parts = [_quote(field["name"]), sql_type]
        if field.get("primary_key"):
            parts.append("UNIQUE")
        if with_not_null and field.get("not_null"):
            parts.append("NOT NULL")
        return " ".join(parts)

    async def store_dataset(
        self,
        dataset: str,
        data: dict[str, Any] | list[dict[str, Any]],
        record_id: str | None = None,
    ) -> dict[str, Any]:
        self._validate_dataset_name(dataset)
        rows = [data] if isinstance(data, dict) else data
        if not isinstance(rows, list) or not rows:
            raise DatasetError("data 必须是非空对象或对象数组")
        with self._lock, self._connect() as connection:
            meta = self._dataset_meta(connection, dataset)
        if meta is None:
            raise DatasetError(f"数据集未注册: {dataset}")
        fields = {field["name"]: field for field in meta["fields"]}
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise DatasetError(f"data[{index}] 必须是对象")
            unknown = set(row) - set(fields)
            if unknown:
                raise DatasetError(f"data[{index}] 含未声明字段: {sorted(unknown)}")
            for name, field in fields.items():
                if field.get("not_null") and name not in row:
                    raise DatasetError(f"data[{index}] 缺少必填字段: {name}")

        vectors: dict[int, list[float]] = {}
        if meta["has_vector"] and meta["vector_field"]:
            texts: list[tuple[int, str]] = []
            for index, row in enumerate(rows):
                value = row.get(meta["vector_field"])
                if isinstance(value, str) and value.strip():
                    texts.append((index, value))
            if texts:
                embedded = await self.embedding.embed([text for _, text in texts])
                for (index, _), vector in zip(texts, embedded):
                    vectors[index] = vector

        first_record_id = record_id or uuid.uuid4().hex
        created: list[str] = []
        with self._lock, self._connect() as connection:
            for index, row in enumerate(rows):
                row_id = first_record_id if index == 0 else uuid.uuid4().hex
                created.append(row_id)
                columns = ["record_id", "ts"]
                values: list[Any] = [row_id, time.time()]
                for name, value in row.items():
                    field = fields[name]
                    columns.append(_quote(name))
                    values.append(json.dumps(value, ensure_ascii=False) if field["type"] == "JSON" else value)
                placeholders = ", ".join("?" for _ in columns)
                cursor = connection.execute(
                    f"INSERT INTO {_quote('ds_' + dataset)} ({', '.join(columns)}) VALUES ({placeholders})",
                    values,
                )
                if index in vectors:
                    packed = pack_vector(vectors[index])
                    connection.execute(
                        f"INSERT INTO {_quote('vec_ds_' + dataset)}(rowid, embedding) VALUES (?,?)",
                        (cursor.lastrowid, packed),
                    )
            connection.commit()
        return {"record_id": first_record_id, "record_ids": created}

    async def _query_dataset(self, params: dict[str, Any]) -> dict[str, Any]:
        dataset = self._validate_dataset_name(params.get("dataset", ""))
        with self._lock, self._connect() as connection:
            meta = self._dataset_meta(connection, dataset)
        if meta is None:
            raise DatasetError(f"数据集未注册: {dataset}")
        fields = {field["name"]: field for field in meta["fields"]}
        columns = set(fields) | {"record_id", "ts"}
        clauses, values = self._build_filters(params.get("filters"), columns)
        limit = self._int_param(params, "limit", 50)
        offset = self._int_param(params, "offset", 0)
        order_by = self._parse_order_by(params.get("order_by", "ts DESC"), columns)
        semantic = params.get("semantic_query")
        table = _quote("ds_" + dataset)
        if semantic:
            if not meta["has_vector"]:
                raise DatasetError(f"数据集 {dataset} 未开启向量检索")
            if not isinstance(semantic, str) or semantic.strip() == "":
                raise DatasetError("semantic_query 必须是非空字符串")
            vector = await self.embedding.embed_one(semantic)
            packed = pack_vector(vector)
            inner_limit = min(max(limit + offset + 100, 200), MAX_LIMIT)
            inner_where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = (
                f"SELECT * FROM (SELECT d.*, v.distance AS distance FROM {_quote('vec_ds_' + dataset)} v "
                f"JOIN {table} d ON d._row_id = v.rowid WHERE v.embedding MATCH ? AND k = ? "
                f"ORDER BY v.distance) {inner_where} "
                f"ORDER BY distance LIMIT ? OFFSET ?"
            )
            with self._lock, self._connect() as connection:
                rows = connection.execute(sql, [packed, inner_limit, *values, limit, offset]).fetchall()
        else:
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"SELECT * FROM {table} {where} ORDER BY {order_by} LIMIT ? OFFSET ?"
            with self._lock, self._connect() as connection:
                rows = connection.execute(sql, [*values, limit, offset]).fetchall()
        items = [self._dataset_item(row, fields) for row in rows]
        return {"items": items, "dataset": dataset}

    def _build_filters(self, filters: Any, columns: set[str]) -> tuple[list[str], list[Any]]:
        if filters is None:
            return [], []
        if not isinstance(filters, dict):
            raise DatasetError("filters 必须是对象")
        clauses: list[str] = []
        values: list[Any] = []
        for column, condition in filters.items():
            if column not in columns or column == "_row_id":
                raise DatasetError(f"过滤字段不存在: {column}")
            quoted = _quote(column)
            if isinstance(condition, dict):
                for operator, operand in condition.items():
                    if operator == "$gte":
                        clauses.append(f"{quoted} >= ?")
                        values.append(operand)
                    elif operator == "$lte":
                        clauses.append(f"{quoted} <= ?")
                        values.append(operand)
                    elif operator == "$gt":
                        clauses.append(f"{quoted} > ?")
                        values.append(operand)
                    elif operator == "$lt":
                        clauses.append(f"{quoted} < ?")
                        values.append(operand)
                    elif operator == "$ne":
                        clauses.append(f"{quoted} != ?")
                        values.append(operand)
                    elif operator == "$in":
                        if not isinstance(operand, list) or not operand:
                            raise DatasetError("$in 必须是非空数组")
                        placeholders = ", ".join("?" for _ in operand)
                        clauses.append(f"{quoted} IN ({placeholders})")
                        values.extend(operand)
                    else:
                        raise DatasetError(f"不支持的过滤操作符: {operator}")
            else:
                clauses.append(f"{quoted} = ?")
                values.append(condition)
        return clauses, values

    @staticmethod
    def _parse_order_by(order_by: Any, columns: set[str]) -> str:
        if not isinstance(order_by, str) or order_by.strip() == "":
            raise DatasetError("order_by 必须是非空字符串")
        tokens = order_by.strip().split()
        if len(tokens) > 2:
            raise DatasetError(f"order_by 非法: {order_by!r}")
        column = tokens[0]
        direction = tokens[1].upper() if len(tokens) == 2 else "ASC"
        if column not in columns or column == "_row_id":
            raise DatasetError(f"排序字段不存在: {column}")
        if direction not in ("ASC", "DESC"):
            raise DatasetError(f"排序方向必须是 ASC/DESC: {direction}")
        return f"{_quote(column)} {direction}"

    @staticmethod
    def _dataset_item(row: sqlite3.Row, fields: dict[str, dict[str, Any]]) -> dict[str, Any]:
        item: dict[str, Any] = {
            "record_id": row["record_id"],
            "ts": row["ts"],
        }
        for name, field in fields.items():
            item[name] = json.loads(row[name]) if field["type"] == "JSON" and row[name] is not None else row[name]
        keys = row.keys()
        if "distance" in keys:
            item["distance"] = row["distance"]
        return item


__all__ = [
    "DataStoreError",
    "DataStoreRepository",
    "DatasetError",
    "account_key",
    "pack_vector",
    "parse_account",
]
