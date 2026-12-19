"""本机音频播放：消费 voice.synthesize 返回的 ``audio_ref``。

优先使用 Windows 自带能力播放 WAV（``winsound`` 异步播放）与默认播放器
（``os.startfile``）；其它平台尝试常见命令行播放器。任何失败都会抛出
带明确原因的 :class:`AudioPlaybackError`，不静默吞掉。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

LOGGER = logging.getLogger("desktop_pet.audio")


class AudioPlaybackError(RuntimeError):
    """音频引用非法、文件不存在或本机没有可用播放器。"""


def resolve_audio_path(audio_ref: Any, root: Path) -> Path:
    if not isinstance(audio_ref, Mapping):
        raise AudioPlaybackError("audio_ref 必须是对象，例如 {'type': 'path', 'ref': 'runtime_data/tts/a.wav'}")
    ref_type = str(audio_ref.get("type") or "path").strip().lower()
    ref_value = audio_ref.get("ref")
    if ref_value is None:
        ref_value = audio_ref.get("path") or audio_ref.get("file")
    if not isinstance(ref_value, str) or not ref_value.strip():
        raise AudioPlaybackError("audio_ref 缺少 ref 文件路径")
    if ref_type not in ("path", "file", "local"):
        raise AudioPlaybackError(f"暂不支持的 audio_ref.type={ref_type!r}，请使用 type='path' 指向本机音频文件")
    path = Path(ref_value.strip()).expanduser()
    if not path.is_absolute():
        path = root / path
    try:
        path = path.resolve()
    except OSError as exc:
        raise AudioPlaybackError(f"无法解析音频路径 {ref_value!r}: {exc}") from exc
    if not path.is_file():
        raise AudioPlaybackError(f"audio_ref 指向的音频文件不存在: {path}")
    if path.stat().st_size <= 0:
        raise AudioPlaybackError(f"audio_ref 指向的音频文件为空: {path}")
    return path


class LocalAudioPlayer:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def resolve(self, audio_ref: Any) -> Path:
        return resolve_audio_path(audio_ref, self.root)

    async def play(self, audio_ref: Any) -> Path:
        path = self.resolve(audio_ref)
        await asyncio.to_thread(self._play_sync, path)
        return path

    async def play_resolved(self, path: Path) -> Path:
        await asyncio.to_thread(self._play_sync, Path(path))
        return Path(path)

    def _play_sync(self, path: Path) -> None:
        if not path.is_file():
            raise AudioPlaybackError(f"音频文件不存在: {path}")
        if sys.platform == "win32" or os.name == "nt":
            self._play_windows(path)
            return
        self._play_posix(path)

    @staticmethod
    def _play_windows(path: Path) -> None:
        errors: list[str] = []
        if LocalAudioPlayer._looks_like_wav(path):
            try:
                import winsound

                winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
                return
            except Exception as exc:  # noqa: BLE001 - winsound 可能因格式/设备失败，继续尝试默认播放器
                errors.append(f"winsound: {type(exc).__name__}: {exc}")
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            try:
                startfile(str(path))
                return
            except OSError as exc:
                errors.append(f"默认播放器: {exc}")
        raise AudioPlaybackError(
            f"无法用本机 Windows 播放器播放音频 {path}: {'; '.join(errors) or '没有可用播放方式'}"
        )

    @staticmethod
    def _looks_like_wav(path: Path) -> bool:
        if path.suffix.lower() == ".wav":
            return True
        try:
            with path.open("rb") as handle:
                header = handle.read(12)
        except OSError:
            return False
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"

    @staticmethod
    def _play_posix(path: Path) -> None:
        candidates: list[tuple[str, list[str]]] = [
            ("ffplay", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)]),
            ("mpv", ["mpv", "--no-video", "--really-quiet", str(path)]),
            ("afplay", ["afplay", str(path)]),
            ("paplay", ["paplay", str(path)]),
            ("aplay", ["aplay", "-q", str(path)]),
        ]
        for executable, command in candidates:
            resolved = shutil.which(executable)
            if not resolved:
                continue
            try:
                subprocess.Popen(  # noqa: S603 - 命令与参数均为固定白名单
                    [resolved, *command[1:]],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return
            except OSError as exc:
                LOGGER.debug("音频播放器 %s 启动失败: %s", executable, exc)
        raise AudioPlaybackError(f"本机没有可用音频播放器播放: {path}（可安装 ffplay/mpv/aplay 等）")


__all__ = ["AudioPlaybackError", "LocalAudioPlayer", "resolve_audio_path"]
