"""Windows 一键启停编排器：核心先行、业务并发、健康检查、崩溃重启与优雅反序停机。"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from common.console import configure_stdio
from common.env import load_env_file

LOGGER = logging.getLogger("launcher")
ROOT = Path(__file__).resolve().parents[1]

CORE = [
    {"id": "local_models", "module": "services.local_models.main", "health": "http://127.0.0.1:18791/health", "required": True},
    {"id": "hub", "module": "hub.main", "port": 18790, "required": True},
]
WORKERS = [
    {"id": "log", "module": "modules.log_store.main", "required": True},
    {"id": "file", "module": "modules.file_store.main", "required": True},
    {"id": "data", "module": "modules.data_store.main", "required": True},
    {"id": "emoji", "module": "modules.emoji_store.main", "required": True},
    {"id": "voice", "module": "modules.voice_store.main", "required": True},
    {"id": "bot", "module": "modules.bot_core.main", "required": True},
    {"id": "qq_sdk", "module": "modules.qq_sdk.main", "required": False},
    {"id": "desktop_pet", "module": "modules.desktop_pet.pet_module", "required": False},
]
ALL = CORE + WORKERS


def wait_port(port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.5)
    return False


def wait_http(url: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200 and response.json().get("status") == "ok":
                return True
        except (httpx.HTTPError, ValueError):
            LOGGER.debug("健康检查未就绪: %s", url)
        time.sleep(1.0)
    return False


def check_only() -> int:
    problems: list[str] = []
    for relative in ("config/system.yaml", "config/qq_sdk.yaml", "config/desktop_pet.yaml"):
        if not (ROOT / relative).is_file():
            problems.append(f"缺少配置: {relative}")
    for spec in ALL:
        try:
            importlib.import_module(spec["module"])
        except Exception as exc:  # noqa: BLE001
            problems.append(f"模块不可导入 {spec['module']}: {type(exc).__name__}: {exc}")
    for spec in CORE:
        port = spec.get("port")
        if port is None:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", int(port))) == 0:
                problems.append(f"端口 {port} 已被占用")
    (ROOT / "runtime_data").mkdir(parents=True, exist_ok=True)
    print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


class Launcher:
    def __init__(self, python: str, log_level: str) -> None:
        self.python = python
        self.log_level = log_level
        self.processes: dict[str, subprocess.Popen] = {}
        self.specs: dict[str, dict] = {spec["id"]: spec for spec in ALL}
        self.stopping = False
        self.restarts: dict[str, int] = {}

    def start_one(self, spec: dict) -> subprocess.Popen:
        command = [self.python, "-m", spec["module"], "--log-level", self.log_level]
        environment = dict(os.environ)
        environment.setdefault("PYTHONUTF8", "1")
        environment.setdefault("PYTHONIOENCODING", "utf-8")
        LOGGER.info("启动 %s", spec["id"])
        return subprocess.Popen(command, cwd=str(ROOT), env=environment, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)

    def ready(self, spec: dict) -> bool:
        if "health" in spec:
            return wait_http(spec["health"], 240.0)
        if "port" in spec:
            return wait_port(spec["port"], 30.0)
        time.sleep(1.5)
        return True

    def start_core(self) -> None:
        for spec in CORE:
            self.processes[spec["id"]] = self.start_one(spec)
            if not self.ready(spec) and spec["required"]:
                raise RuntimeError(f"核心进程 {spec['id']} 未就绪")

    def start_workers(self) -> None:
        for spec in WORKERS:
            self.processes[spec["id"]] = self.start_one(spec)
        for spec in WORKERS:
            if not self.ready(spec) and spec["required"]:
                raise RuntimeError(f"业务进程 {spec['id']} 未就绪")

    def start_all(self) -> None:
        self.start_core()
        self.start_workers()

    def monitor(self) -> None:
        while not self.stopping:
            time.sleep(2.0)
            for name, process in list(self.processes.items()):
                if process.poll() is None or self.stopping:
                    continue
                spec = self.specs[name]
                delay = min(10.0, 2.0 ** min(self.restarts.get(name, 0), 4))
                self.restarts[name] = self.restarts.get(name, 0) + 1
                LOGGER.warning("%s 异常退出(exit=%s)，%.0fs 后重启", name, process.returncode, delay)
                time.sleep(delay)
                self.processes[name] = self.start_one(spec)

    def stop_all(self) -> None:
        self.stopping = True
        for spec in reversed(ALL):
            process = self.processes.get(spec["id"])
            if process is None or process.poll() is not None:
                continue
            try:
                process.send_signal(signal.CTRL_BREAK_EVENT)
            except (OSError, ValueError):
                process.terminate()
        deadline = time.time() + 5.0
        for name, process in self.processes.items():
            try:
                process.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                LOGGER.warning("%s 未按时退出，强制终止", name)
                process.kill()
                process.wait(timeout=5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="launcher", description="通用人格机器人启动编排器")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--CheckOnly", action="store_true", help="只校验配置/目录/端口/模块可导入性")
    parser.add_argument("--only", nargs="*", default=None, help="只启动指定进程（调试用）")
    args = parser.parse_args(argv)
    configure_stdio()
    load_env_file(ROOT / ".env")
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s [%(name)s] %(message)s", stream=sys.stdout)
    if args.CheckOnly:
        return check_only()
    if args.only:
        selected = set(args.only)
        global CORE, WORKERS, ALL
        CORE = [spec for spec in CORE if spec["id"] in selected]
        WORKERS = [spec for spec in WORKERS if spec["id"] in selected]
        ALL = CORE + WORKERS
    launcher = Launcher(args.python, args.log_level)
    try:
        launcher.start_all()
        LOGGER.info("全部进程已就绪")
        launcher.monitor()
    except KeyboardInterrupt:
        LOGGER.info("收到中断信号，开始优雅停机")
    except Exception:  # noqa: BLE001
        LOGGER.exception("启动流程失败")
        return 1
    finally:
        launcher.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
