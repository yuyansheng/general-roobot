"""数据流转中心进程入口：``python -m hub.main``。

启动参数优先级：命令行 > 环境变量（DSH_HUB_HOST / DSH_HUB_PORT）> config/system.yaml > 内置默认值。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import Any

from common.path_utils import project_root
from common.console import configure_stdio
from hub.server import HubServer

LOGGER = logging.getLogger("hub.main")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18790


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - 依赖缺失时明确报错而不是静默忽略配置
        raise RuntimeError("读取 system.yaml 需要 PyYAML，请先安装依赖") from exc
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件格式非法（顶层必须是映射）: {path}")
    return data


def load_hub_settings(config_path: Path) -> dict[str, Any]:
    """读取 ``hub:`` 配置节并做类型校验。"""

    config = _read_yaml(config_path)
    section = config.get("hub", {})
    if not isinstance(section, dict):
        raise RuntimeError("config/system.yaml 的 hub 节点必须是映射")
    return section


def _as_float(section: dict[str, Any], key: str, default: float) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeError(f"hub.{key} 必须是数值: {value!r}")
    return float(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hub", description="通用人格机器人数据流转中心")
    parser.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（0 表示随机可用端口）")
    parser.add_argument("--config", default=None, help="system.yaml 路径（默认 config/system.yaml）")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def resolve_settings(args: argparse.Namespace) -> dict[str, Any]:
    config_path = Path(args.config) if args.config else project_root() / "config" / "system.yaml"
    section = load_hub_settings(config_path)

    host = args.host or os.environ.get("DSH_HUB_HOST") or section.get("host", DEFAULT_HOST)
    port = args.port
    if port is None:
        env_port = os.environ.get("DSH_HUB_PORT")
        if env_port is not None:
            port = int(env_port)
        else:
            port = int(section.get("port", DEFAULT_PORT))
    if not isinstance(host, str) or host == "":
        raise RuntimeError(f"hub.host 非法: {host!r}")
    if not (0 <= int(port) <= 65535):
        raise RuntimeError(f"hub.port 非法: {port!r}")

    return {
        "host": host,
        "port": int(port),
        "heartbeat_interval_sec": _as_float(section, "heartbeat_interval_sec", 5.0),
        "heartbeat_timeout_sec": _as_float(section, "heartbeat_timeout_sec", 15.0),
        "sweep_interval_sec": _as_float(section, "sweep_interval_sec", 2.0),
        "max_hop_count": int(section.get("max_hop_count", 8)),
        "register_timeout_sec": _as_float(section, "register_timeout_sec", 10.0),
        "list_actions_timeout_sec": _as_float(section, "list_actions_timeout_sec", 10.0),
    }


async def run_server(settings: dict[str, Any]) -> None:
    server = HubServer(
        host=settings["host"],
        port=settings["port"],
        heartbeat_interval_sec=settings["heartbeat_interval_sec"],
        heartbeat_timeout_sec=settings["heartbeat_timeout_sec"],
        sweep_interval_sec=settings["sweep_interval_sec"],
        max_hop_count=settings["max_hop_count"],
        register_timeout_sec=settings["register_timeout_sec"],
        list_actions_timeout_sec=settings["list_actions_timeout_sec"],
    )
    stop_event = asyncio.Event()
    await server.start()
    LOGGER.info("数据流转中心就绪: ws://%s:%s", settings["host"], server.port)
    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        raise
    finally:
        # 关停不能被二次取消打断，否则 SQLite 连接与 WebSocket 会留下半关闭状态。
        await asyncio.shield(server.stop())


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_stdio()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    try:
        settings = resolve_settings(args)
    except (RuntimeError, OSError, ValueError) as exc:
        LOGGER.error("读取配置失败: %s", exc)
        return 2

    try:
        asyncio.run(run_server(settings))
    except KeyboardInterrupt:
        LOGGER.info("收到中断信号，数据流转中心已退出")
    except Exception:  # noqa: BLE001 - 入口进程必须把启动失败反馈到退出码
        LOGGER.exception("数据流转中心异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
