"""dsh-pet 兼容适配记录。

当 dsh-pet 的 HTTP 接口不支持实现文档里描述的字段/参数时，桥接层会做兼容映射，
并把映射方式持久化到 ``runtime_data/desktop_pet_compat.json``，同时写一条日志，
便于后续排查与升级 dsh-pet 时对齐。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("desktop_pet.compat")
_LOCK = threading.Lock()


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def compat_log_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path)
    env_path = os.environ.get("DSH_DESKTOP_PET_COMPAT_LOG")
    if env_path:
        return Path(env_path)
    return project_root() / "runtime_data" / "desktop_pet_compat.json"


def record_compat(
    key: str,
    detail: str,
    *,
    path: str | Path | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """记录一条兼容适配说明（相同 key+detail 不重复落盘）。"""

    entry: dict[str, Any] = {"key": key, "detail": str(detail), "updated_at": int(time.time())}
    if extra:
        entry.update(extra)
    target = compat_log_path(path)
    with _LOCK:
        data: dict[str, Any] = {"notes": {}}
        try:
            if target.is_file():
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("notes"), dict):
                    data = raw
        except (OSError, ValueError):
            data = {"notes": {}}
        notes = data.setdefault("notes", {})
        previous = notes.get(key)
        if (
            isinstance(previous, dict)
            and previous.get("detail") == entry["detail"]
            and all(previous.get(k) == entry.get(k) for k in entry if k != "updated_at")
        ):
            return previous
        notes[key] = entry
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, target)
        except OSError as exc:  # pragma: no cover - 磁盘异常只告警，不影响主流程
            LOGGER.warning("写入桌宠兼容适配记录失败(%s): %s", target, exc)
    LOGGER.warning("dsh-pet 兼容适配 [%s]: %s", key, detail)
    return entry


__all__ = ["compat_log_path", "project_root", "record_compat"]
