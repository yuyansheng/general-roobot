"""日志模块进程入口：``python -m modules.log_store.main``（module_id = ``log``）。"""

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

from .handlers import register_actions
from .writer import LogStore

LOGGER = logging.getLogger("log_store.main")
MODULE_NAME = "log"


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or (project_root() / "config" / "system.yaml")
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件顶层必须是映射: {path}")
    return data


def resolve_paths(config: dict[str, Any]) -> tuple[Path, Path]:
    root = project_root()
    paths = config.get("paths", {})
    if not isinstance(paths, dict):
        raise RuntimeError("paths 配置必须是映射")
    store_dir = root / str(paths.get("log_store", "runtime_data/log_store"))
    return store_dir / "logs.db", store_dir / "logs"


def hub_url(config: dict[str, Any]) -> str:
    hub = config.get("hub", {})
    host = str(hub.get("host", "127.0.0.1"))
    port = int(hub.get("port", 18790))
    return f"ws://{host}:{port}"


class LogService:
    def __init__(self, store: LogStore, client: HubClient) -> None:
        self.store = store
        self.client = client
        register_actions(client, store)

    async def run(self) -> None:
        await self.client.start()
        for tag_key in ("module", "event"):
            try:
                self.store.register_tag(tag_key, None)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("注册默认日志 tag 失败: %s", exc)
        try:
            await asyncio.Event().wait()
        finally:
            await self.client.stop()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="log_store", description="通用人格机器人日志模块")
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
        db_path, log_dir = resolve_paths(config)
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.error("读取配置失败: %s", exc)
        return 2
    store = LogStore(db_path, log_dir)
    client = HubClient(MODULE_NAME, "日志模块：tag 注册制运行日志与查询", hub_url(config))
    service = LogService(store, client)
    try:
        asyncio.run(service.run())
    except KeyboardInterrupt:
        LOGGER.info("日志模块收到中断信号，已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("日志模块异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
