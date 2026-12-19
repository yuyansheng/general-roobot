"""QQ 来源 SDK 进程入口：反向 WS、前置过滤、信包转换、动态动作注册。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

import yaml

from common.console import configure_stdio
from common.hub_client import HubClient

from .actions import QQActions
from .converter import MessageConverter
from .filter import should_drop
from .onebot_ws import OneBotServer

LOGGER = logging.getLogger("qq_sdk.main")


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置必须是映射: {path}")
    return data


class QQService:
    def __init__(self, config: dict[str, Any], qq_config: dict[str, Any]) -> None:
        hub = config.get("hub") or {}
        self.hub_url = f"ws://{hub.get('host', '127.0.0.1')}:{int(hub.get('port', 18790))}"
        self.client = HubClient("qq_sdk", "QQ 来源 SDK：OneBot v11 反向 WS 与社交动作")
        self.client.hub_url = self.hub_url
        self.server = OneBotServer(
            str(qq_config.get("reverse_ws_host", "127.0.0.1")),
            int(qq_config.get("reverse_ws_port", 18792)),
            "/onebot/v11/ws",
            self._on_event,
        )
        self.account_bindings = {str(k): str(v) for k, v in (qq_config.get("account_bindings") or {}).items()}
        self.group_bindings = {str(k): [str(p) for p in v] for k, v in (qq_config.get("group_bindings") or {}).items()}
        self.filter_config = dict(qq_config.get("filter_config") or {})
        self.converter = MessageConverter(
            self.client, self.account_bindings, self.group_bindings, self.server
        )
        self.actions = QQActions(self.client, self.server, qq_config)

    async def _on_event(self, self_id: str, event: dict[str, Any]) -> None:
        if should_drop(event, set(self.account_bindings), self.filter_config):
            return
        payloads = await self.converter.convert(event, self_id)
        for payload in payloads:
            await self.client.send_message("bot", payload)

    async def run(self) -> None:
        self.actions.register()
        await self.client.start()
        await self.server.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.server.stop()
            await self.client.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qq_sdk", description="QQ 来源 SDK")
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)
    configure_stdio()
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s [%(name)s] %(message)s", stream=sys.stdout)
    root = project_root()
    try:
        config = _load(Path(args.config) if args.config else root / "config" / "system.yaml")
        qq_config = _load(root / "config" / "qq_sdk.yaml")
        service = QQService(config, qq_config)
        asyncio.run(service.run())
    except KeyboardInterrupt:
        LOGGER.info("QQ SDK 已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("QQ SDK 异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
