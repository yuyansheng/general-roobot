"""Windows Job Object 受限子进程沙盒。

铁律 12：Job Object 创建/绑定失败必须直接抛异常，严禁退化为裸跑 subprocess。
每次执行独立子进程（CREATE_SUSPENDED -> 绑定 Job -> ResumeThread），
内核级限制 CPU 时间、提交内存、活跃进程数，并在句柄关闭/超时时连坐终止整棵进程树。
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import subprocess
import sys
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:  # pragma: no cover - 非 Windows 平台仅用于给出明确错误
    import pywintypes
    import win32api
    import win32con
    import win32job
    import win32process
except ImportError:  # pragma: no cover
    win32api = win32con = win32job = win32process = pywintypes = None  # type: ignore[assignment]


JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000

LOGGER = logging.getLogger("bot_core.sandbox")

RESULT_MARKER = "__SANDBOX_RESULT__"

RUNNER_SOURCE = r'''
import json
import logging
import os
import sys
import traceback

WORK_DIR = os.path.realpath(os.path.abspath(os.getcwd())).lower()
ALLOWED_DOMAINS = tuple(json.loads(os.environ.get("SANDBOX_ALLOWED_DOMAINS", "[]")))
READ_PREFIXES = tuple(
    os.path.realpath(os.path.abspath(prefix)).lower()
    for prefix in (
        sys.prefix,
        sys.base_prefix,
        *os.environ.get("SANDBOX_SITE_PACKAGES", "").split(os.pathsep),
        *os.environ.get("SANDBOX_READ_DIRS", "").split(os.pathsep),
    )
    if prefix
)


def _inside(path, prefixes):
    try:
        full = os.path.realpath(os.path.abspath(os.fsdecode(path))).lower()
    except (TypeError, ValueError, OSError):
        return False
    return any(full == prefix or full.startswith(prefix + os.sep) for prefix in prefixes)


def _check_read(path, operation):
    if not _inside(path, (WORK_DIR, *READ_PREFIXES)):
        raise PermissionError(f"沙盒禁止读取 work_dir/允许目录之外的文件 ({operation}): {path}")


def _check_write(path, operation):
    if not _inside(path, (WORK_DIR,)):
        raise PermissionError(f"沙盒禁止在 work_dir 之外修改文件 ({operation}): {path}")


def _audit(event, args):
    if event == "import":
        module_name = str(args[0]) if args else ""
        if module_name.split(".")[0] in ("ctypes", "winreg"):
            raise PermissionError(f"沙盒禁止导入模块: {module_name}")
        return
    if event == "open":
        path = args[0]
        if isinstance(path, int):
            return
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else 0
        writing = isinstance(mode, str) and any(flag in mode for flag in ("w", "a", "x", "+"))
        if isinstance(flags, int):
            writing = writing or bool(
                flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            )
        if writing:
            _check_write(path, event)
        else:
            _check_read(path, event)
        return
    if event in ("os.listdir", "os.scandir"):
        path = args[0] if args else "."
        if not isinstance(path, int):
            _check_read(path, event)
        return
    if event == "os.chdir":
        path = args[0] if args else "."
        _check_read(path, event)
        return
    if event in (
        "os.mkdir",
        "os.rmdir",
        "os.remove",
        "os.unlink",
        "os.chmod",
        "os.chown",
        "os.utime",
        "os.truncate",
        "os.mkfifo",
        "os.mknod",
    ):
        path = args[0] if args else ""
        _check_write(path, event)
        return
    if event in ("os.rename", "os.replace"):
        if len(args) < 2:
            raise PermissionError("沙盒文件重命名参数不完整")
        _check_write(args[0], event)
        _check_write(args[1], event)
        return
    if event == "os.link":
        if len(args) < 2:
            raise PermissionError("沙盒硬链接参数不完整")
        _check_read(args[0], event)
        _check_write(args[1], event)
        return
    if event == "os.symlink":
        if len(args) < 2:
            raise PermissionError("沙盒符号链接参数不完整")
        _check_read(args[0], event)
        _check_write(args[1], event)
        return
    if event in ("os.startfile", "os.add_dll_directory"):
        raise PermissionError(f"沙盒禁止操作: {event}")
    if event in (
        "subprocess.Popen",
        "os.system",
        "os.spawn",
        "os.posix_spawn",
        "os.exec",
        "os.fork",
        "os.forkpty",
    ):
        raise PermissionError("沙盒禁止创建子进程")
    if event == "os.kill":
        raise PermissionError("沙盒禁止向进程发送信号")
    if event.startswith("ctypes."):
        raise PermissionError("沙盒禁止使用 ctypes")
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname"):
        address = args[1] if event == "socket.connect" else (args[0] if args else None)
        if isinstance(address, tuple) and address:
            host = address[0]
            port = address[1] if len(address) > 1 else None
        else:
            host, port = address, None
        host_text = str(host) if host is not None else ""
        if host_text in ALLOWED_DOMAINS:
            return
        if host_text in ("127.0.0.1", "localhost") and port == 18791:
            return
        raise PermissionError(f"沙盒禁止访问网络: {host_text}:{port}")


sys.addaudithook(_audit)

with open(sys.argv[1], "r", encoding="utf-8") as handle:
    source = handle.read()
with open(sys.argv[2], "r", encoding="utf-8") as handle:
    params = json.load(handle)

namespace = {"__name__": "__sandbox_tool__", "__file__": sys.argv[1]}
try:
    exec(compile(source, sys.argv[1], "exec"), namespace)
    runner = namespace.get("run")
    if callable(runner):
        result = runner(params)
    elif "result" in namespace:
        result = namespace["result"]
    else:
        result = {"status": "ok"}
except MemoryError:
    print("__SANDBOX_RESULT__" + json.dumps({"__error__": "MemoryError"}, ensure_ascii=False))
    sys.exit(3)
except BaseException:
    traceback.print_exc()
    sys.exit(1)

print("__SANDBOX_RESULT__" + json.dumps(result, ensure_ascii=False, default=str))
'''


class SandboxError(RuntimeError):
    """沙盒创建/绑定失败或执行异常（绝不静默降级）。"""


class SandboxTimeoutError(SandboxError):
    """超过墙钟上限被强制终止。"""


class SandboxMemoryError(SandboxError):
    """触发 Job Object 内存限制。"""


@dataclass(frozen=True)
class SandboxLimits:
    memory_mb: int = 128
    job_memory_mb: int = 256
    cpu_seconds: int = 5
    wall_seconds: float = 10.0
    active_processes: int = 1
    allowed_domains: tuple[str, ...] = ()

    def validate(self) -> None:
        if self.memory_mb <= 0 or self.job_memory_mb <= 0:
            raise SandboxError("内存上限必须为正数")
        if self.cpu_seconds <= 0 or self.wall_seconds <= 0:
            raise SandboxError("CPU/墙钟上限必须为正数")
        if self.active_processes != 1:
            raise SandboxError("active_processes 必须为 1（禁止工具再派生进程）")


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def _resume_main_thread(pid: int) -> None:
    """枚举目标进程主线程并 ResumeThread（子进程以 CREATE_SUSPENDED 启动）。"""

    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snapshot == -1:
        raise SandboxError("创建线程快照失败，无法恢复子进程")
    entry = _ThreadEntry()
    entry.dwSize = ctypes.sizeof(_ThreadEntry)
    resumed = False
    try:
        if not kernel32.Thread32First(snapshot, ctypes.byref(entry)):
            raise SandboxError("枚举线程失败，无法恢复子进程")
        while True:
            if entry.th32OwnerProcessID == pid:
                handle = kernel32.OpenThread(0x0002, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                if not handle:
                    raise SandboxError("打开子进程主线程失败")
                try:
                    if kernel32.ResumeThread(handle) == 0xFFFFFFFF:
                        raise SandboxError("ResumeThread 失败")
                    resumed = True
                finally:
                    kernel32.CloseHandle(handle)
                break
            if not kernel32.Thread32Next(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    if not resumed:
        raise SandboxError("未找到子进程主线程")


def _create_job(limits: SandboxLimits) -> Any:
    if win32job is None:
        raise SandboxError("pywin32 不可用，拒绝在无 Job Object 的情况下执行代码")
    try:
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        flags = (
            JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | JOB_OBJECT_LIMIT_PROCESS_TIME
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_JOB_MEMORY
            | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        )
        info["BasicLimitInformation"]["LimitFlags"] = flags
        info["BasicLimitInformation"]["PerProcessUserTimeLimit"] = int(limits.cpu_seconds * 10_000_000)
        info["BasicLimitInformation"]["ActiveProcessLimit"] = limits.active_processes
        info["ProcessMemoryLimit"] = int(limits.memory_mb) * 1024 * 1024
        info["JobMemoryLimit"] = int(limits.job_memory_mb) * 1024 * 1024
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        return job
    except Exception as exc:  # noqa: BLE001 - 绑定失败必须拒绝执行
        raise SandboxError(f"创建/配置 Job Object 失败: {type(exc).__name__}: {exc}") from exc


def _assign_job(job: Any, pid: int) -> None:
    if win32job is None or win32api is None:
        raise SandboxError("pywin32 不可用，拒绝在无 Job Object 的情况下执行代码")
    handle = None
    try:
        handle = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid
        )
        win32job.AssignProcessToJobObject(job, handle)
    except Exception as exc:  # noqa: BLE001
        raise SandboxError(f"绑定进程到 Job Object 失败: {type(exc).__name__}: {exc}") from exc
    finally:
        if handle is not None:
            win32api.CloseHandle(handle)


class SandboxRunner:
    def __init__(
        self,
        python_executable: str | None = None,
        *,
        default_limits: SandboxLimits | None = None,
        read_roots: tuple[Path, ...] = (),
    ) -> None:
        # venv 的 python.exe 在 Windows 上可能是“重定向器”，它会再派生真正的解释器；
        # Job Object 的 ActiveProcessLimit=1 会阻止这次派生，因此直接使用基础解释器。
        base_executable = getattr(sys, "_base_executable", None)
        self.python_executable = python_executable or (base_executable if base_executable else sys.executable)
        self.default_limits = default_limits or SandboxLimits()
        self.read_roots = tuple(Path(root).resolve() for root in read_roots)

    async def run(
        self,
        code: str,
        work_dir: Path,
        params: dict[str, Any] | None = None,
        limits: SandboxLimits | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._run_sync, code, Path(work_dir), params or {}, limits or self.default_limits)

    def _run_sync(
        self,
        code: str,
        work_dir: Path,
        params: dict[str, Any],
        limits: SandboxLimits,
    ) -> dict[str, Any]:
        limits.validate()
        work_dir = work_dir.resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        code_path = work_dir / "_sandbox_code.py"
        params_path = work_dir / "_sandbox_params.json"
        runner_path = work_dir / "_sandbox_runner.py"
        code_path.write_text(code, encoding="utf-8")
        params_path.write_text(json.dumps(params, ensure_ascii=False), encoding="utf-8")
        runner_path.write_text(RUNNER_SOURCE, encoding="utf-8")

        job = _create_job(limits)
        process: subprocess.Popen[str] | None = None
        try:
            site_packages = [
                path
                for path in (sys.path if hasattr(sys, "path") else [])
                if path.endswith(("site-packages", "dist-packages"))
            ]
            environment = {
                key: value
                for key, value in os.environ.items()
                if not any(marker in key.upper() for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD"))
            }
            environment.update(
                {
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONUTF8": "1",
                    "SANDBOX_ALLOWED_DOMAINS": json.dumps(list(limits.allowed_domains)),
                    "SANDBOX_SITE_PACKAGES": os.pathsep.join(site_packages),
                    "SANDBOX_READ_DIRS": os.pathsep.join(str(path) for path in self.read_roots),
                    "PATH": os.environ.get("PATH", ""),
                    "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
                }
            )
            if site_packages:
                environment["PYTHONPATH"] = os.pathsep.join(site_packages)
            process = subprocess.Popen(
                [self.python_executable, str(runner_path), str(code_path), str(params_path)],
                cwd=str(work_dir),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW,
            )
            try:
                _assign_job(job, process.pid)
                _resume_main_thread(process.pid)
            except Exception:
                if win32job is not None:
                    try:
                        win32job.TerminateJobObject(job, 1)
                    except Exception:  # noqa: BLE001
                        LOGGER.debug("终止 Job Object 失败（进程可能已退出）")
                process.kill()
                process.wait(timeout=10)
                raise
            try:
                stdout, stderr = process.communicate(timeout=limits.wall_seconds)
            except subprocess.TimeoutExpired as exc:
                self._terminate(job, process)
                raise SandboxTimeoutError(f"沙盒执行超过墙钟上限 {limits.wall_seconds}s，已强制终止进程树") from exc
            finally:
                self._terminate(job, process, close_only=True)
        finally:
            self._close_job(job)

        result = self._parse(stdout or "", process.returncode)
        if "MemoryError" in (stderr or ""):
            raise SandboxMemoryError("沙盒进程触发内存上限（MemoryError）")
        if result is None:
            raise SandboxError(
                f"沙盒进程异常退出(exit={process.returncode}): {(stderr or '')[-800:]}"
            )
        if isinstance(result, dict) and result.get("__error__") == "MemoryError":
            raise SandboxMemoryError("沙盒进程内存分配失败（MemoryError）")
        return result

    @staticmethod
    def _parse(stdout: str, returncode: int | None) -> Any:
        for line in reversed(stdout.splitlines()):
            if line.startswith(RESULT_MARKER):
                try:
                    return json.loads(line[len(RESULT_MARKER) :])
                except json.JSONDecodeError:
                    return None
        return None

    @staticmethod
    def _terminate(job: Any, process: subprocess.Popen[str], *, close_only: bool = False) -> None:
        if win32job is not None:
            try:
                win32job.TerminateJobObject(job, 1)
            except Exception:  # noqa: BLE001 - 进程可能已自然退出
                LOGGER.debug("终止 Job Object 失败（进程可能已自然退出）")
        if not close_only and process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()

    @staticmethod
    def _close_job(job: Any) -> None:
        if job is None:
            return
        if win32api is not None:
            try:
                win32api.CloseHandle(job)
                return
            except Exception:  # noqa: BLE001
                LOGGER.debug("关闭 Job 句柄失败")
        if win32job is not None:
            close = getattr(win32job, "CloseHandle", None)
            if callable(close):
                try:
                    close(job)
                except Exception:  # noqa: BLE001
                    LOGGER.debug("关闭 Job 句柄失败")


__all__ = [
    "RESULT_MARKER",
    "RUNNER_SOURCE",
    "SandboxError",
    "SandboxLimits",
    "SandboxMemoryError",
    "SandboxRunner",
    "SandboxTimeoutError",
]
