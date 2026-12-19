"""U5：统一语音声学模块 voice.synthesize 的三种模式与确定性缓存。"""

from __future__ import annotations

import base64
import io
import json
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from modules.voice_store.service import VoiceStoreService, expand_abc_repeats
from modules.voice_store.storage import VoiceStore


def _wav_bytes(seconds: float = 0.5, rate: int = 24000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * int(rate * seconds))
    return buffer.getvalue()


def _write_config(config_dir: Path, persona_id: str, voice: dict[str, Any]) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / f"{persona_id}.yaml").write_text(
        yaml.safe_dump({"persona_id": persona_id, "voice": voice}, allow_unicode=True),
        encoding="utf-8",
    )


class FakeHub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.stored: list[bytes] = []

    async def call_action(
        self,
        module: str,
        action_name: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        payload = payload or {}
        self.calls.append({"module": module, "action": action_name, "payload": payload})
        if module == "file" and action_name == "file.store":
            content = base64.b64decode(str(payload.get("content", "")))
            self.stored.append(content)
            return {"ok": True, "handle": f"fh_voice_{len(self.stored)}"}
        if module == "file" and action_name == "file.info":
            return {"ok": True, "handle": payload.get("handle"), "type": "audio"}
        raise AssertionError(f"unexpected action {module}.{action_name}")


def _service(
    tmp_path: Path,
    voice: dict[str, Any],
    handler,
    *,
    separator=None,
) -> VoiceStoreService:
    config_dir = tmp_path / "config" / "personas"
    _write_config(config_dir, "dafeiyu", voice)
    store = VoiceStore(tmp_path / "runtime_data" / "voice_store" / "voice.db")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VoiceStoreService(
        FakeHub(),
        store,
        root=tmp_path,
        persona_config_dir=config_dir,
        http_client=http,
        timeout=30.0,
        separator=separator,
    )


@pytest.mark.asyncio
async def test_speech_style_mapping_cache_and_file_handle(tmp_path: Path) -> None:
    audio = _wav_bytes(0.5)
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "authorization": request.headers.get("authorization"),
                "body": body,
            }
        )
        if request.method == "POST" and request.url.path == "/v1/speech":
            return httpx.Response(202, json={"job_id": "a" * 32})
        if request.method == "GET" and request.url.path == f"/v1/jobs/{'a' * 32}":
            return httpx.Response(200, json={"status": "success"})
        if request.method == "GET" and request.url.path == f"/v1/jobs/{'a' * 32}/audio":
            return httpx.Response(200, content=audio)
        return httpx.Response(404, text="not found")

    service = _service(
        tmp_path,
        {
            "provider": "feiyu_voice",
            "base_url": "http://127.0.0.1:19880",
            "api_key": "test-key",
            "voice_id": "feiyu-custom",
            "default_style": "cute",
            "emotion_style_map": {"happy": "cute", "sleepy": "gentle"},
            "poll_interval_sec": 0.001,
        },
        handler,
    )
    try:
        first = await service.synthesize(
            {"persona_id": "dafeiyu", "mode": "speech", "text": "今天大白饭真香！", "emotion": "happy"}
        )
        second = await service.synthesize(
            {"persona_id": "dafeiyu", "mode": "speech", "text": "今天大白饭真香！", "emotion": "happy"}
        )
    finally:
        await service.aclose()

    assert first == {
        "audio_ref": {"type": "attachment", "ref": "fh_voice_1"},
        "duration_ms": 500,
        "cached": False,
    }
    assert second["cached"] is True
    assert second["audio_ref"] == first["audio_ref"]
    assert len(requests) == 3
    speech = requests[0]
    assert speech["authorization"] == "Bearer test-key"
    assert speech["body"] == {"text": "今天大白饭真香！", "voice": "feiyu-custom", "style": "cute"}


@pytest.mark.asyncio
async def test_svs_expands_repeats_uploads_and_caches(tmp_path: Path) -> None:
    audio = _wav_bytes(0.4)
    uploaded: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/assets":
            uploaded.append(request.content)
            return httpx.Response(201, json={"id": "b" * 32})
        if request.method == "POST" and request.url.path == "/v1/singing":
            return httpx.Response(202, json={"job_id": "c" * 32})
        if request.method == "GET" and request.url.path == f"/v1/jobs/{'c' * 32}":
            return httpx.Response(200, json={"status": "success"})
        if request.method == "GET" and request.url.path == f"/v1/jobs/{'c' * 32}/audio":
            return httpx.Response(200, content=audio)
        return httpx.Response(404, text="not found")

    service = _service(
        tmp_path,
        {"provider": "feiyu_voice", "base_url": "http://127.0.0.1:19880", "voice_id": "feiyu"},
        handler,
    )
    abc = "X:1\nM:4/4\nK:C\n|: C D E F :|"
    try:
        first = await service.synthesize(
            {"persona_id": "dafeiyu", "mode": "svs", "abc_notation": abc, "lyrics": "我希_望许_过的愿_望"}
        )
        second = await service.synthesize(
            {"persona_id": "dafeiyu", "mode": "svs", "abc_notation": abc, "lyrics": "我希_望许_过的愿_望"}
        )
    finally:
        await service.aclose()

    assert expand_abc_repeats(abc).endswith("C D E F C D E F")
    assert first["cached"] is False
    assert second["cached"] is True
    assert uploaded
    assert b"C D E F C D E F" in uploaded[0]


@pytest.mark.asyncio
async def test_cover_pipeline_with_cached_stems_and_cache_hit(tmp_path: Path) -> None:
    root_audio = tmp_path / "runtime_data" / "songs"
    root_audio.mkdir(parents=True)
    (root_audio / "一路生花.wav").write_bytes(_wav_bytes(0.5))
    converted = _wav_bytes(0.5, rate=40000)
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/assets":
            return httpx.Response(201, json={"id": "d" * 32})
        if request.method == "POST" and request.url.path == "/v1/voice-conversion":
            requests.append(json.loads(request.content))
            return httpx.Response(202, json={"job_id": "e" * 32})
        if request.method == "GET" and request.url.path == f"/v1/jobs/{'e' * 32}":
            return httpx.Response(200, json={"status": "success"})
        if request.method == "GET" and request.url.path == f"/v1/jobs/{'e' * 32}/audio":
            return httpx.Response(200, content=converted)
        return httpx.Response(404, text="not found")

    def separator(input_wav: Path, stems_dir: Path, voice: dict[str, Any]) -> tuple[Path, Path]:
        stems_dir.mkdir(parents=True, exist_ok=True)
        vocal = stems_dir / "vocal.wav"
        inst = stems_dir / "inst.wav"
        vocal.write_bytes(_wav_bytes(0.5))
        inst.write_bytes(_wav_bytes(0.5))
        return vocal, inst

    service = _service(
        tmp_path,
        {
            "provider": "feiyu_voice",
            "base_url": "http://127.0.0.1:19880",
            "voice_id": "feiyu",
            "song_library_dir": "runtime_data/songs",
            "rvc_config": {"vocal_gain_db": 1.5},
        },
        handler,
        separator=separator,
    )
    try:
        first = await service.synthesize(
            {
                "persona_id": "dafeiyu",
                "mode": "cover",
                "song_name": "一路生花",
                "pitch_shift": 0,
                "accompaniment": True,
            }
        )
        second = await service.synthesize(
            {
                "persona_id": "dafeiyu",
                "mode": "cover",
                "song_name": "一路生花",
                "pitch_shift": 0,
                "accompaniment": True,
            }
        )
    finally:
        await service.aclose()

    assert first["cached"] is False
    assert first["duration_ms"] == 500
    assert second["cached"] is True
    assert requests[0]["voice"] == "feiyu"
    assert requests[0]["audio_id"] == "d" * 32
    assert requests[0]["pitch_shift"] == 0
