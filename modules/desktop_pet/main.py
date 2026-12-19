"""桌宠 SDK 进程入口（兼容入口）。

实现已迁移到 :mod:`modules.desktop_pet.pet_module`：
- 对外注册 ``module_id = "desktop_pet"`` 与 11 个标准动作；
- 通过 ``dsh-pet`` 本机 HTTP 控制面驱动桌宠；
- 旧动作名（desktop_play_animation / desktop_sleep / desktop_note_* 等）已不再注册。

本文件仅保留 ``python -m modules.desktop_pet.main`` 与旧导入路径
``from modules.desktop_pet.main import DesktopPetService`` 的兼容性。
"""

from __future__ import annotations

from .desktop_menu_registry import DesktopMenuRegistry
from .pet_module import ACTION_SPECS, DesktopPetService, MODULE_NAME, main, project_root

__all__ = ["ACTION_SPECS", "DesktopMenuRegistry", "DesktopPetService", "MODULE_NAME", "main", "project_root"]

if __name__ == "__main__":
    raise SystemExit(main())
