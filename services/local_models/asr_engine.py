"""faster-whisper large-v3-turbo 语音转写引擎（CUDA float16 + VAD）。

输入是任意容器格式的音频字节（QQ 常见 silk/amr/mp3/wav/ogg），先用 PyAV 解码并重采样为
16kHz 单声道 float32，再交给 faster-whisper；返回拼接后的文本与识别语言。
"""

from __future__ import annotations

import io
import logging
import threading

import numpy as np

LOGGER = logging.getLogger("local_models.asr")

TARGET_SAMPLE_RATE = 16000


class ASREngineError(RuntimeError):
    """语音引擎加载、解码或推理失败。"""


class AudioDecodeError(ASREngineError):
    """音频字节无法解码。"""


def decode_audio_bytes(data: bytes) -> np.ndarray:
    """把任意音视频容器字节解码为 16kHz 单声道 float32 PCM。"""

    if not data:
        raise AudioDecodeError("音频内容为空")
    try:
        import av
    except ImportError as exc:  # pragma: no cover
        raise ASREngineError(f"缺少 PyAV 依赖，无法解码音频: {exc}") from exc

    try:
        container = av.open(io.BytesIO(data), mode="r")
    except Exception as exc:  # noqa: BLE001 - av 抛出的 FFmpeg 异常类型不稳定
        raise AudioDecodeError(f"音频容器无法解析: {type(exc).__name__}: {exc}") from exc

    chunks: list[np.ndarray] = []
    with container:
        if not container.streams.audio:
            raise AudioDecodeError("音频文件中没有音频流")
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=TARGET_SAMPLE_RATE)
        try:
            for frame in container.decode(stream):
                for output in resampler.resample(frame):
                    chunks.append(output.to_ndarray())
            for output in resampler.resample(None):
                chunks.append(output.to_ndarray())
        except Exception as exc:  # noqa: BLE001
            raise AudioDecodeError(f"音频解码失败: {type(exc).__name__}: {exc}") from exc

    if not chunks:
        raise AudioDecodeError("音频解码后没有任何采样数据")
    flat = np.concatenate([chunk.reshape(-1) for chunk in chunks]).astype(np.float32, copy=False)
    if flat.size == 0:
        raise AudioDecodeError("音频解码后采样数为 0")
    if not np.isfinite(flat).all():
        raise AudioDecodeError("音频采样包含 NaN/Inf")
    return flat


class ASREngine:
    def __init__(
        self,
        model_path: str,
        *,
        device: str = "cuda",
        compute_type: str = "float16",
        beam_size: int = 5,
        language: str | None = None,
        vad_filter: bool = True,
    ) -> None:
        self.model_path = model_path
        self.device = device
        self.compute_type = compute_type
        self.beam_size = beam_size
        self.language = language
        self.vad_filter = vad_filter
        self._model: object | None = None
        self._lock = threading.Lock()

    def load(self) -> None:
        if self._model is not None:
            return
        try:
            import ctranslate2
            import torch
            from faster_whisper import WhisperModel
        except ImportError as exc:  # pragma: no cover
            raise ASREngineError(f"缺少 faster-whisper/torch 依赖: {exc}") from exc

        if self.device.startswith("cuda"):
            if not torch.cuda.is_available():
                raise ASREngineError("配置要求 CUDA，但 torch.cuda.is_available() 为 False，拒绝降级到 CPU")
            cuda_devices = int(ctranslate2.get_cuda_device_count())
            if cuda_devices <= 0:
                raise ASREngineError("ctranslate2 未检测到可用 CUDA 设备，拒绝降级到 CPU")

        LOGGER.info(
            "加载 faster-whisper: path=%s device=%s compute_type=%s",
            self.model_path,
            self.device,
            self.compute_type,
        )
        try:
            self._model = WhisperModel(
                self.model_path,
                device=self.device,
                compute_type=self.compute_type,
                local_files_only=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise ASREngineError(f"faster-whisper 加载失败: {type(exc).__name__}: {exc}") from exc
        LOGGER.info("faster-whisper 加载完成")

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def transcribe(self, audio_bytes: bytes) -> tuple[str, str]:
        """返回 ``(text, language)``；文本按段落顺序拼接。"""

        model = self._model
        if model is None:
            raise ASREngineError("faster-whisper 尚未加载")
        audio = decode_audio_bytes(audio_bytes)
        # CTranslate2 同一个模型实例不适合并发调用，进程内串行化；GPU 并发由外层信号量控制。
        with self._lock:
            try:
                segments, info = model.transcribe(
                    audio,
                    language=self.language,
                    beam_size=self.beam_size,
                    vad_filter=self.vad_filter,
                    condition_on_previous_text=False,
                )
                texts = [segment.text for segment in segments]
            except Exception as exc:  # noqa: BLE001
                raise ASREngineError(f"语音转写失败: {type(exc).__name__}: {exc}") from exc
        text = "".join(texts).strip()
        language = str(getattr(info, "language", "") or "")
        return text, language

    def close(self) -> None:
        self._model = None


__all__ = ["ASREngine", "ASREngineError", "AudioDecodeError", "TARGET_SAMPLE_RATE", "decode_audio_bytes"]
