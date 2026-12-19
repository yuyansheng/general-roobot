"""增量验收：睡眠状态落 persona_state.db / 桌宠 bot.1 工作状态与 Token。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

from modules.bot_core.main import BotService
from modules.bot_core.persona_manager import DEFAULT_SEED_FILES, PersonaManager


class _FakeEmbedding:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] for _ in texts]


def test_u4_sleep_state_persists_in_personal_state_db(tmp_path: Path) -> None:
    manager = PersonaManager(tmp_path / "bot_private", _FakeEmbedding())
    manager.ensure_persona("persona_test", dict(DEFAULT_SEED_FILES))
    manager.set_sleep_state(
        "persona_test",
        {
            "status": "sleep",
            "sleep_window": {"start": "01:00", "end": "08:00"},
            "wake_triggers": {"keywords": ["醒醒"]},
            "alarms": [{"alarm_id": "a1", "wake_at": 1234567890.0, "note": "测试", "auto_resleep": True}],
        },
    )
    state_db = tmp_path / "bot_private" / "persona_test" / "persona_state.db"
    assert state_db.exists()
    con = sqlite3.connect(str(state_db))
    row = con.execute(
        "SELECT status, sleep_window, alarms_json FROM sleep_state WHERE persona_id = ?",
        ("persona_test",),
    ).fetchone()
    con.close()
    assert row is not None
    assert row[0] == "sleep"
    assert "01:00" in row[1]
    assert "a1" in row[2]


def test_u7_bot_status_packet_carries_work_status_and_tokens() -> None:
    class _FakeClient:
        def __init__(self) -> None:
            self.packets: list[Any] = []

        async def send_packet(self, packet: Any) -> None:
            self.packets.append(packet)

    service = object.__new__(BotService)
    service.emotion_protocol = "emotion"
    service.client = _FakeClient()
    asyncio.run(service.push_bot_status("dafeiyu", work_status="thinking"))
    asyncio.run(service.push_bot_status("dafeiyu", work_status="idle", tokens_fed=42))
    assert len(service.client.packets) == 2  # type: ignore[attr-defined]
    first = service.client.packets[0].payload  # type: ignore[attr-defined]
    second = service.client.packets[1].payload  # type: ignore[attr-defined]
    assert first["persona_id"] == "dafeiyu" and first["work_status"] == "thinking"
    assert second["work_status"] == "idle" and second["tokens_fed"] == 42
