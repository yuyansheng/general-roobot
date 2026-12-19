"""屏幕观察（无头模式）：敏感度硬分级与双路由。"""

from __future__ import annotations

import time
from typing import Any

from common.hub_client import HubClient

from .skin import DesktopPetSkin

PUBLIC_KINDS = {"gaze", "posture", "idle"}
PRIVATE_KINDS = {"screen_scene"}


class ScreenObserver:
    def __init__(self, client: HubClient, skin: DesktopPetSkin, protocol_id: str) -> None:
        self.client = client
        self.skin = skin
        self.protocol_id = protocol_id

    async def emit(self, event: dict[str, Any]) -> dict[str, Any]:
        kind = str(event.get("kind", ""))
        if kind in PUBLIC_KINDS:
            sensitivity = "public"
        elif kind in PRIVATE_KINDS:
            sensitivity = "private"
        else:
            raise ValueError(f"未知观察事件类型: {kind!r}")
        normalized = {
            "origin": "observation",
            "kind": kind,
            "content": dict(event.get("content") or {}),
            "sensitivity": sensitivity,
            "ts": float(event.get("ts") or time.time()),
        }
        if sensitivity == "public":
            self.skin.on_public_observation(normalized)
        from common.packet import Packet

        await self.client.send_packet(
            Packet(
                type=self.protocol_id,
                from_module="desktop_pet",
                to_module="bot",
                payload=normalized,
                timestamp=time.time(),
            )
        )
        return normalized


__all__ = ["PRIVATE_KINDS", "PUBLIC_KINDS", "ScreenObserver"]
