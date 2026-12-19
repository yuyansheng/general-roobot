"""Windows 控制台/管道编码统一：把 stdout/stderr 显式切到 UTF-8。

Windows 下 stdout 被重定向到管道或文件时，Python 默认使用系统 ANSI 代码页（GBK），
中文日志会写成 GBK 字节；日志采集端按 UTF-8 解码就出现乱码。所有进程入口在
``logging.basicConfig`` 之前调用本函数，保证日志与子进程输出统一为 UTF-8。
"""

from __future__ import annotations

import os
import sys


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")


__all__ = ["configure_stdio"]
