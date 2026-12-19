"""语音声学模块：说话合音、RVC 翻唱混音与按谱清唱的单一统一入口。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

from common.packet import action_ok

from .storage import VoiceStore, VoiceStoreError

LOGGER = logging.getLogger("voice_store.service")

PERSONA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$")
AUDIO_EXTENSIONS = {".wav", ".flac", ".mp3", ".m4a", ".ogg", ".opus", ".aac"}
EDGE_PROVIDERS = {"", "edge", "edge_tts", "generic", "cloud", "cloud_tts", "default"}
FEIYU_PROVIDERS = {"feiyu_voice", "feiyu"}
MAX_AUDIO_BYTES = 128 * 1024 * 1024


class VoiceSynthesizeError(VoiceStoreError):
    """语音合成或翻唱流程失败。"""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cache_key(persona_id: str, mode: str, fingerprint: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"persona_id": persona_id, "mode": mode, **fingerprint},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _sha256(canonical.encode("utf-8"))


def _wav_duration_ms(data: bytes) -> int:
    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            rate = handle.getframerate()
            if rate > 0:
                return max(1, int(round(handle.getnframes() / rate * 1000)))
    except (wave.Error, EOFError, OSError):
        pass
    return max(1, int(round(max(0, len(data) - 44) / (24000 * 2) * 1000)))


def expand_abc_repeats(text: str) -> str:
    """展开简单 ``|: ... :|`` 反复记号，写回明确演唱顺序。"""

    if not isinstance(text, str) or not text.strip():
        raise VoiceSynthesizeError("abc_notation 不能为空")
    output: list[str] = []
    for line in text.splitlines():
        if re.match(r"^[A-Za-z]:", line):
            output.append(line)
            continue
        expanded = line
        for _ in range(16):
            if "|:" not in expanded or ":|" not in expanded:
                break
            start = expanded.find("|:")
            end = expanded.find(":|", start + 2)
            if start < 0 or end <= start + 2:
                break
            prefix = expanded[:start]
            section = expanded[start + 2 : end]
            suffix = expanded[end + 2 :]
            expanded = f"{prefix}{section.strip()} {section.strip()}{suffix}"
        output.append(expanded.strip())
    return "\n".join(output)


def _load_persona_voice(config_dir: Path, persona_id: str) -> dict[str, Any]:
    if not persona_id or not PERSONA_ID_PATTERN.match(persona_id):
        raise VoiceSynthesizeError(f"persona_id 非法: {persona_id!r}")
    path = config_dir / f"{persona_id}.yaml"
    if not path.is_file():
        raise VoiceSynthesizeError(f"人格配置不存在: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise VoiceSynthesizeError(f"读取人格配置失败: {path}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("voice"), dict):
        raise VoiceSynthesizeError(f"人格 {persona_id} 未配置 voice 段: {path}")
    return data["voice"]


def _resolve_style(voice: dict[str, Any], emotion: str | None) -> str:
    mapping_raw = voice.get("emotion_style_map")
    mapping = (
        {str(key).strip().lower(): str(value).strip() for key, value in mapping_raw.items() if str(value).strip()}
        if isinstance(mapping_raw, dict)
        else {}
    )
    default_style = str(voice.get("default_style") or "").strip()
    if isinstance(emotion, str) and emotion.strip():
        key = emotion.strip().lower()
        if key in ("cute", "gentle"):
            return key
        if mapping.get(key):
            return mapping[key]
    if default_style:
        return default_style
    if mapping:
        return next(iter(mapping.values()))
    return "cute"


class VoiceStoreService:
    """单一动作 ``voice.synthesize`` 的三模式实现与确定性缓存。"""

    def __init__(
        self,
        client: Any,
        store: VoiceStore,
        *,
        root: Path,
        persona_config_dir: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 600.0,
        separator: Callable[[Path, Path, str], Any] | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.root = Path(root)
        self.persona_config_dir = Path(persona_config_dir) if persona_config_dir else self.root / "config" / "personas"
        # 语音服务位于本机回环，显式忽略系统代理，避免 NO_PROXY/代理配置把本地请求带偏。
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout), follow_redirects=True, trust_env=False
        )
        self._owns_http = http_client is None
        self._separator = separator

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # ------------------------------------------------------------------
    # 对外统一入口
    # ------------------------------------------------------------------

    async def synthesize(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise VoiceSynthesizeError("voice.synthesize 入参必须是对象")
        persona_id = str(payload.get("persona_id") or "")
        voice = _load_persona_voice(self.persona_config_dir, persona_id)
        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in ("speech", "cover", "svs"):
            raise VoiceSynthesizeError(f"不支持的 mode: {mode!r}")
        try:
            if mode == "speech":
                return await self._synthesize_speech(persona_id, voice, payload)
            if mode == "cover":
                return await self._synthesize_cover(persona_id, voice, payload)
            return await self._synthesize_svs(persona_id, voice, payload)
        except VoiceSynthesizeError as exc:
            # 成功路径不额外探测；只有服务返回能力未安装时，再查 capabilities 给出准确原因。
            if "Unavailable capability" in str(exc):
                await self._ensure_mode_available(voice, mode)
            raise

    # ------------------------------------------------------------------
    # 通用缓存、文件托管与音频工具
    # ------------------------------------------------------------------

    async def _file_is_valid(self, handle: str) -> bool:
        if not handle:
            return False
        try:
            result = await self.client.call_action("file", "file.info", {"handle": handle}, timeout=15.0)
        except Exception:  # noqa: BLE001
            return False
        return bool(isinstance(result, dict) and result.get("ok", False))

    async def _cache_hit(self, cache_key: str) -> dict[str, Any] | None:
        entry = self.store.get(cache_key)
        if not entry:
            return None
        handle = str(entry.get("file_handle") or "")
        if not await self._file_is_valid(handle):
            self.store.delete(cache_key)
            return None
        return {
            "audio_ref": {"type": "attachment", "ref": handle},
            "duration_ms": int(entry.get("duration_ms") or 0),
            "cached": True,
        }

    async def _cache_store(
        self,
        cache_key: str,
        persona_id: str,
        mode: str,
        handle: str,
        duration_ms: int,
    ) -> None:
        await asyncio.to_thread(
            self.store.put, cache_key, persona_id, mode, handle, max(0, int(duration_ms))
        )

    async def _register_audio(self, data: bytes, name: str) -> str:
        if len(data) > MAX_AUDIO_BYTES:
            raise VoiceSynthesizeError("音频超过大小上限")
        result = await self.client.call_action(
            "file",
            "file.store",
            {
                "content": base64.b64encode(data).decode("ascii"),
                "type": "audio",
                "name": name,
            },
            timeout=120.0,
        )
        handle = result.get("handle") if isinstance(result, dict) else None
        if not isinstance(handle, str) or not handle:
            raise VoiceSynthesizeError("文件模块未返回音频句柄")
        return handle

    @staticmethod
    def _duration_ms(audio: bytes, text: str = "") -> int:
        if audio[:4] == b"RIFF":
            return _wav_duration_ms(audio)
        return max(1, int(round(max(0, len(audio)) / 16000 * 1000)))

    async def _ffmpeg(self, args: list[str]) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
        except FileNotFoundError as exc:
            raise VoiceSynthesizeError("未找到 ffmpeg，无法处理音频") from exc
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-500:]
            raise VoiceSynthesizeError(f"ffmpeg 处理失败: {detail}")

    async def _to_wav(
        self,
        source: Path,
        output: Path,
        *,
        segment: list[float] | None = None,
    ) -> None:
        args: list[str] = ["-y"]
        if segment is not None:
            start, end = segment
            args += ["-ss", f"{float(start):.6f}", "-to", f"{float(end):.6f}"]
        args += ["-i", str(source), "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(output)]
        await self._ffmpeg(args)

    async def _download(self, url: str, *, timeout: float = 60.0) -> bytes:
        total = 0
        chunks: list[bytes] = []
        try:
            async with self._http.stream("GET", url, timeout=timeout) as response:
                if response.status_code >= 400:
                    raise VoiceSynthesizeError(f"下载音频失败，HTTP {response.status_code}")
                async for chunk in response.aiter_bytes(256 * 1024):
                    total += len(chunk)
                    if total > MAX_AUDIO_BYTES:
                        raise VoiceSynthesizeError("下载音频超过大小上限")
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise VoiceSynthesizeError(f"下载音频失败: {type(exc).__name__}: {exc}") from exc
        return b"".join(chunks)

    def _song_library_dir(self, voice: dict[str, Any]) -> Path:
        raw = str(voice.get("song_library_dir") or "runtime_data/songs")
        path = Path(raw)
        return path if path.is_absolute() else self.root / path

    async def _read_source_ref(self, ref: dict[str, Any]) -> tuple[bytes, str | None]:
        if not isinstance(ref, dict):
            raise VoiceSynthesizeError("source_audio_ref 必须是 {type, ref} 对象")
        ref_type = str(ref.get("type") or "")
        value = str(ref.get("ref") or "")
        if not value:
            raise VoiceSynthesizeError("source_audio_ref 缺少 ref")
        if ref_type == "attachment":
            info = await self.client.call_action("file", "file.info", {"handle": value}, timeout=15.0)
            if not isinstance(info, dict) or not info.get("ok", False):
                raise VoiceSynthesizeError(f"文件句柄不可用: {value}")
            if info.get("type") not in ("audio", "document"):
                raise VoiceSynthesizeError(f"source_audio_ref 必须是 audio，实际 {info.get('type')!r}")
            if info.get("type") == "document":
                suffix = Path(str(info.get("name") or "")).suffix.lower()
                if suffix not in AUDIO_EXTENSIONS:
                    raise VoiceSynthesizeError(
                        f"source_audio_ref 不是音频文件: {info.get('name')!r}"
                    )
            chunk = await self.client.call_action(
                "file", "file.read", {"handle": value}, timeout=60.0
            )
            content = chunk.get("content") if isinstance(chunk, dict) else None
            if not isinstance(content, str):
                raise VoiceSynthesizeError("文件模块未返回音频内容")
            payload = (
                base64.b64decode(content, validate=True)
                if chunk.get("type") == "base64"
                else content.encode("utf-8")
            )
            return payload, str(info.get("name") or "") or None
        if ref_type == "path":
            path = Path(value)
            if not path.is_absolute():
                path = self.root / path
            if not path.is_file():
                raise VoiceSynthesizeError(f"音源文件不存在: {path}")
            return await asyncio.to_thread(path.read_bytes), path.name
        if ref_type == "url":
            return await self._download(value, timeout=120.0), Path(value.split("?", 1)[0]).name or None
        raise VoiceSynthesizeError(f"不支持的 source_audio_ref.type: {ref_type!r}")

    async def _load_cover_source(
        self, voice: dict[str, Any], payload: dict[str, Any]
    ) -> tuple[bytes, str, str | None]:
        ref = payload.get("source_audio_ref")
        if ref is not None:
            data, source_name = await self._read_source_ref(ref)
            return data, source_name or "source_audio_ref", source_name
        song_name = str(payload.get("song_name") or "").strip()
        if not song_name:
            raise VoiceSynthesizeError("cover 需要 song_name 或 source_audio_ref")
        directory = self._song_library_dir(voice)
        if not directory.is_dir():
            raise VoiceSynthesizeError(f"曲库目录不存在: {directory}")
        candidates = [
            path
            for path in directory.rglob("*")
            if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
        ]
        exact = [path for path in candidates if path.stem.casefold() == song_name.casefold()]
        matches = exact or [path for path in candidates if song_name.casefold() in path.stem.casefold()]
        if not matches:
            raise VoiceSynthesizeError(f"曲库中没有找到音源: {song_name}")
        path = sorted(matches, key=lambda item: (len(item.stem), str(item)))[0]
        return await asyncio.to_thread(path.read_bytes), path.stem, path.name

    @staticmethod
    def _safe_song_name(name: str, data: bytes) -> str:
        raw = Path(str(name or "")).name.strip()
        raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw).strip(" .")
        stem = Path(raw).stem.strip(" .") or "song"
        suffix = Path(raw).suffix.lower()
        if suffix not in AUDIO_EXTENSIONS:
            if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
                suffix = ".wav"
            elif data.startswith(b"fLaC"):
                suffix = ".flac"
            elif data.startswith(b"OggS"):
                suffix = ".ogg"
            elif data.startswith(b"ID3") or data.startswith(b"\xff\xfb"):
                suffix = ".mp3"
            else:
                suffix = ".wav"
        return f"{stem[:180]}{suffix}"

    def _write_song_source(self, directory: Path, data: bytes, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        filename = self._safe_song_name(name, data)
        target = directory / filename
        if target.exists():
            try:
                if target.read_bytes() == data:
                    return target
            except OSError:
                pass
            stem = target.stem
            suffix = target.suffix
            for index in range(2, 1000):
                candidate = directory / f"{stem} ({index}){suffix}"
                if not candidate.exists():
                    target = candidate
                    break
        temporary = target.with_name(f".{target.name}.tmp")
        temporary.write_bytes(data)
        temporary.replace(target)
        return target

    async def _import_song_source(
        self, voice: dict[str, Any], data: bytes, name: str | None
    ) -> Path | None:
        if not name:
            return None
        try:
            path = await asyncio.to_thread(
                self._write_song_source, self._song_library_dir(voice), data, name
            )
        except Exception as exc:  # noqa: BLE001 - 入库失败不能影响本次成功翻唱
            LOGGER.warning("翻唱源音频入库失败 name=%r: %s", name, exc)
            return None
        LOGGER.info("翻唱源音频已入库: name=%r path=%s", name, path)
        return path

    # ------------------------------------------------------------------
    # feiyu_voice HTTP 协议
    # ------------------------------------------------------------------

    @staticmethod
    def _feiyu_endpoint(voice: dict[str, Any]) -> tuple[str, dict[str, str]]:
        base_url = str(voice.get("base_url") or voice.get("endpoint") or "").strip().rstrip("/")
        if not base_url:
            raise VoiceSynthesizeError("voice 配置缺少 base_url")
        api_key = str(voice.get("api_key") or "").strip()
        if not api_key:
            api_key_env = str(voice.get("api_key_env") or "FEIYU_VOICE_API_KEY")
            api_key = os.environ.get(api_key_env, "").strip()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        return base_url, headers

    @staticmethod
    def _voice_id(voice: dict[str, Any]) -> str:
        voice_id = str(voice.get("voice_id") or "").strip()
        if not voice_id:
            raise VoiceSynthesizeError("voice 配置缺少 voice_id")
        return voice_id

    async def _feiyu_submit(
        self,
        voice: dict[str, Any],
        path: str,
        body: dict[str, Any],
    ) -> str:
        base_url, headers = self._feiyu_endpoint(voice)
        try:
            response = await self._http.post(f"{base_url}{path}", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise VoiceSynthesizeError(f"feiyu_voice 请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code not in (200, 201, 202):
            raise VoiceSynthesizeError(
                f"feiyu_voice 提交任务失败，HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise VoiceSynthesizeError("feiyu_voice 提交任务返回非法 JSON") from exc
        job_id = data.get("job_id") or data.get("id") if isinstance(data, dict) else None
        if not isinstance(job_id, str) or not JOB_ID_PATTERN.match(job_id):
            raise VoiceSynthesizeError(f"feiyu_voice 返回非法 job_id: {job_id!r}")
        return job_id

    async def _feiyu_capabilities(self, voice: dict[str, Any]) -> dict[str, Any] | None:
        base_url, headers = self._feiyu_endpoint(voice)
        try:
            response = await self._http.get(
                f"{base_url}/v1/capabilities", headers=headers, timeout=10.0
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def _ensure_mode_available(self, voice: dict[str, Any], mode: str) -> None:
        """服务未安装的声学能力不要伪装可用；没有 capabilities 的旧服务则交给后续请求判断。"""

        capabilities = await self._feiyu_capabilities(voice)
        if capabilities is None:
            return
        voice_id = self._voice_id(voice)

        def entries(value: Any) -> list[dict[str, Any]]:
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            return [value] if isinstance(value, dict) else []

        if mode == "speech":
            tts = entries(capabilities.get("tts"))
            if tts and not any(
                bool(item.get("available", True))
                and str(item.get("voice") or "") == voice_id
                for item in tts
            ):
                raise VoiceSynthesizeError(f"feiyu_voice 未配置说话音色 {voice_id!r}（speech 不可用）")
            return
        rvc = entries(capabilities.get("rvc"))
        if not any(
            bool(item.get("available", True)) and str(item.get("voice") or "") == voice_id
            for item in rvc
        ):
            raise VoiceSynthesizeError(
                f"feiyu_voice 未配置 RVC 能力（{mode} 不可用）；请先在语音服务安装 FeiyuVoice-RVC"
            )
        if mode == "svs":
            singing = capabilities.get("singing")
            if not isinstance(singing, dict) or not bool(singing.get("available", False)):
                raise VoiceSynthesizeError(
                    "feiyu_voice 未配置 SVS/SoulX-Singer 能力（svs 唱歌不可用）；"
                    "请先安装 SoulX-Singer 权重与 RVC 环境"
                )

    async def _feiyu_wait(self, voice: dict[str, Any], job_id: str) -> bytes:
        base_url, headers = self._feiyu_endpoint(voice)
        try:
            poll_interval = max(0.05, float(voice.get("poll_interval_sec", 0.2)))
        except (TypeError, ValueError):
            poll_interval = 0.2
        try:
            timeout = max(1.0, float(voice.get("timeout_sec", 600.0)))
        except (TypeError, ValueError):
            timeout = 600.0
        deadline = time.monotonic() + timeout
        while True:
            try:
                response = await self._http.get(f"{base_url}/v1/jobs/{job_id}", headers=headers)
            except httpx.HTTPError as exc:
                raise VoiceSynthesizeError(f"feiyu_voice 查询任务失败: {type(exc).__name__}: {exc}") from exc
            if not 200 <= response.status_code < 300:
                raise VoiceSynthesizeError(
                    f"feiyu_voice 查询任务失败，HTTP {response.status_code}: {response.text[:300]}"
                )
            try:
                data = response.json()
            except ValueError as exc:
                raise VoiceSynthesizeError("feiyu_voice 任务状态返回非法 JSON") from exc
            status = str(data.get("status") or "").strip().lower() if isinstance(data, dict) else ""
            if not status:
                raise VoiceSynthesizeError("feiyu_voice 任务状态缺少 status")
            if status == "success":
                break
            if status in ("failed", "interrupted"):
                raise VoiceSynthesizeError(
                    f"feiyu_voice 任务失败: {data.get('error') or data.get('message') or status}"
                )
            if time.monotonic() >= deadline:
                raise VoiceSynthesizeError(f"feiyu_voice 任务超时（status={status}）")
            await asyncio.sleep(poll_interval)
        try:
            response = await self._http.get(f"{base_url}/v1/jobs/{job_id}/audio", headers=headers)
        except httpx.HTTPError as exc:
            raise VoiceSynthesizeError(f"feiyu_voice 下载音频失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            raise VoiceSynthesizeError(
                f"feiyu_voice 下载音频失败，HTTP {response.status_code}: {response.text[:300]}"
            )
        return response.content

    async def _feiyu_upload(self, voice: dict[str, Any], path: Path, *, filename: str | None = None) -> str:
        base_url, headers = self._feiyu_endpoint(voice)
        try:
            content = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise VoiceSynthesizeError(f"读取上传音频失败: {path}: {exc}") from exc
        try:
            response = await self._http.post(
                f"{base_url}/v1/assets",
                headers=headers,
                files={"file": (filename or path.name, content, "application/octet-stream")},
                data={"filename": filename or path.name},
            )
        except httpx.HTTPError as exc:
            raise VoiceSynthesizeError(f"上传音源失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code not in (200, 201):
            raise VoiceSynthesizeError(
                f"上传音源失败，HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise VoiceSynthesizeError("上传音源返回非法 JSON") from exc
        asset_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(asset_id, str) or not asset_id:
            raise VoiceSynthesizeError("上传音源未返回素材 ID")
        return asset_id

    # ------------------------------------------------------------------
    # mode == speech
    # ------------------------------------------------------------------

    async def _synthesize_speech(
        self,
        persona_id: str,
        voice: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise VoiceSynthesizeError("speech.text 不能为空")
        emotion = payload.get("emotion")
        if emotion is not None and not isinstance(emotion, str):
            raise VoiceSynthesizeError("speech.emotion 必须是字符串或 null")
        speed_raw = payload.get("speed", 1.0)
        if speed_raw is None:
            speed_raw = 1.0
        if isinstance(speed_raw, bool) or not isinstance(speed_raw, (int, float)):
            raise VoiceSynthesizeError("speech.speed 必须是正数")
        speed = float(speed_raw)
        if not math.isfinite(speed) or speed <= 0:
            raise VoiceSynthesizeError("speech.speed 必须是正数")

        provider = str(voice.get("provider") or "").strip().lower()
        style = _resolve_style(voice, emotion)
        key = _cache_key(
            persona_id,
            "speech",
            {
                "provider": provider,
                "voice_id": str(voice.get("voice_id") or ""),
                "text": text,
                "emotion": str(emotion or ""),
                "style": style,
                "speed": round(speed, 4),
            },
        )
        cached = await self._cache_hit(key)
        if cached is not None:
            return cached

        if provider in FEIYU_PROVIDERS:
            body = {"text": text, "voice": self._voice_id(voice), "style": style}
            job_id = await self._feiyu_submit(voice, "/v1/speech", body)
            audio = await self._feiyu_wait(voice, job_id)
            if len(audio) < 4 or audio[:4] != b"RIFF":
                raise VoiceSynthesizeError("feiyu_voice 返回的音频不是合法 WAV")
            temporary = Path(tempfile.mkdtemp(prefix="voice_speech_"))
            try:
                source = temporary / "speech.wav"
                await asyncio.to_thread(source.write_bytes, audio)
                if abs(speed - 1.0) > 1e-9:
                    adjusted = temporary / "speech_adjusted.wav"
                    rate = max(0.5, min(2.0, speed))
                    await self._ffmpeg(["-y", "-i", str(source), "-filter:a", f"atempo={rate:.6f}", str(adjusted)])
                    audio = await asyncio.to_thread(adjusted.read_bytes)
            finally:
                shutil.rmtree(temporary, ignore_errors=True)
        elif provider in EDGE_PROVIDERS:
            audio = await self._edge_speech(text, voice, speed)
        else:
            raise VoiceSynthesizeError(f"不支持的 voice.provider: {provider!r}")

        duration_ms = self._duration_ms(audio, text)
        suffix = ".wav" if audio[:4] == b"RIFF" else ".mp3"
        handle = await self._register_audio(audio, f"{persona_id}_speech_{uuid.uuid4().hex[:8]}{suffix}")
        await self._cache_store(key, persona_id, "speech", handle, duration_ms)
        return {
            "audio_ref": {"type": "attachment", "ref": handle},
            "duration_ms": duration_ms,
            "cached": False,
        }

    async def _edge_speech(self, text: str, voice: dict[str, Any], speed: float) -> bytes:
        try:
            import edge_tts
        except ImportError as exc:  # pragma: no cover
            raise VoiceSynthesizeError(f"edge TTS 依赖不可用: {exc}") from exc
        voice_id = str(voice.get("voice_id") or "zh-CN-XiaoyiNeural").strip()
        rate_percent = int(round((speed - 1.0) * 100))
        try:
            communicate = (
                edge_tts.Communicate(text, voice_id)
                if rate_percent == 0
                else edge_tts.Communicate(text, voice_id, rate=f"{rate_percent:+d}%")
            )
            audio = bytearray()
            async for chunk in communicate.stream():
                if chunk.get("type") == "audio":
                    audio.extend(chunk.get("data") or b"")
        except Exception as exc:  # noqa: BLE001
            raise VoiceSynthesizeError(f"edge TTS 合成失败: {type(exc).__name__}: {exc}") from exc
        if not audio:
            raise VoiceSynthesizeError("edge TTS 未返回音频")
        return bytes(audio)

    # ------------------------------------------------------------------
    # mode == cover
    # ------------------------------------------------------------------

    async def _synthesize_cover(
        self,
        persona_id: str,
        voice: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        provider = str(voice.get("provider") or "").strip().lower()
        if provider not in FEIYU_PROVIDERS:
            raise VoiceSynthesizeError("cover 模式当前只支持 feiyu_voice provider")
        source_audio, source_label, source_name = await self._load_cover_source(voice, payload)
        source_sha = _sha256(source_audio)
        segment = payload.get("segment_sec")
        segment_pair: list[float] | None = None
        if segment is not None:
            if (
                not isinstance(segment, list)
                or len(segment) != 2
                or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in segment)
            ):
                raise VoiceSynthesizeError("segment_sec 必须是 [start_sec, end_sec]")
            start, end = float(segment[0]), float(segment[1])
            if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
                raise VoiceSynthesizeError("segment_sec 起止时间非法")
            segment_pair = [start, end]
        pitch_raw = payload.get("pitch_shift")
        if pitch_raw is None:
            pitch_raw = (voice.get("rvc_config") or {}).get("pitch_shift", 0) if isinstance(voice.get("rvc_config"), dict) else 0
        if isinstance(pitch_raw, bool) or not isinstance(pitch_raw, int):
            raise VoiceSynthesizeError("pitch_shift 必须是整数")
        pitch_shift = int(pitch_raw)
        accompaniment_raw = payload.get("accompaniment", True)
        if not isinstance(accompaniment_raw, bool):
            raise VoiceSynthesizeError("accompaniment 必须是布尔值")
        accompaniment = bool(accompaniment_raw)
        key = _cache_key(
            persona_id,
            "cover",
            {
                "provider": provider,
                "voice_id": self._voice_id(voice),
                "source_sha256": source_sha,
                "segment_sec": segment_pair,
                "pitch_shift": pitch_shift,
                "accompaniment": accompaniment,
            },
        )
        cached = await self._cache_hit(key)
        if cached is not None:
            if payload.get("source_audio_ref") is not None:
                await self._import_song_source(voice, source_audio, source_name)
            return cached

        work = Path(tempfile.mkdtemp(prefix="voice_cover_"))
        try:
            source_path = work / f"source{self._audio_suffix(source_label)}"
            await asyncio.to_thread(source_path.write_bytes, source_audio)
            segment_wav = work / "segment.wav"
            await self._to_wav(source_path, segment_wav, segment=segment_pair)
            segment_bytes = await asyncio.to_thread(segment_wav.read_bytes)
            stem_key = _sha256(segment_bytes)
            stems_dir = self.root / "runtime_data" / "voice_store" / "stems" / stem_key
            vocal_path, inst_path = await self._ensure_stems(voice, segment_wav, stems_dir)
            converted = work / "persona_vocal.wav"
            audio_id = await self._feiyu_upload(voice, vocal_path, filename="vocal.wav")
            job_id = await self._feiyu_convert_submit(voice, audio_id, pitch_shift)
            converted.write_bytes(await self._feiyu_wait(voice, job_id))
            if accompaniment:
                final_path = work / "cover.wav"
                await self._mix_accompaniment(converted, inst_path, final_path, voice)
            else:
                final_path = converted
            audio = await asyncio.to_thread(final_path.read_bytes)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        duration_ms = _wav_duration_ms(audio)
        handle = await self._register_audio(audio, f"{persona_id}_cover_{uuid.uuid4().hex[:8]}.wav")
        await self._cache_store(key, persona_id, "cover", handle, duration_ms)
        if payload.get("source_audio_ref") is not None:
            await self._import_song_source(voice, source_audio, source_name)
        return {
            "audio_ref": {"type": "attachment", "ref": handle},
            "duration_ms": duration_ms,
            "cached": False,
        }

    @staticmethod
    def _audio_suffix(label: str) -> str:
        suffix = Path(label).suffix.lower()
        return suffix if suffix in AUDIO_EXTENSIONS else ".bin"

    async def _ensure_stems(self, voice: dict[str, Any], input_wav: Path, stems_dir: Path) -> tuple[Path, Path]:
        vocal_path = stems_dir / "vocal.wav"
        inst_path = stems_dir / "inst.wav"
        if vocal_path.is_file() and inst_path.is_file():
            return vocal_path, inst_path
        stems_dir.mkdir(parents=True, exist_ok=True)
        separator = self._separator or self._separate_stems
        result = await asyncio.to_thread(separator, input_wav, stems_dir, voice)
        if isinstance(result, tuple) and len(result) == 2:
            vocal_path, inst_path = Path(result[0]), Path(result[1])
        if not vocal_path.is_file() or not inst_path.is_file():
            raise VoiceSynthesizeError("MSST 人声/伴奏分离未产出 vocal.wav 与 inst.wav")
        return vocal_path, inst_path

    @staticmethod
    def _separate_stems(input_wav: Path, stems_dir: Path, voice: dict[str, Any]) -> tuple[Path, Path]:
        try:
            from audio_separator.separator import Separator
        except ImportError as exc:
            raise VoiceSynthesizeError(
                "cover 模式需要安装 audio-separator（MSST 人声/伴奏分离）"
            ) from exc
        model = str(voice.get("msst_model") or "UVR-MDX-NET-Inst_HQ_3.onnx")
        output_dir = stems_dir / "separated"
        output_dir.mkdir(parents=True, exist_ok=True)
        raw_model_dir = voice.get("msst_model_dir")
        model_dir = (
            Path(raw_model_dir)
            if raw_model_dir
            else stems_dir.parent / "models"
        )
        model_dir.mkdir(parents=True, exist_ok=True)
        separator = Separator(output_dir=str(output_dir), model_file_dir=str(model_dir))
        separator.load_model(model_filename=model)
        outputs = separator.separate(str(input_wav))
        files: list[Path] = []
        for item in outputs or []:
            candidate = Path(str(item))
            if not candidate.is_absolute():
                candidate = output_dir / candidate
            if candidate.is_file():
                files.append(candidate)
        if len(files) < 2:
            files = sorted(output_dir.glob("*.wav"))
        if len(files) < 2:
            raise VoiceSynthesizeError("MSST 分离结果不足两个音频文件")
        vocal = next(
            (
                path
                for path in files
                if "vocal" in path.stem.casefold() and "no_" not in path.stem.casefold()
            ),
            None,
        )
        inst = next(
            (
                path
                for path in files
                if any(token in path.stem.casefold() for token in ("instrumental", "inst", "accompaniment", "no_vocal"))
            ),
            None,
        )
        if vocal is None:
            vocal = files[0]
        if inst is None:
            inst = next((path for path in files if path != vocal), files[1])
        target_vocal = stems_dir / "vocal.wav"
        target_inst = stems_dir / "inst.wav"
        shutil.copyfile(vocal, target_vocal)
        shutil.copyfile(inst, target_inst)
        return target_vocal, target_inst

    async def _feiyu_convert_submit(self, voice: dict[str, Any], audio_id: str, pitch_shift: int) -> str:
        base_url, headers = self._feiyu_endpoint(voice)
        body = {"voice": self._voice_id(voice), "audio_id": audio_id, "pitch_shift": pitch_shift}
        try:
            response = await self._http.post(f"{base_url}/v1/voice-conversion", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise VoiceSynthesizeError(f"feiyu_voice 翻唱请求失败: {type(exc).__name__}: {exc}") from exc
        if response.status_code == 422:
            # 兼容尚未提供 pitch_shift 字段的旧版 feiyu_voice 服务；失败时明确报错。
            fallback = {"voice": self._voice_id(voice), "audio_id": audio_id}
            response = await self._http.post(
                f"{base_url}/v1/voice-conversion", json=fallback, headers=headers
            )
        if response.status_code not in (200, 201, 202):
            raise VoiceSynthesizeError(
                f"feiyu_voice 翻唱任务失败，HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise VoiceSynthesizeError("feiyu_voice 翻唱任务返回非法 JSON") from exc
        job_id = data.get("job_id") or data.get("id") if isinstance(data, dict) else None
        if not isinstance(job_id, str) or not JOB_ID_PATTERN.match(job_id):
            raise VoiceSynthesizeError(f"feiyu_voice 返回非法 job_id: {job_id!r}")
        return job_id

    async def _mix_accompaniment(
        self,
        vocal: Path,
        inst: Path,
        output: Path,
        voice: dict[str, Any],
    ) -> None:
        rvc_config = voice.get("rvc_config") if isinstance(voice.get("rvc_config"), dict) else {}
        gain = 1.5
        try:
            gain = float(rvc_config.get("vocal_gain_db", 1.5))
        except (TypeError, ValueError):
            pass
        filter_complex = (
            f"[0:a]volume={gain:g}dB[v];[1:a]aresample=40000[i];"
            "[v][i]amix=inputs=2:duration=first:dropout_transition=2"
        )
        await self._ffmpeg(
            [
                "-y",
                "-i",
                str(vocal),
                "-i",
                str(inst),
                "-filter_complex",
                filter_complex,
                str(output),
            ]
        )

    # ------------------------------------------------------------------
    # mode == svs
    # ------------------------------------------------------------------

    async def _synthesize_svs(
        self,
        persona_id: str,
        voice: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        provider = str(voice.get("provider") or "").strip().lower()
        if provider not in FEIYU_PROVIDERS:
            raise VoiceSynthesizeError("svs 模式当前只支持 feiyu_voice provider")
        abc_raw = payload.get("abc_notation")
        lyrics = payload.get("lyrics")
        if not isinstance(abc_raw, str) or not abc_raw.strip():
            raise VoiceSynthesizeError("svs.abc_notation 不能为空")
        if not isinstance(lyrics, str) or not lyrics.strip():
            raise VoiceSynthesizeError("svs.lyrics 不能为空")
        abc_notation = expand_abc_repeats(abc_raw)
        key = _cache_key(
            persona_id,
            "svs",
            {
                "provider": provider,
                "voice_id": self._voice_id(voice),
                "abc_sha256": _sha256(abc_notation.encode("utf-8")),
                "lyrics": lyrics,
            },
        )
        cached = await self._cache_hit(key)
        if cached is not None:
            return cached

        work = Path(tempfile.mkdtemp(prefix="voice_svs_"))
        try:
            score_path = work / "score.abc"
            await asyncio.to_thread(score_path.write_text, abc_notation, "utf-8")
            score_id = await self._feiyu_upload(voice, score_path, filename="score.abc")
            job_id = await self._feiyu_submit(
                voice,
                "/v1/singing",
                {"voice": self._voice_id(voice), "score_id": score_id, "lyrics": lyrics},
            )
            audio = await self._feiyu_wait(voice, job_id)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        duration_ms = _wav_duration_ms(audio)
        handle = await self._register_audio(audio, f"{persona_id}_sing_{uuid.uuid4().hex[:8]}.wav")
        await self._cache_store(key, persona_id, "svs", handle, duration_ms)
        return {
            "audio_ref": {"type": "attachment", "ref": handle},
            "duration_ms": duration_ms,
            "cached": False,
        }


def register_actions(client: Any, service: VoiceStoreService) -> None:
    @client.register_action(
        "voice.synthesize",
        "全系统统一的声音生成接口，按 mode 支持将文字合成为说话语音（speech）、基于原曲做 RVC 翻唱混音（cover，如唱《一路生花》）或按 ABC 简谱+歌词清唱（svs），统一返回可供 QQ 发送或桌宠播放的 audio_ref。"
        "cover 仅在用户明确要求翻唱、点歌或指定某首歌时使用；不要因为收到音频文件、看到歌名或听到歌曲就自动翻唱。"
        "用户明确要求翻唱某首歌时，必须使用对应的歌曲音频（对应附件或曲库中该曲目）进行翻唱，不要替换成其他音频。",
        params={
            "type": "object",
            "properties": {
                "persona_id": {"type": "string", "description": "关联的人格标识（组装层自动注入）"},
                "mode": {
                    "type": "string",
                    "enum": ["speech", "cover", "svs"],
                    "description": "合成模式；cover 仅在用户明确要求翻唱时使用",
                },
                "text": {"type": "string", "description": "speech 要合成语音的文字"},
                "emotion": {"type": "string", "description": "speech 可选：情绪或声线提示"},
                "speed": {"type": "number", "description": "speech 可选：语速倍率，默认 1.0"},
                "song_name": {
                    "type": "string",
                    "description": "cover 可选：用户明确要求翻唱时，用于在本地曲库查找对应歌名的原曲",
                },
                "source_audio_ref": {
                    "type": "object",
                    "description": "cover 可选：用户明确要求翻唱其上传的音频时，使用对应音频附件的外部音源引用 {type, ref}；普通音频附件不要自动拿来翻唱",
                },
                "segment_sec": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "cover 可选：[start_sec, end_sec]",
                },
                "pitch_shift": {"type": "integer", "description": "cover 可选：变调半音数"},
                "accompaniment": {"type": "boolean", "description": "cover 可选：是否保留伴奏"},
                "abc_notation": {"type": "string", "description": "svs 必填：ABC 简谱文本"},
                "lyrics": {"type": "string", "description": "svs 必填：对应音符的歌词"},
            },
            "required": ["persona_id", "mode"],
        },
        returns={
            "type": "object",
            "properties": {
                "audio_ref": {"type": "object"},
                "duration_ms": {"type": "integer"},
                "cached": {"type": "boolean"},
            },
            "required": ["audio_ref", "duration_ms", "cached"],
        },
    )
    async def _synthesize(payload: dict[str, Any]) -> dict[str, Any]:
        result = await service.synthesize(payload)
        return action_ok(**result)


__all__ = [
    "EDGE_PROVIDERS",
    "FEIYU_PROVIDERS",
    "VoiceStoreService",
    "VoiceSynthesizeError",
    "expand_abc_repeats",
    "register_actions",
]
