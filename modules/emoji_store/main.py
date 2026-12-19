"""表情包库模块进程入口：``python -m modules.emoji_store.main``（module_id = ``emoji``）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

import yaml

from common.hub_client import HubClient
from common.console import configure_stdio

from .handlers import LocalModelGateway, register_actions
from .storage import EmojiStore

LOGGER = logging.getLogger("emoji_store.main")
MODULE_NAME = "emoji"


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (project_root() / "config" / "system.yaml")
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件顶层必须是映射: {path}")
    return data


def resolve_paths(config: dict[str, Any]) -> Path:
    root = project_root()
    paths = config.get("paths", {})
    if not isinstance(paths, dict):
        raise RuntimeError("paths 配置必须是映射")
    return root / str(paths.get("emoji_store", "runtime_data/emoji_store"))


def hub_url(config: dict[str, Any]) -> str:
    hub = config.get("hub", {})
    return f"ws://{hub.get('host', '127.0.0.1')}:{int(hub.get('port', 18790))}"


def model_base_url(config: dict[str, Any]) -> str:
    models = config.get("local_models", {})
    if not isinstance(models, dict):
        raise RuntimeError("local_models 配置必须是映射")
    return str(models.get("base_url", "http://127.0.0.1:18791"))


class EmojiService:
    def __init__(self, store: EmojiStore, client: HubClient, gateway: LocalModelGateway) -> None:
        self.store = store
        self.client = client
        self.gateway = gateway
        register_actions(client, store, gateway)

    async def run(self) -> None:
        await self.client.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.client.stop()
            await self.gateway.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="emoji_store", description="通用人格机器人表情包库模块")
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_stdio()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    try:
        config = load_config(Path(args.config) if args.config else None)
        root = resolve_paths(config)
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.error("读取配置失败: %s", exc)
        return 2
    store = EmojiStore(root / "emoji.db")
    gateway = LocalModelGateway(model_base_url(config), timeout=240.0)
    client = HubClient(MODULE_NAME, "表情包库模块：识图打标、分页浏览与语义检索", hub_url(config))
    service = EmojiService(store, client, gateway)
    try:
        asyncio.run(service.run())
    except KeyboardInterrupt:
        LOGGER.info("表情包库模块收到中断信号，已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("表情包库模块异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
