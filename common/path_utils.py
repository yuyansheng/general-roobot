"""Windows 路径与 UTF-8 读写封装。

只提供纯工具函数，不包含任何进程状态或业务逻辑，所有进程都可以安全 import。

关键约束（对应实现方案 1.1.3 铁律 13）：
- Windows 下所有文本读写显式使用 ``encoding="utf-8"``，绝不依赖系统默认代码页（GBK）。
- 所有入库路径统一归一化为正斜杠相对路径；任何落盘操作前先解析真实绝对路径，
  并校验其严格位于允许的根目录内，防止 ``..``、符号链接与目录联接逃逸。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import Iterable

_WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class PathSecurityError(ValueError):
    """路径越权或格式非法。"""


def project_root() -> Path:
    """返回工程根目录（可用 DSH_PROJECT_ROOT 覆盖，测试时便于隔离）。"""

    override = os.environ.get("DSH_PROJECT_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def normalize_rel_path(rel_path: str | Path) -> str:
    """把外部传入的相对路径归一化为正斜杠形式，并做安全校验。

    拒绝：绝对路径、盘符、UNC、``..`` 段、空段、盘符冒号、Windows 保留设备名与控制字符。
    """

    if isinstance(rel_path, Path):
        rel_path = str(rel_path)
    if not isinstance(rel_path, str):
        raise PathSecurityError(f"路径必须是字符串: {rel_path!r}")
    if rel_path == "":
        raise PathSecurityError("路径不能为空")
    if "\x00" in rel_path:
        raise PathSecurityError("路径不能包含 NUL 字符")

    unified = rel_path.replace("\\", "/")
    # 绝对路径、盘符（C:）与 UNC（//server/share）一律拒绝。
    if unified.startswith("/"):
        raise PathSecurityError(f"禁止绝对路径: {rel_path!r}")
    if len(unified) >= 2 and unified[1] == ":":
        raise PathSecurityError(f"禁止带盘符的路径: {rel_path!r}")
    if ":" in unified:
        raise PathSecurityError(f"路径不能包含冒号（盘符/备用数据流）: {rel_path!r}")

    parts: list[str] = []
    for part in unified.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PathSecurityError(f"路径不允许包含 '..': {rel_path!r}")
        if part.split(".")[0].lower() in _WINDOWS_RESERVED_NAMES:
            raise PathSecurityError(f"路径包含 Windows 保留设备名: {part!r}")
        parts.append(part)
    if not parts:
        raise PathSecurityError(f"路径归一化后为空: {rel_path!r}")
    return "/".join(parts)


def _resolved_root(root_dir: str | Path) -> Path:
    root = Path(root_dir).expanduser().resolve()
    if not root.exists():
        raise PathSecurityError(f"根目录不存在: {root}")
    if not root.is_dir():
        raise PathSecurityError(f"根路径不是目录: {root}")
    return root


def is_within_root(candidate: Path, root: Path) -> bool:
    """判断 candidate 是否严格位于 root 之内（含 root 本身）。"""

    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def safe_resolve_path(root_dir: str | Path, rel_path: str | Path, *, must_exist: bool = False) -> Path:
    """把相对路径解析为根目录内的真实绝对路径。

    ``Path.resolve(strict=True)`` 会展开符号链接与 Windows 目录联接（Junction），
    因此解析后的路径若仍位于 root 内，说明没有通过链接逃逸。
    """

    root = _resolved_root(root_dir)
    normalized = normalize_rel_path(rel_path)
    candidate = (root / normalized).resolve(strict=must_exist)
    if not is_within_root(candidate, root):
        raise PathSecurityError(f"路径越权: {rel_path!r} 解析到 {candidate}，不在 {root} 内")
    return candidate


def ensure_directory(path: str | Path) -> Path:
    """创建目录（含父目录）并返回绝对路径。"""

    target = Path(path).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    if not target.is_dir():
        raise PathSecurityError(f"无法创建目录（同名文件已存在）: {target}")
    return target


def read_text_utf8(path: str | Path) -> str:
    """按 UTF-8 读取文本文件。"""

    with open(Path(path), "r", encoding="utf-8", newline="") as handle:
        return handle.read()


def read_bytes(path: str | Path) -> bytes:
    with open(Path(path), "rb") as handle:
        return handle.read()


def atomic_write_bytes(path: str | Path, data: bytes) -> Path:
    """原子写二进制：同目录临时文件 + os.replace，避免半截文件。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise
    return target


def write_text_utf8(path: str | Path, text: str, *, atomic: bool = True) -> Path:
    """按 UTF-8 写文本文件（默认原子写）。"""

    data = text.encode("utf-8")
    if atomic:
        return atomic_write_bytes(path, data)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return target


def list_relative_files(root_dir: str | Path, rel_dir: str = ".", *, recursive: bool = False) -> list[str]:
    """列出目录下的文件相对路径（正斜杠），用于文件模块的列目录能力。"""

    if rel_dir in ("", ".", "./"):
        directory = _resolved_root(root_dir)
    else:
        directory = safe_resolve_path(root_dir, rel_dir, must_exist=True)
        if not directory.is_dir():
            raise PathSecurityError(f"不是目录: {rel_dir!r}")
    root = _resolved_root(root_dir)
    results: list[str] = []
    iterator: Iterable[Path] = directory.rglob("*") if recursive else directory.glob("*")
    for item in iterator:
        resolved = item.resolve()
        if resolved.is_file() and is_within_root(resolved, root):
            results.append(resolved.relative_to(root).as_posix())
    return sorted(results)


__all__ = [
    "PathSecurityError",
    "atomic_write_bytes",
    "ensure_directory",
    "is_within_root",
    "list_relative_files",
    "normalize_rel_path",
    "project_root",
    "read_bytes",
    "read_text_utf8",
    "safe_resolve_path",
    "write_text_utf8",
]
