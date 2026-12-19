"""M2 验收测试：本地小模型服务的三个真实 HTTP 能力（独立服务进程，不做模型级 mock）。"""

from __future__ import annotations

import base64
import io
import math
import struct
import subprocess
import sys
import time
import wave
from typing import Iterator

import httpx
import pytest

HOST = "127.0.0.1"
PORT = 18796


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    base_url = f"http://{HOST}:{PORT}"
    probe = httpx.Client(timeout=3.0)
    process: subprocess.Popen | None = None
    try:
        try:
            existing = probe.get(f"{base_url}/health")
        except httpx.HTTPError:
            existing = None
        if existing is None or existing.status_code != 200 or existing.json().get("status") != "ok":
            process = subprocess.Popen(
                [sys.executable, "-m", "services.local_models.main", "--port", str(PORT), "--log-level", "WARNING"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + 240
            while time.time() < deadline:
                try:
                    response = probe.get(f"{base_url}/health", timeout=5.0)
                    if response.status_code == 200 and response.json().get("status") == "ok":
                        break
                except httpx.HTTPError:
                    response = None
                time.sleep(1.0)
            else:
                raise RuntimeError("本地小模型服务未在 240 秒内就绪")
        session_client = httpx.Client(base_url=base_url, timeout=300.0)
        try:
            yield session_client
        finally:
            session_client.close()
    finally:
        probe.close()
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def _make_wav(seconds: float = 1.2, frequency: float = 440.0, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = bytearray()
        total = int(seconds * rate)
        for index in range(total):
            value = int(12000 * math.sin(2 * math.pi * frequency * index / rate))
            frames += struct.pack("<h", value)
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def _make_png() -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (320, 240), (220, 30, 30))
    draw = ImageDraw.Draw(image)
    draw.ellipse((80, 40, 240, 200), fill=(30, 80, 220))
    draw.rectangle((0, 210, 320, 240), fill=(255, 255, 255))
    draw.text((12, 214), "TEST 42", fill=(0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_health_reports_all_three_models(client: httpx.Client) -> None:
    response = client.get("/health")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "ok"
    assert set(payload["models"]) == {"embedding", "asr", "vlm"}
    assert payload["models"]["embedding"] == "bge-m3-v1"
    assert payload["vram_allocated_mb"] > 0


def test_embeddings_are_1024d_normalized_and_semantic(client: httpx.Client) -> None:
    texts = ["猫在沙发上睡觉", "小猫趴在沙发上打盹", "今天股市大跌"]
    response = client.post("/v1/embeddings", json={"texts": texts, "normalize": True})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["model_version"] == "bge-m3-v1"
    vectors = payload["embeddings"]
    assert len(vectors) == len(texts)
    for vector in vectors:
        assert len(vector) == 1024
        norm = math.sqrt(sum(value * value for value in vector))
        assert abs(norm - 1.0) < 5e-3

    def cosine(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))

    similar = cosine(vectors[0], vectors[1])
    unrelated = cosine(vectors[0], vectors[2])
    assert similar > unrelated + 0.05, (similar, unrelated)


def test_embeddings_reject_empty_batch(client: httpx.Client) -> None:
    response = client.post("/v1/embeddings", json={"texts": []})
    assert response.status_code == 422


def test_transcribe_wav_returns_text_and_language(client: httpx.Client) -> None:
    response = client.post("/v1/audio/transcribe", json={"audio_b64": _b64(_make_wav()), "format": "wav"})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload["text"], str)
    assert isinstance(payload["language"], str)


def test_transcribe_rejects_invalid_base64(client: httpx.Client) -> None:
    response = client.post("/v1/audio/transcribe", json={"audio_b64": "not-base64!!"})
    assert response.status_code == 400


def test_vision_overview_returns_four_fields(client: httpx.Client) -> None:
    response = client.post("/v1/vision/recognize", json={"image_b64": _b64(_make_png())})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"description", "ocr", "scene", "objects"}
    assert isinstance(payload["description"], str) and payload["description"].strip()
    assert isinstance(payload["ocr"], str)
    assert isinstance(payload["scene"], str)
    assert isinstance(payload["objects"], list)


def test_vision_follow_up_returns_answer(client: httpx.Client) -> None:
    response = client.post(
        "/v1/vision/recognize", json={"image_b64": _b64(_make_png()), "ask": "图中主要有哪些颜色？"}
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"answer"}
    assert isinstance(payload["answer"], str) and payload["answer"].strip()


def test_vision_rejects_invalid_base64(client: httpx.Client) -> None:
    response = client.post("/v1/vision/recognize", json={"image_b64": "%%%not-base64%%%"})
    assert response.status_code == 400
