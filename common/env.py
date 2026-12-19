"""极简 .env 加载：项目根目录的 KEY=VALUE 写入进程环境（不覆盖已有变量）。"""

from __future__ import annotations

import os
from pathlib import Path


def sanitize_proxy_env() -> None:
    """修正 NO_PROXY 中 [::1] 等不被 httpx 接受的写法，并在大小写键之间同步。"""

    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw:
            continue
        entries: list[str] = []
        for item in raw.split(","):
            value = item.strip()
            if value == "[::1]":
                value = "::1"
            if value and value not in entries:
                entries.append(value)
        cleaned = ",".join(entries)
        os.environ["NO_PROXY"] = cleaned
        os.environ["no_proxy"] = cleaned
        return


def load_env_file(path: str | Path) -> dict[str, str]:
    target = Path(path)
    loaded: dict[str, str] = {}
    sanitize_proxy_env()
    if not target.is_file():
        return loaded
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        os.environ.setdefault(key, value)
        loaded[key] = value
    return loaded


__all__ = ["load_env_file", "sanitize_proxy_env"]
