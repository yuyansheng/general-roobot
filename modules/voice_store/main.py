"""语音声学模块进程入口：``python -m modules.voice_store.main``（module_id = ``voice``）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

import yaml

from common.console import configure_stdio
from common.env import load_env_file
from common.hub_client import HubClient

from .service import VoiceStoreService, register_actions
from .storage import VoiceStore

LOGGER = logging.getLogger("voice_store.main")
MODULE_NAME = "voice"


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (project_root() / "config" / "system.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件顶层必须是映射: {path}")
    return data


def hub_url(config: dict[str, Any]) -> str:
    hub = config.get("hub", {})
    return f"ws://{hub.get('host', '127.0.0.1')}:{int(hub.get('port', 18790))}"


def resolve_paths(config: dict[str, Any]) -> Path:
    paths = config.get("paths", {})
    if not isinstance(paths, dict):
        raise RuntimeError("paths 配置必须是映射")
    return project_root() / str(paths.get("voice_store", "runtime_data/voice_store"))


class VoiceService:
    def __init__(self, service: VoiceStoreService, client: HubClient, store: VoiceStore) -> None:
        self.service = service
        self.client = client
        self.store = store
        register_actions(client, service)

    async def run(self) -> None:
        await self.client.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.client.stop()
            await self.service.aclose()
            self.store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="voice_store", description="通用人格机器人语音声学模块")
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_env_file(project_root() / ".env")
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
    store = VoiceStore(root / "voice.db")
    client = HubClient(
        MODULE_NAME,
        "语音声学模块：说话合音、RVC 翻唱混音与按谱清唱",
        hub_url(config),
    )
    service = VoiceStoreService(client, store, root=project_root())
    runtime = VoiceService(service, client, store)
    try:
        asyncio.run(runtime.run())
    except KeyboardInterrupt:
        LOGGER.info("语音声学模块收到中断信号，已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("语音声学模块异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
