"""记忆四路径召回（向量 + BM25 + 最近 + 边联想）+ 艾宾浩斯加权 + MMR 多样性重排。"""

from __future__ import annotations

import json
import math
import sqlite3
import struct
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from . import ebbinghaus

EMBEDDING_DIMENSION = 1024


def _to_epoch(value: Any) -> float | None:
    """把数值时间戳或 ISO 时间字符串统一转换为秒，便于跨新旧数据排序。"""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return parsed.timestamp()
    return None


def chronological_key(item: dict[str, Any]) -> tuple[float, float, str]:
    """时间线正序键：event_time（缺失时回退 timestamp）、timestamp、fact_id。"""

    raw_timestamp = item.get("timestamp")
    if isinstance(raw_timestamp, bool) or not isinstance(raw_timestamp, (int, float)):
        timestamp = 0.0
    else:
        timestamp = float(raw_timestamp)
    event_time = _to_epoch(item.get("event_time"))
    if event_time is None:
        event_time = timestamp
    return (event_time, timestamp, str(item.get("fact_id") or ""))


def sort_facts_chronologically(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(facts, key=chronological_key)


@dataclass(frozen=True)
class RecallParams:
    semantic_top_k: int = 30
    bm25_top_k: int = 30
    recent_count: int = 10
    edge_per_node: int = 5
    final_top_n: int = 15
    per_subject_cap: int = 5
    mmr_lambda: float = 0.7

    def __post_init__(self) -> None:
        for name in (
            "semantic_top_k",
            "bm25_top_k",
            "recent_count",
            "edge_per_node",
            "final_top_n",
            "per_subject_cap",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} 必须是正整数")
        if not (0.0 < self.mmr_lambda <= 1.0):
            raise ValueError("mmr_lambda 必须在 (0, 1] 内")


DEFAULT_PARAMS = RecallParams()


def _unpack_vector(blob: bytes) -> list[float]:
    if len(blob) != EMBEDDING_DIMENSION * 4:
        raise ValueError(f"向量 blob 长度非法: {len(blob)}")
    return list(struct.unpack(f"{EMBEDDING_DIMENSION}f", blob))


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    numerator = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm <= 0 or right_norm <= 0:
        return 0.0
    value = numerator / (left_norm * right_norm)
    return max(0.0, min(1.0, value))


def distance_to_similarity(distance: float) -> float:
    """sqlite-vec 的 L2 距离转换为余弦相似度（向量已 L2 归一化）。"""

    value = 1.0 - (float(distance) * float(distance)) / 2.0
    return max(0.0, min(1.0, value))


def _fact_keys(row: sqlite3.Row) -> list[str]:
    keys: list[str] = []
    try:
        subjects = json.loads(row["subject_json"])
    except (TypeError, ValueError):
        subjects = []
    if isinstance(subjects, list):
        keys.extend(str(subject) for subject in subjects if subject)
    topic = row["topic"]
    if isinstance(topic, str) and topic.strip():
        keys.append(f"topic:{topic.strip()}")
    return keys or [f"fact:{row['fact_id']}"]


def fact_to_dict(
    row: sqlite3.Row,
    *,
    scores: dict[str, float] | None = None,
    weight: float | None = None,
    relevance: float | None = None,
) -> dict[str, Any]:
    try:
        subjects = json.loads(row["subject_json"])
    except (TypeError, ValueError):
        subjects = []
    item: dict[str, Any] = {
        "fact_id": row["fact_id"],
        "persona_id": row["persona_id"],
        "subject": subjects,
        "topic": row["topic"],
        "content": row["content"],
        "source": row["source"],
        "S": row["S"],
        "stability": row["S"],
        "last_reinforce": row["last_reinforce"],
        "last_accessed": row["last_reinforce"],
        "access_count": row["access_count"],
        "timestamp": row["timestamp"],
        "event_time": row["event_time"],
        "emb_version": row["emb_version"],
    }
    if scores is not None:
        item["scores"] = scores
    if weight is not None:
        item["weight"] = weight
    if relevance is not None:
        item["relevance"] = relevance
    return item


def recall(
    connection: sqlite3.Connection,
    *,
    query_vector: Sequence[float],
    tokens: Sequence[str],
    params: RecallParams,
    now: float,
    persona_id: str,
    subject_accounts: set[str] | None = None,
) -> list[dict[str, Any]]:
    """执行四路召回、加权与 MMR 重排，并对入选条目强化写回。"""

    semantic: dict[str, float] = {}
    bm25: dict[str, float] = {}
    other: dict[str, float] = {}
    fact_rows: dict[str, sqlite3.Row] = {}

    def _load_fact(fact_id: str) -> sqlite3.Row | None:
        if fact_id in fact_rows:
            return fact_rows[fact_id]
        row = connection.execute("SELECT * FROM facts WHERE fact_id = ?", (fact_id,)).fetchone()
        if row is not None:
            fact_rows[fact_id] = row
        return row

    packed = struct.pack(f"{EMBEDDING_DIMENSION}f", *query_vector)

    # 路径 1：语义向量（vec0 与 facts 联查时用 k=? 约束，sqlite-vec 0.1.9 的强制语法）
    semantic_rows = connection.execute(
        "SELECT v.fact_id AS fact_id, v.distance AS distance FROM vec_facts v "
        "JOIN facts f ON f.fact_id = v.fact_id "
        "WHERE v.embedding MATCH ? AND k = ?",
        (packed, int(params.semantic_top_k)),
    ).fetchall()
    for row in semantic_rows:
        fact = _load_fact(row["fact_id"])
        if fact is None or fact["source"] == "core":
            continue
        semantic[row["fact_id"]] = max(semantic.get(row["fact_id"], 0.0), distance_to_similarity(row["distance"]))

    # 路径 2：BM25 精确匹配（jieba 预处理后的 tokenized_text）
    token_list = [token for token in tokens if token.strip()]
    if token_list:
        match_query = " OR ".join(f'"{token}"' for token in token_list[:30])
        try:
            bm25_rows = connection.execute(
                "SELECT fact_id, bm25(fts_facts) AS score FROM fts_facts WHERE fts_facts MATCH ? "
                "ORDER BY score LIMIT ?",
                (match_query, int(params.bm25_top_k)),
            ).fetchall()
        except sqlite3.OperationalError:
            bm25_rows = []
        if bm25_rows:
            scores = [float(row["score"]) for row in bm25_rows]
            best, worst = min(scores), max(scores)
            for row in bm25_rows:
                fact = connection.execute("SELECT source FROM facts WHERE fact_id = ?", (row["fact_id"],)).fetchone()
                if fact is None or fact["source"] == "core":
                    continue
                value = float(row["score"])
                normalized = 1.0 if math.isclose(best, worst) else (worst - value) / (worst - best)
                bm25[row["fact_id"]] = max(bm25.get(row["fact_id"], 0.0), max(0.0, min(1.0, normalized)))

    # 路径 3：最近记忆
    recent_rows = connection.execute(
        "SELECT fact_id FROM facts WHERE source != 'core' ORDER BY timestamp DESC LIMIT ?",
        (int(params.recent_count),),
    ).fetchall()
    for row in recent_rows:
        other[row["fact_id"]] = max(other.get(row["fact_id"], 0.0), 1.0)

    # 路径 4：记忆边双向联想（对语义 + BM25 的前 10 个种子顺边扩展）
    seed_scores = {
        fact_id: semantic.get(fact_id, 0.0) + bm25.get(fact_id, 0.0) for fact_id in set(semantic) | set(bm25)
    }
    seeds = [fact_id for fact_id, _ in sorted(seed_scores.items(), key=lambda item: item[1], reverse=True)[:10]]
    max_edge_weight = 1.0
    edge_neighbours: list[tuple[str, float]] = []
    for seed in seeds:
        edges = connection.execute(
            "SELECT from_fact, to_fact, weight FROM fact_edges WHERE from_fact = ? OR to_fact = ? "
            "ORDER BY weight DESC LIMIT ?",
            (seed, seed, int(params.edge_per_node)),
        ).fetchall()
        for edge in edges:
            neighbour = edge["to_fact"] if edge["from_fact"] == seed else edge["from_fact"]
            weight = float(edge["weight"])
            max_edge_weight = max(max_edge_weight, weight)
            edge_neighbours.append((neighbour, weight))
    for neighbour, weight in edge_neighbours:
        normalized = max(0.0, min(1.0, weight / max_edge_weight))
        other[neighbour] = max(other.get(neighbour, 0.0), normalized)

    candidate_ids = set(semantic) | set(bm25) | set(other)
    if not candidate_ids:
        return []

    # 合并 + 过滤（core 永不参与召回；subject 过滤按同一人组展开后的账号集合）
    candidates: list[dict[str, Any]] = []
    for fact_id in candidate_ids:
        row = _load_fact(fact_id)
        if row is None or row["source"] == "core":
            continue
        if subject_accounts is not None:
            try:
                subjects = set(json.loads(row["subject_json"]))
            except (TypeError, ValueError):
                subjects = set()
            if subjects.isdisjoint(subject_accounts):
                continue
        retention_value = ebbinghaus.retention(float(row["S"]), float(row["last_reinforce"]), now)
        weight = ebbinghaus.combined_weight(
            semantic.get(fact_id, 0.0),
            bm25.get(fact_id, 0.0),
            other.get(fact_id, 0.0),
            retention_value,
        )
        candidates.append(
            {
                "row": row,
                "semantic": semantic.get(fact_id, 0.0),
                "bm25": bm25.get(fact_id, 0.0),
                "other": other.get(fact_id, 0.0),
                "retention": retention_value,
                "weight": weight,
            }
        )
    if not candidates:
        return []

    # MMR 多样性重排 + 同一认知对象硬上限
    vectors: dict[str, list[float]] = {}
    if candidates:
        placeholders = ",".join("?" for _ in candidates)
        for row in connection.execute(
            f"SELECT fact_id, embedding FROM vec_facts WHERE fact_id IN ({placeholders})",
            [candidate["row"]["fact_id"] for candidate in candidates],
        ).fetchall():
            vectors[row["fact_id"]] = _unpack_vector(row["embedding"])

    selected: list[dict[str, Any]] = []
    selected_ids: list[str] = []
    key_counts: dict[str, int] = {}
    remaining = list(candidates)
    while remaining and len(selected) < params.final_top_n:
        best_index = -1
        best_score = -math.inf
        for index, candidate in enumerate(remaining):
            keys = _fact_keys(candidate["row"])
            if any(key_counts.get(key, 0) >= params.per_subject_cap for key in keys):
                continue
            fact_id = candidate["row"]["fact_id"]
            vector = vectors.get(fact_id)
            max_similarity = 0.0
            if vector is not None and selected_ids:
                max_similarity = max(
                    _cosine(vector, vectors[other_id])
                    for other_id in selected_ids
                    if other_id in vectors
                )
            mmr_score = params.mmr_lambda * candidate["weight"] - (1.0 - params.mmr_lambda) * max_similarity
            if mmr_score > best_score:
                best_score = mmr_score
                best_index = index
        if best_index < 0:
            break
        chosen = remaining.pop(best_index)
        selected.append({**chosen, "mmr": best_score})
        fact_id = chosen["row"]["fact_id"]
        selected_ids.append(fact_id)
        for key in _fact_keys(chosen["row"]):
            key_counts[key] = key_counts.get(key, 0) + 1

    # 命中强化：S *= 1.25 + 1，last_reinforce = now，access_count += 1
    results: list[dict[str, Any]] = []
    for chosen in selected:
        row = chosen["row"]
        new_stability = ebbinghaus.reinforce(float(row["S"]))
        connection.execute(
            "UPDATE facts SET S = ?, last_reinforce = ?, access_count = access_count + 1 WHERE fact_id = ?",
            (new_stability, now, row["fact_id"]),
        )
        updated = connection.execute("SELECT * FROM facts WHERE fact_id = ?", (row["fact_id"],)).fetchone()
        assert updated is not None
        results.append(
            fact_to_dict(
                updated,
                scores={
                    "semantic": chosen["semantic"],
                    "bm25": chosen["bm25"],
                    "edge_or_recent": chosen["other"],
                    "retention": chosen["retention"],
                },
                weight=chosen["weight"],
                relevance=chosen["mmr"],
            )
        )
    connection.commit()
    # MMR 只决定入选集合，返回前按事件时间线正序排列。
    return sort_facts_chronologically(results)


def query_by_subject(
    connection: sqlite3.Connection,
    *,
    persona_id: str,
    subject_accounts: set[str],
    now: float,
    limit: int,
) -> list[dict[str, Any]]:
    """无 context 的按人查询：按“强度 × 保持率”排序并同样触发命中强化。"""

    rows = connection.execute(
        "SELECT * FROM facts WHERE source != 'core' ORDER BY timestamp DESC LIMIT 2000"
    ).fetchall()
    matched: list[tuple[float, sqlite3.Row]] = []
    for row in rows:
        try:
            subjects = set(json.loads(row["subject_json"]))
        except (TypeError, ValueError):
            subjects = set()
        if subjects.isdisjoint(subject_accounts):
            continue
        matched.append((ebbinghaus.decayed_weight(float(row["S"]), float(row["last_reinforce"]), now), row))
    matched.sort(key=lambda item: item[0], reverse=True)
    selected = matched[:limit]
    results: list[dict[str, Any]] = []
    for _, row in selected:
        new_stability = ebbinghaus.reinforce(float(row["S"]))
        connection.execute(
            "UPDATE facts SET S = ?, last_reinforce = ?, access_count = access_count + 1 WHERE fact_id = ?",
            (new_stability, now, row["fact_id"]),
        )
        updated = connection.execute("SELECT * FROM facts WHERE fact_id = ?", (row["fact_id"],)).fetchone()
        assert updated is not None
        results.append(fact_to_dict(updated))
    connection.commit()
    return sort_facts_chronologically(results)


__all__ = [
    "DEFAULT_PARAMS",
    "RecallParams",
    "chronological_key",
    "distance_to_similarity",
    "fact_to_dict",
    "query_by_subject",
    "recall",
    "sort_facts_chronologically",
]
