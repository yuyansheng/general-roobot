"""L2 多进程真实联调探针：拉起 hub 与全部业务模块，走真实 WebSocket 信包。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from common.hub_client import HubClient

ROOT = Path(__file__).resolve().parents[1]
HUB_PORT = 18790
MODULES = [
    "modules.log_store.main",
    "modules.file_store.main",
    "modules.data_store.main",
    "modules.emoji_store.main",
    "modules.voice_store.main",
    "modules.bot_core.main",
    "modules.qq_sdk.main",
    "modules.desktop_pet.pet_module",
]
EXPECTED = {"log", "file", "data", "emoji", "voice", "bot", "qq_sdk", "desktop_pet"}


def _spawn(module: str, log_path: Path) -> subprocess.Popen:
    environment = dict(os.environ)
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    handle = open(log_path, "w", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-m", module, "--log-level", "WARNING"],
        cwd=str(ROOT),
        env=environment,
        stdout=handle,
        stderr=subprocess.STDOUT,
    )
    process._log_handle = handle  # type: ignore[attr-defined]
    return process


@pytest.mark.asyncio
async def test_seven_process_registration_and_actions(tmp_path: Path) -> None:
    processes: dict[str, subprocess.Popen] = {}
    try:
        processes["hub"] = _spawn("hub.main", tmp_path / "hub.log")
        time.sleep(2.0)
        for index, module in enumerate(MODULES, start=1):
            processes[module] = _spawn(module, tmp_path / f"{index}.log")
            await asyncio.sleep(1.0)
        await asyncio.sleep(6.0)

        probe = HubClient("probe", "L2 进程探针", f"ws://127.0.0.1:{HUB_PORT}", heartbeat_interval_sec=1.0)
        await probe.start(timeout=20.0)
        try:
            names: set[str] = set()
            deadline = time.time() + 45.0
            while time.time() < deadline:
                modules = await probe.list_modules()
                names = {str(item["module_name"]) for item in modules}
                if EXPECTED <= names:
                    break
                await asyncio.sleep(0.5)
            assert EXPECTED <= names, names
            assert "probe" in names

            qq_actions = {item["action_name"] for item in await probe.list_actions("qq_sdk")}
            assert {"say", "send_media"} <= qq_actions
            assert "kick_member" not in qq_actions
            pet_actions = {item["action_name"] for item in await probe.list_actions("desktop_pet")}
            assert "desktop_whisper" in pet_actions
            for module in ("data", "file", "log", "emoji"):
                contracts = await probe.list_actions(module)
                assert contracts, module
                for item in contracts:
                    assert item["action_name"]
                    assert str(item.get("description", "")).strip()
        finally:
            await probe.stop()
    finally:
        for process in reversed(list(processes.values())):
            process.terminate()
        for process in processes.values():
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            handle = getattr(process, "_log_handle", None)
            if handle is not None:
                handle.close()
