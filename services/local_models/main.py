"""本地小模型推理服务入口：``python -m services.local_models.main``。

单进程常驻 FastAPI（默认 127.0.0.1:18791），统一托管：
- BAAI/bge-m3 语义向量（1024 维，CUDA FP16）
- faster-whisper large-v3-turbo 语音转写（CUDA FP16 + VAD）
- Qwen2.5-VL（经本地 Ollama 调用）识图：概览模式与追问模式

三个模型共用一把 ``asyncio.Semaphore`` 控制 GPU 并发，避免突发请求撑爆 16GB 显存。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator

from .asr_engine import ASREngine, ASREngineError, AudioDecodeError
from .embedding_engine import EMBEDDING_DIMENSION, MODEL_VERSION, EmbeddingEngine, EmbeddingEngineError
from .vision_engine import VisionEngine, VisionServiceError


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue


LOGGER = logging.getLogger("local_models.main")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18791
DEFAULT_ASR_MODEL = "runtime_data/models/faster-whisper-large-v3-turbo"
MAX_AUDIO_BYTES = 64 * 1024 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_EMBEDDING_BATCH = 64


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass
class EmbeddingSettings:
    path: str = "BAAI/bge-m3"
    version: str = MODEL_VERSION
    dimension: int = EMBEDDING_DIMENSION
    device: str = "cuda"
    dtype: str = "float16"
    batch_size: int = 8
    max_seq_length: int = 1024


@dataclass
class ASRSettings:
    path: str = DEFAULT_ASR_MODEL
    device: str = "cuda"
    compute_type: str = "float16"
    beam_size: int = 5
    language: str | None = None


@dataclass
class VisionSettings:
    enabled: bool = True
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5vl:7b"
    timeout_sec: float = 120.0
    max_retries: int = 2
    keep_alive: str = "5m"


@dataclass
class ServiceSettings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    max_concurrency: int = 2
    embedding: EmbeddingSettings = field(default_factory=EmbeddingSettings)
    asr: ASRSettings = field(default_factory=ASRSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _resolve_path(value: str, root: Path) -> str:
    """模型目录若配置为相对路径，按工程根目录解析为绝对路径；HF 模型名原样保留。"""

    if not value or value.startswith(("http://", "https://")):
        return value
    candidate = Path(value)
    if candidate.is_absolute():
        return str(candidate)
    resolved = (root / candidate).resolve()
    if resolved.exists():
        return str(resolved)
    return value


def _read_section(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    import yaml

    with open(config_path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件顶层必须是映射: {config_path}")
    section = data.get("local_models", {})
    if not isinstance(section, dict):
        raise RuntimeError("config/system.yaml 的 local_models 节点必须是映射")
    return section


def load_settings(config_path: Path | None = None) -> ServiceSettings:
    root = project_root()
    path = config_path or (root / "config" / "system.yaml")
    section = _read_section(path)
    models = section.get("models", {})
    if not isinstance(models, dict):
        raise RuntimeError("local_models.models 必须是映射")
    embedding = models.get("embedding", {})
    asr = models.get("asr", {})
    vision = models.get("vision", {})
    for name, node in (("embedding", embedding), ("asr", asr), ("vision", vision)):
        if not isinstance(node, dict):
            raise RuntimeError(f"local_models.models.{name} 必须是映射")

    settings = ServiceSettings(
        host=str(section.get("host", DEFAULT_HOST)),
        port=int(section.get("port", DEFAULT_PORT)),
        max_concurrency=int(section.get("max_concurrency", 2)),
    )
    settings.embedding = EmbeddingSettings(
        path=_resolve_path(str(embedding.get("path", "BAAI/bge-m3")), root),
        version=str(embedding.get("version", MODEL_VERSION)),
        dimension=int(embedding.get("dimension", EMBEDDING_DIMENSION)),
        device=str(embedding.get("device", "cuda")),
        dtype=str(embedding.get("dtype", "float16")),
        batch_size=int(embedding.get("batch_size", 8)),
        max_seq_length=int(embedding.get("max_seq_length", 1024)),
    )
    settings.asr = ASRSettings(
        path=_resolve_path(str(asr.get("path", DEFAULT_ASR_MODEL)), root),
        device=str(asr.get("device", "cuda")),
        compute_type=str(asr.get("compute_type", "float16")),
        beam_size=int(asr.get("beam_size", 5)),
        language=asr.get("language") or None,
    )
    settings.vision = VisionSettings(
        enabled=bool(vision.get("enabled", True)),
        base_url=str(vision.get("base_url", "http://127.0.0.1:11434")),
        model=str(vision.get("model", "qwen2.5vl:7b")),
        timeout_sec=float(vision.get("timeout_sec", 120.0)),
        max_retries=int(vision.get("max_retries", 2)),
        keep_alive=str(vision.get("keep_alive", "5m")),
    )
    if settings.max_concurrency <= 0:
        raise RuntimeError("local_models.max_concurrency 必须为正整数")
    return settings


# ---------------------------------------------------------------------------
# 请求/响应模型
# ---------------------------------------------------------------------------


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    texts: list[str]
    normalize: bool = True

    @field_validator("texts")
    @classmethod
    def _check_texts(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("texts 不能为空")
        if len(value) > MAX_EMBEDDING_BATCH:
            raise ValueError(f"texts 单批最多 {MAX_EMBEDDING_BATCH} 条")
        for index, text in enumerate(value):
            if not isinstance(text, str) or text.strip() == "":
                raise ValueError(f"texts[{index}] 必须是非空字符串")
        return value


class EmbeddingResponse(BaseModel):
    model_version: str
    embeddings: list[list[float]]


class TranscribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_b64: str
    format: str = "wav"

    @field_validator("audio_b64")
    @classmethod
    def _check_audio(cls, value: str) -> str:
        if not isinstance(value, str) or value == "":
            raise ValueError("audio_b64 不能为空")
        return value


class TranscribeResponse(BaseModel):
    text: str
    language: str


class VisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_b64: str
    ask: str | None = None

    @field_validator("image_b64")
    @classmethod
    def _check_image(cls, value: str) -> str:
        if not isinstance(value, str) or value == "":
            raise ValueError("image_b64 不能为空")
        return value


class HealthResponse(BaseModel):
    status: str
    models: dict[str, str]
    vram_allocated_mb: float


# ---------------------------------------------------------------------------
# 运行时
# ---------------------------------------------------------------------------


def _decode_base64(value: str, *, max_bytes: int, label: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{label} 不是合法的 base64") from exc
    if not raw:
        raise HTTPException(status_code=400, detail=f"{label} 解码后为空")
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413, detail=f"{label} 超过大小上限 {max_bytes} 字节")
    return raw


class Runtime:
    def __init__(self, settings: ServiceSettings) -> None:
        self.settings = settings
        self.embedding = EmbeddingEngine(
            settings.embedding.path,
            version=settings.embedding.version,
            dimension=settings.embedding.dimension,
            device=settings.embedding.device,
            dtype=settings.embedding.dtype,
            batch_size=settings.embedding.batch_size,
            max_seq_length=settings.embedding.max_seq_length,
        )
        self.asr = ASREngine(
            settings.asr.path,
            device=settings.asr.device,
            compute_type=settings.asr.compute_type,
            beam_size=settings.asr.beam_size,
            language=settings.asr.language,
        )
        self.vision = (
            VisionEngine(
                base_url=settings.vision.base_url,
                model=settings.vision.model,
                timeout=settings.vision.timeout_sec,
                max_retries=settings.vision.max_retries,
                keep_alive=settings.vision.keep_alive,
            )
            if settings.vision.enabled
            else None
        )
        self.semaphore = asyncio.Semaphore(settings.max_concurrency)

    async def startup(self) -> None:
        try:
            await asyncio.to_thread(self.embedding.load)
            await asyncio.to_thread(self.asr.load)
            if self.vision is not None:
                await self.vision.ensure_model_available()
        except Exception:
            await self.shutdown()
            raise

    async def shutdown(self) -> None:
        self.embedding.close()
        self.asr.close()
        if self.vision is not None:
            await self.vision.aclose()

    def vram_allocated_mb(self) -> float:
        return round(self.embedding.vram_allocated_mb, 1)


# ---------------------------------------------------------------------------
# FastAPI 应用
# ---------------------------------------------------------------------------


def create_app(settings: ServiceSettings | None = None) -> FastAPI:
    service_settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = Runtime(service_settings)
        app.state.runtime = runtime
        await runtime.startup()
        LOGGER.info(
            "本地小模型服务就绪: embedding=%s asr=%s vision=%s",
            service_settings.embedding.version,
            service_settings.asr.path,
            service_settings.vision.model if service_settings.vision.enabled else "disabled",
        )
        try:
            yield
        finally:
            await runtime.shutdown()

    app = FastAPI(
        title="通用人格机器人 - 本地小模型服务",
        version="1.0.0",
        lifespan=lifespan,
    )

    def runtime_of(app_: FastAPI) -> Runtime:
        runtime = getattr(app_.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="本地小模型服务尚未就绪")
        return runtime

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        runtime = runtime_of(app)
        ready = runtime.embedding.is_loaded and runtime.asr.is_loaded
        if runtime.vision is not None:
            try:
                vision_ready = await runtime.vision.ensure_model_available(timeout=3.0)
                ready = ready and bool(vision_ready.get("available"))
            except VisionServiceError:
                vision_ready = {"available": False}
                ready = False
        return HealthResponse(
            status="ok" if ready else "degraded",
            models={
                "embedding": service_settings.embedding.version,
                "asr": "faster-whisper-large-v3-turbo",
                "vlm": service_settings.vision.model if service_settings.vision.enabled else "disabled",
            },
            vram_allocated_mb=runtime.vram_allocated_mb(),
        )

    @app.post("/v1/embeddings", response_model=EmbeddingResponse)
    async def embeddings(request: EmbeddingRequest) -> EmbeddingResponse:
        runtime = runtime_of(app)
        async with runtime.semaphore:
            try:
                vectors = await asyncio.to_thread(runtime.embedding.encode, request.texts, normalize=request.normalize)
            except EmbeddingEngineError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
        return EmbeddingResponse(model_version=service_settings.embedding.version, embeddings=vectors)

    @app.post("/v1/audio/transcribe", response_model=TranscribeResponse)
    async def transcribe(request: TranscribeRequest) -> TranscribeResponse:
        runtime = runtime_of(app)
        audio = _decode_base64(request.audio_b64, max_bytes=MAX_AUDIO_BYTES, label="audio_b64")
        async with runtime.semaphore:
            try:
                text, language = await asyncio.to_thread(runtime.asr.transcribe, audio)
            except AudioDecodeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except ASREngineError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
        return TranscribeResponse(text=text, language=language)

    @app.post("/v1/vision/recognize")
    async def recognize(request: VisionRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.vision is None:
            raise HTTPException(status_code=503, detail="本地识图服务已关闭")
        image = _decode_base64(request.image_b64, max_bytes=MAX_IMAGE_BYTES, label="image_b64")
        # 重新编码为规范 base64，避免客户端 URL-safe/换行变体影响 Ollama。
        canonical_b64 = base64.b64encode(image).decode("ascii")
        async with runtime.semaphore:
            try:
                return await runtime.vision.understand(canonical_b64, request.ask)
            except VisionServiceError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.exception_handler(httpx.HTTPError)
    async def _http_error_handler(_request, exc: httpx.HTTPError):  # type: ignore[no-untyped-def]
        return _json_error(502, f"本地模型服务请求失败: {type(exc).__name__}")

    return app


def _json_error(status_code: int, detail: str):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=status_code, content={"detail": detail})


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local_models", description="通用人格机器人本地小模型服务")
    parser.add_argument("--host", default=None, help="监听地址（默认取配置，仅允许 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认取配置）")
    parser.add_argument("--config", default=None, help="system.yaml 路径")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_stdio()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    try:
        settings = load_settings(Path(args.config) if args.config else None)
    except (RuntimeError, OSError, ValueError) as exc:
        LOGGER.error("读取配置失败: %s", exc)
        return 2
    host = args.host or settings.host
    port = args.port or settings.port
    if host not in ("127.0.0.1", "localhost"):
        LOGGER.error("本地小模型服务只允许监听环回地址，拒绝 host=%s", host)
        return 2

    import uvicorn

    uvicorn.run(create_app(settings), host=host, port=port, log_level=args.log_level.lower())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
