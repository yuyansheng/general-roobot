"""TC-M5-08：睡眠状态机、消息暂存与唤醒合并。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from common.packet import MessagePayload, Packet
from modules.bot_core.main import BotService
from modules.bot_core.persona_manager import DEFAULT_SEED_FILES

HOST = "127.0.0.1"


@pytest.mark.asyncio
async def test_persona_sleep_pending_and_wake(tmp_path: Path) -> None:
    config = {
        "hub": {"host": HOST, "port": 1},
        "local_models": {"base_url": "http://127.0.0.1:1"},
        "llm": {"base_url": "http://127.0.0.1:1/v1", "model": "fake-llm", "pricing": {"fake-llm": {"input": 1.0, "output": 2.0}}},
        "bot_core": {"scheduler": {"reflection_interval_sec": 99999, "spontaneous_interval_sec": 99999, "sleep_check_sec": 99999}},
        "paths": {"bot_private": str(tmp_path / "bot_private")},
    }
    service = BotService(config, tmp_path)
    service.persona.ensure_persona("persona_test", dict(DEFAULT_SEED_FILES))
    handled: list[str] = []

    async def fake_handle(packet: Packet) -> dict:
        handled.append(str(packet.payload["message_id"]))
        return {"ok": True}

    service.assembler.handle_message = fake_handle  # type: ignore[method-assign]
    service.persona.set_sleep_state(
        "persona_test",
        {"status": "sleep", "sleep_window": {"start": "23:30", "end": "07:30"}, "wake_triggers": {"keywords": ["醒醒"]}},
    )

    def packet(message_id: str, text: str, scene: str = "private") -> Packet:
        payload = MessagePayload(
            platform="qq",
            scene=scene,
            session_id="111",
            message_id=message_id,
            sender={"platform": "qq", "ref": "111", "name": "主人", "kind": "user"},
            receiver={"platform": "qq", "ref": "persona_test", "name": "persona_test", "kind": "persona"},
            segments=[{"type": "text", "content": text}],
            raw={"self_id": "10001"},
        )
        return Packet(type="proto.message", from_module="qq_sdk", to_module="bot", payload=payload.model_dump(mode="python"), timestamp=time.time())

    try:
        await service._on_message(packet("sleep-1", "普通消息", scene="group"))
        assert handled == []
        assert [item["message_id"] for item in service.persona.pending_messages("persona_test")] == ["sleep-1"]
        assert service.persona.sleep_state("persona_test")["status"] == "sleep"

        await service._on_message(packet("sleep-2", "私聊消息", scene="private"))
        assert handled == ["sleep-1", "sleep-2"]
        assert service.persona.pending_messages("persona_test") == []
        assert service.persona.sleep_state("persona_test")["status"] == "awake"
    finally:
        await service.client.stop()
        await service.native.aclose()
        await service.embedding.aclose()
