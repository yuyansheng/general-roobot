"""L3 Windows 安全专项：SSRF/路径校验、AST 黑名单与 Job Object 资源限制。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from modules.bot_core.sandbox_win32 import SandboxError, SandboxLimits, SandboxRunner, SandboxTimeoutError
from modules.bot_core.selfbuilt_tools import scan_code
from modules.bot_core.validators import ToolInputValidator, ToolValidationError


def test_validators_block_ssrf_and_path_escape(tmp_path: Path) -> None:
    for url in ("http://127.0.0.1:18790", "http://169.254.169.254/latest", "file:///C:/Windows/win.ini"):
        with pytest.raises(ToolValidationError):
            ToolInputValidator.validate_url(url)
    for path in ("../../Windows/win.ini", "../secret.txt"):
        with pytest.raises(ToolValidationError):
            ToolInputValidator.validate_path(path, [tmp_path / "workspace"])


def test_ast_blocks_dangerous_code() -> None:
    ok, reason = scan_code("import subprocess\nsubprocess.run(['whoami'])\n")
    assert ok is False and "subprocess" in reason
    ok_eval, reason_eval = scan_code("result = eval('1+1')\n")
    assert ok_eval is False and "eval" in reason_eval


@pytest.mark.asyncio
async def test_job_object_wall_clock_and_audit_hook(tmp_path: Path) -> None:
    runner = SandboxRunner()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    limits = SandboxLimits(memory_mb=128, job_memory_mb=256, cpu_seconds=2, wall_seconds=2.0)
    started = time.monotonic()
    with pytest.raises(SandboxTimeoutError):
        await runner.run("while True:\n    pass\n", workspace, limits=limits)
    assert time.monotonic() - started < 12.0

    with pytest.raises(SandboxError):
        await runner.run(
            "open(r'" + str(tmp_path / "outside.txt").replace("\\", "\\\\") + "', 'w').write('x')\n",
            workspace,
            limits=limits,
        )
    assert not (tmp_path / "outside.txt").exists()
