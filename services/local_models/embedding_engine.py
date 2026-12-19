"""BAAI/bge-m3 语义向量引擎（1024 维，L2 归一化）。

只负责模型加载与编码，不含任何 HTTP/进程逻辑；由 ``main.py`` 在 FastAPI 生命周期内
调用 ``load()`` 一次，之后 ``encode()`` 可被并发调用（调用方用信号量限制并发度）。
"""

from __future__ import annotations

import logging
import math
from typing import Sequence

LOGGER = logging.getLogger("local_models.embedding")

EMBEDDING_DIMENSION = 1024
MODEL_VERSION = "bge-m3-v1"


class EmbeddingEngineError(RuntimeError):
    """向量引擎加载或推理失败。"""


class EmbeddingEngine:
    def __init__(
        self,
        model_path: str,
        *,
        version: str = MODEL_VERSION,
        dimension: int = EMBEDDING_DIMENSION,
        device: str = "cuda",
        dtype: str = "float16",
        batch_size: int = 8,
        max_seq_length: int = 1024,
    ) -> None:
        if dimension <= 0:
            raise ValueError("dimension 必须为正整数")
        self.model_path = model_path
        self.version = version
        self.dimension = dimension
        self.device = device
        self.dtype = dtype
        self.batch_size = batch_size
        self.max_seq_length = max_seq_length
        self._model: object | None = None
        self._torch: object | None = None

    # ------------------------------------------------------------------

    def load(self) -> None:
        """把 bge-m3 加载到指定设备（默认 CUDA FP16）。"""

        if self._model is not None:
            return
        try:
            import torch
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确安装提示
            raise EmbeddingEngineError(f"缺少 sentence-transformers/torch 依赖: {exc}") from exc

        if self.device.startswith("cuda"):
            if not torch.cuda.is_available():
                raise EmbeddingEngineError("配置要求 CUDA，但 torch.cuda.is_available() 为 False，拒绝降级到 CPU")
            torch.cuda.set_device(0)

        torch_dtype = None
        if self.dtype == "float16":
            torch_dtype = torch.float16
        elif self.dtype == "bfloat16":
            torch_dtype = torch.bfloat16
        elif self.dtype != "float32":
            raise EmbeddingEngineError(f"不支持的 dtype: {self.dtype}")

        kwargs: dict[str, object] = {}
        if torch_dtype is not None:
            kwargs["torch_dtype"] = torch_dtype
        LOGGER.info("加载 bge-m3: path=%s device=%s dtype=%s", self.model_path, self.device, self.dtype)
        try:
            model = SentenceTransformer(
                self.model_path,
                device=self.device,
                model_kwargs=kwargs,
                local_files_only=True,
            )
            model.max_seq_length = self.max_seq_length
            model.eval()
        except Exception as exc:  # noqa: BLE001 - 加载失败必须带原始原因抛出
            raise EmbeddingEngineError(f"bge-m3 加载失败: {type(exc).__name__}: {exc}") from exc

        self._model = model
        self._torch = torch
        LOGGER.info(
            "bge-m3 加载完成，已分配显存 %.1f MB",
            torch.cuda.memory_allocated() / (1024 * 1024) if torch.cuda.is_available() else 0.0,
        )

    # ------------------------------------------------------------------

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def vram_allocated_mb(self) -> float:
        torch = self._torch
        if torch is None or not torch.cuda.is_available():
            return 0.0
        return float(torch.cuda.memory_allocated() / (1024 * 1024))

    # ------------------------------------------------------------------

    def encode(self, texts: Sequence[str], *, normalize: bool = True) -> list[list[float]]:
        """批量编码。返回的向量顺序与输入严格一致，维度固定 1024。"""

        model = self._model
        if model is None:
            raise EmbeddingEngineError("bge-m3 尚未加载")
        batch = list(texts)
        if not batch:
            return []
        for index, text in enumerate(batch):
            if not isinstance(text, str) or text == "":
                raise EmbeddingEngineError(f"texts[{index}] 必须是非空字符串")
        try:
            vectors = model.encode(
                batch,
                batch_size=self.batch_size,
                normalize_embeddings=normalize,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingEngineError(f"bge-m3 编码失败: {type(exc).__name__}: {exc}") from exc

        if getattr(vectors, "shape", None) is None or len(vectors.shape) != 2:
            raise EmbeddingEngineError("bge-m3 返回的向量矩阵维度非法")
        vectors = vectors.astype("float32")
        if vectors.shape[0] != len(batch) or vectors.shape[1] != self.dimension:
            raise EmbeddingEngineError(
                f"bge-m3 返回维度非法: 期望 ({len(batch)}, {self.dimension})，实际 {tuple(vectors.shape)}"
            )
        result: list[list[float]] = []
        for row_index, row in enumerate(vectors):
            values = [float(value) for value in row]
            for value in values:
                if not math.isfinite(value):
                    raise EmbeddingEngineError(f"第 {row_index} 条向量含非有限数值")
            if normalize:
                norm = math.sqrt(sum(value * value for value in values))
                if abs(norm - 1.0) > 1e-3:
                    raise EmbeddingEngineError(f"第 {row_index} 条向量未归一化，范数={norm:.6f}")
            result.append(values)
        return result

    def close(self) -> None:
        if self._model is None:
            return
        self._model = None
        torch = self._torch
        self._torch = None
        if torch is not None and torch.cuda.is_available():
            torch.cuda.empty_cache()


__all__ = ["EMBEDDING_DIMENSION", "MODEL_VERSION", "EmbeddingEngine", "EmbeddingEngineError"]
