"""本地小模型服务（127.0.0.1:18791）的语义向量客户端。

统一封装 bge-m3 的 1024 维向量调用：请求重试、维度校验、L2 归一化与错误分类。
本模块不做任何模型加载，只是 HTTP 客户端，不依赖 GPU 环境。
"""

from __future__ import annotations

import asyncio
import math
from typing import Any, Sequence

import httpx

EMBEDDING_DIMENSION = 1024
DEFAULT_BASE_URL = "http://127.0.0.1:18791"


class EmbeddingServiceError(RuntimeError):
    """本地向量服务不可用或返回了非法向量。"""


def _normalize_vector(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if not math.isfinite(norm) or norm <= 0.0:
        raise EmbeddingServiceError("向量范数非法（为零或非有限值），无法归一化")
    return [float(value) / norm for value in vector]


class EmbeddingClient:
    """bge-m3 向量客户端（异步、可复用、支持指数退避重试）。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 60.0,
        dimension: int = EMBEDDING_DIMENSION,
        max_retries: int = 3,
        retry_backoff_sec: Sequence[float] = (1.0, 2.0, 4.0),
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if dimension <= 0:
            raise ValueError("dimension 必须为正整数")
        self.base_url = base_url.rstrip("/")
        self.dimension = dimension
        self.max_retries = max(1, int(max_retries))
        self._retry_backoff = tuple(retry_backoff_sec) or (1.0,)
        self._timeout = timeout
        self._client = http_client
        self._owns_client = http_client is None
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        async with self._lock:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout))
                self._owns_client = True
            return self._client

    async def aclose(self) -> None:
        async with self._lock:
            if self._client is not None and self._owns_client:
                await self._client.aclose()
                self._client = None

    async def __aenter__(self) -> "EmbeddingClient":
        await self._get_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def _backoff(self, attempt: int) -> float:
        index = min(attempt, len(self._retry_backoff) - 1)
        return float(self._retry_backoff[index])

    async def embed(self, texts: Sequence[str], *, normalize: bool = True) -> list[list[float]]:
        """把一批文本编码为 1024 维向量。返回顺序与输入严格一致。"""

        if isinstance(texts, (str, bytes)):
            raise TypeError("texts 必须是字符串序列，不能直接传字符串")
        batch = list(texts)
        if not batch:
            return []
        for index, text in enumerate(batch):
            if not isinstance(text, str) or text == "":
                raise ValueError(f"texts[{index}] 必须是非空字符串")

        client = await self._get_client()
        body = {"texts": batch, "normalize": normalize}
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                response = await client.post(f"{self.base_url}/v1/embeddings", json=body)
            except httpx.HTTPError as exc:
                last_error = EmbeddingServiceError(f"向量服务请求失败: {exc}")
            else:
                if response.status_code >= 500:
                    last_error = EmbeddingServiceError(f"向量服务 {response.status_code}: {response.text[:300]}")
                elif response.status_code >= 400:
                    raise EmbeddingServiceError(f"向量服务拒绝请求 {response.status_code}: {response.text[:300]}")
                else:
                    return self._parse_embeddings(response.json(), expected=len(batch), normalize=normalize)
            if attempt < self.max_retries - 1:
                await asyncio.sleep(self._backoff(attempt))
        raise last_error or EmbeddingServiceError("向量服务调用失败")

    def _parse_embeddings(self, data: Any, *, expected: int, normalize: bool) -> list[list[float]]:
        if not isinstance(data, dict):
            raise EmbeddingServiceError(f"向量服务返回结构非法: {type(data).__name__}")
        raw_embeddings = data.get("embeddings")
        if not isinstance(raw_embeddings, list) or len(raw_embeddings) != expected:
            raise EmbeddingServiceError(f"向量条数与请求不一致: 期望 {expected}，实际 {raw_embeddings!r}")
        results: list[list[float]] = []
        for index, vector in enumerate(raw_embeddings):
            if not isinstance(vector, list) or len(vector) != self.dimension:
                raise EmbeddingServiceError(f"第 {index} 条向量维度非法: 期望 {self.dimension}")
            floats: list[float] = []
            for value in vector:
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise EmbeddingServiceError(f"第 {index} 条向量含非数值元素: {value!r}")
                number = float(value)
                if not math.isfinite(number):
                    raise EmbeddingServiceError(f"第 {index} 条向量含非有限数值")
                floats.append(number)
            results.append(_normalize_vector(floats) if normalize else floats)
        return results

    async def embed_one(self, text: str, *, normalize: bool = True) -> list[float]:
        vectors = await self.embed([text], normalize=normalize)
        return vectors[0]

    async def health(self) -> dict[str, Any]:
        """读取本地小模型服务健康状态。"""

        client = await self._get_client()
        try:
            response = await client.get(f"{self.base_url}/health")
        except httpx.HTTPError as exc:
            raise EmbeddingServiceError(f"健康检查失败: {exc}") from exc
        if response.status_code != 200:
            raise EmbeddingServiceError(f"健康检查返回 {response.status_code}: {response.text[:300]}")
        data = response.json()
        if not isinstance(data, dict):
            raise EmbeddingServiceError("健康检查返回非 JSON 对象")
        return data


__all__ = ["DEFAULT_BASE_URL", "EMBEDDING_DIMENSION", "EmbeddingClient", "EmbeddingServiceError"]
