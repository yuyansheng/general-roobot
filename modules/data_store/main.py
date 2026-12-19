"""数据存储模块进程入口：``python -m modules.data_store.main``（module_id = ``data``）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

import yaml

from common.embedding_client import EmbeddingClient
from common.console import configure_stdio
from common.hub_client import HubClient
from common.packet import Packet

from .handlers import register_actions
from .repository import DataStoreRepository

LOGGER = logging.getLogger("data_store.main")
MODULE_NAME = "data"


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
    return root / str(paths.get("data_store", "runtime_data/data_store"))


def hub_url(config: dict[str, Any]) -> str:
    hub = config.get("hub", {})
    return f"ws://{hub.get('host', '127.0.0.1')}:{int(hub.get('port', 18790))}"


def embedding_base_url(config: dict[str, Any]) -> str:
    models = config.get("local_models", {})
    if not isinstance(models, dict):
        raise RuntimeError("local_models 配置必须是映射")
    return str(models.get("base_url", "http://127.0.0.1:18791"))


class DataService:
    def __init__(self, repository: DataStoreRepository, client: HubClient) -> None:
        self.repository = repository
        self.client = client
        register_actions(client, repository)
        client.on_trace(self._on_trace)

    async def _on_trace(self, envelope: Packet) -> None:
        try:
            await self.repository.ingest_trace(envelope)
        except Exception:  # noqa: BLE001 - 单条留痕损坏不得中断订阅
            LOGGER.exception("处理留痕副本失败")

    async def run(self) -> None:
        await self.client.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.client.stop()
            await self.repository.embedding.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="data_store", description="通用人格机器人数据存储模块")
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
    embedding = EmbeddingClient(embedding_base_url(config), timeout=30.0)
    repository = DataStoreRepository(root / "data.db", embedding)
    client = HubClient(
        MODULE_NAME,
        "数据存储模块：全量留痕、消息/动作拆表、用户实体与动态协议数据集",
        hub_url(config),
        trace_subscriber=True,
    )
    service = DataService(repository, client)
    try:
        asyncio.run(service.run())
    except KeyboardInterrupt:
        LOGGER.info("数据存储模块收到中断信号，已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("数据存储模块异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
