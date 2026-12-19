"""桌宠皮（无头模式）：嘀咕气泡、情绪状态、多人格输入扇出。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("desktop_pet.skin")
_ASSET_DIR = Path(__file__).resolve().parent / "assets"
_ALIASES = {
    "idle": "东张西望",
    "happy": "点击回应-开心跃动",
    "work": "写代码",
    "sleep": "睡觉-循环",
    "烟花": "放烟花",
    "放烟花": "放烟花",
    "fireworks": "放烟花",
}


class DesktopPetSkin:
    def __init__(self, personas_visible: list[str]) -> None:
        self.personas_visible = list(personas_visible)
        self.whispers: list[dict[str, Any]] = []
        self.emotions: dict[str, dict[str, float]] = {}
        self.public_reactions = 0
        self.last_bubble: dict[str, Any] | None = None
        self.played_animations: list[str] = []
        self.ui: Any | None = None

    def attach_ui(self, window: Any) -> None:
        self.ui = window

    def render_whisper(self, persona_id: str, text: str, channel_hint: str | None = None) -> None:
        bubble = {"persona_id": persona_id, "text": text, "channel_hint": channel_hint, "fade_seconds": 4.5}
        self.whispers.append(bubble)
        self.last_bubble = bubble
        if self.ui is not None:
            self.ui.set_whisper(persona_id, text, bubble["fade_seconds"])
        LOGGER.info("嘀咕气泡: %s: %s", persona_id, text)

    def consume_emotion(self, persona_id: str, emotions: dict[str, float]) -> None:
        self.emotions[persona_id] = dict(emotions)
        if self.ui is not None:
            self.ui.consume_emotion(persona_id, emotions)

    def available_animations(self) -> list[str]:
        return sorted(path.stem for path in (_ASSET_DIR / "webm").glob("*.webm"))

    def resolve_animation(self, name: str) -> str:
        return _ALIASES.get(str(name or "").strip(), str(name or "").strip())

    def play_animation(self, name: str) -> dict[str, Any]:
        requested = str(name or "").strip()
        resolved = _ALIASES.get(requested, requested)
        if resolved not in set(self.available_animations()):
            return {"ok": False, "error_message": f"未知桌宠动作: {requested}"}
        self.played_animations.append(resolved)
        if self.ui is not None:
            self.ui.set_animation(resolved)
        return {"ok": True, "played": resolved}

    def on_public_observation(self, event: dict[str, Any]) -> None:
        self.public_reactions += 1

    def build_messages(self, text: str, channel_ref: str, owner_ref: str, owner_name: str) -> list[dict[str, Any]]:
        payloads: list[dict[str, Any]] = []
        for persona in self.personas_visible:
            payloads.append(
                {
                    "platform": "desktop",
                    "scene": "private",
                    "session_id": channel_ref,
                    "message_id": f"desktop-{persona}-{len(self.whispers)}-{id(text)}",
                    "sender": {"platform": "desktop", "ref": owner_ref, "name": owner_name, "kind": "user"},
                    "receiver": {"platform": "desktop", "ref": persona, "name": persona, "kind": "persona"},
                    "segments": [{"type": "text", "content": text}],
                    "raw": {"channel_ref": channel_ref},
                }
            )
        return payloads


__all__ = ["DesktopPetSkin"]
