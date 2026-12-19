"""桌宠 SDK 主模块（module_id = "desktop_pet"）。

采用「Python 桥接与观察主进程 + dsh-pet 渲染子进程」结构：
- 对外只向 hub 注册实现文档 U7 规定的 11 个标准动作；
- 通过本机回环 HTTP 控制面 ``/dsh-pet-7340/*`` 驱动 dsh-pet（port/token 从
  runtime.json 自动发现，支持环境变量/配置回退）；
- ``DesktopMenuRegistry`` 独立持久化右键菜单，dsh-pet 在线/重连时自动对账，
  后台长轮询菜单点击并转成标准 ``proto.message`` 信包推给 bot；
- 订阅 ``bot.1`` 情绪/工作状态/Token 吃白饭信包驱动 dsh-pet；
- 保留 note/todo/settings 等内部辅助方法，但不再对外注册旧动作。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import copy
import json
import logging
import mimetypes
import os
import shlex
import shutil
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from common.console import configure_stdio
from common.hub_client import HubClient
from common.packet import Packet

from .audio_player import AudioPlaybackError, LocalAudioPlayer
from .chat_proxy import ChatProxy
from .desktop_menu_registry import DesktopMenuRegistry
from .dshpet_bridge import (
    DshPetApiError,
    DshPetBridge,
    DshPetError,
    DshPetUnavailable,
    discover_endpoints,
)
from .observer import ScreenObserver
from .skin import DesktopPetSkin

LOGGER = logging.getLogger("desktop_pet.pet_module")

MODULE_NAME = "desktop_pet"


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_yaml(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置必须是映射: {path}")
    return data


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    return default


def _as_float(value: Any, field: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{field} 必须是有限数字")
    return number


def _as_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("数值参数不能是布尔值")
    try:
        return int(float(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无法解析整数: {value!r}") from exc


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _leaf_data(leaves: Any, name: str) -> Any:
    if not isinstance(leaves, dict):
        return None
    leaf = leaves.get(name)
    if isinstance(leaf, dict):
        if "data" in leaf:
            return leaf.get("data")
        return leaf
    return None


# ---------------------------------------------------------------------------
# 11 个标准动作契约
# ---------------------------------------------------------------------------

_P = lambda type_, desc, **extra: {"type": type_, "description": desc, **extra}  # noqa: E731

ACTION_SPECS: dict[str, dict[str, Any]] = {
    "desktop_say": {
        "description": "在桌面宠物头顶弹出正式说话气泡并同步显示到桌宠聊天面板，可附带表情包图片或语音音频引用。默认 anim=True 会联动说话动画；若刚点播了动作动画，想马上回复又不打断动作，请把 anim 设为 False，不要等待动画；否则说话动画可能打断当前动作（单向输出不回喂）",
        "params": {
            "type": "object",
            "properties": {
                "persona_id": _P("string", "说话的人格标识"),
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId，如 'main'）"),
                "text": _P("string", "说话文本内容"),
                "image": _P("string", "可选：桌宠表情包池内的配图名称或图片 URL"),
                "audio_ref": _P("object", "可选：voice.synthesize 返回的音频引用，如 {'type': 'attachment', 'ref': 'fh_voice_xxx'}"),
                "duration_ms": _P("integer", "可选：气泡停留毫秒数，默认 10000"),
                "anim": _P("boolean", "可选：是否联动播放说话动画，默认 True"),
            },
            "required": ["persona_id", "channel_ref", "text"],
        },
        "returns": None,
    },
    "desktop_whisper": {
        "description": "在桌面宠物头顶弹出短停留的小声嘀咕气泡，适合自言自语、跨渠道小声吐槽或观察反应（单向输出不回喂）",
        "params": {
            "type": "object",
            "properties": {
                "persona_id": _P("string", "嘀咕的人格标识"),
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
                "text": _P("string", "嘀咕文本内容"),
                "image": _P("string", "可选：配图名称或图片 URL"),
                "audio_ref": _P("object", "可选：小声嘀咕的语音文件引用 {'type': 'path', 'ref': ...}"),
                "channel_hint": _P("string", "可选：气泡样式提示（如 'whisper'）"),
            },
            "required": ["persona_id", "channel_ref", "text"],
        },
        "returns": None,
    },
    "desktop_clear_bubble": {
        "description": "立即收起并清除桌面宠物头顶当前显示的说话或嘀咕气泡（单向输出不回喂）",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
            },
            "required": ["channel_ref"],
        },
        "returns": None,
    },
    "desktop_play_anim": {
        "description": "让桌面宠物表演一段指定名称的身体动作动画（如开心、生气、吃白饭、擦玻璃、招手等），可指定朝向、是否加独占演出锁、是否等待播放完毕。播放后要马上说话时，让 desktop_say 传 anim=False 即可边播动作边弹气泡；只有确实需要等动画播完再做下一步时才传 wait=True，不要用它阻塞普通对话",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
                "name": _P("string", "动画池内的动作名称，如 开心 / 生气 / 吃白饭 / 擦玻璃 / 招手"),
                "facing": _P("string", "可选：朝向 'left' 或 'right'，不传保持当前朝向", enum=["left", "right"]),
                "wait": _P("boolean", "可选：默认 False 立即返回 started；传 True 则等待动画播完并返回回执"),
                "exclusive": _P("boolean", "可选：默认 False；传 True 则播放期间加独占锁，防止随机待机动画打断"),
            },
            "required": ["channel_ref", "name"],
        },
        "returns": {
            "type": "object",
            "properties": {
                "playback_id": _P("string", "本次点播的播放标识"),
                "status": _P("string", "播放状态：started / ended / cancelled / failed"),
                "duration_ms": _P("integer", "等待播放时的实际耗时毫秒数；wait=False 时为 0"),
            },
            "required": ["playback_id", "status", "duration_ms"],
        },
    },
    "desktop_move": {
        "description": "控制桌面宠物在屏幕上走动、弹跳或瞬移到指定的归一化坐标位置 (x, y 范围 0~1)（单向输出不回喂）",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
                "x": _P("number", "目标水平归一化坐标 0.0~1.0"),
                "y": _P("number", "目标垂直归一化坐标 0.0~1.0"),
                "mode": _P("string", "可选：移动模式 line / spring / instant，默认 line", enum=["line", "spring", "instant"]),
                "duration_ms": _P("integer", "可选：mode='line' 时的移动耗时毫秒数，默认 1500，范围 100~10000"),
            },
            "required": ["channel_ref", "x", "y"],
        },
        "returns": None,
    },
    "desktop_throw": {
        "description": "将桌面宠物按指定角度和力度发射抛掷出去，触发桌面重力抛物线与屏幕边缘反弹效果（单向输出不回喂）",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
                "angle": _P("number", "发射角度 -180~180 度：0=向右，-90=向上，90=向下"),
                "power": _P("number", "发射力度 1~20"),
            },
            "required": ["channel_ref", "angle", "power"],
        },
        "returns": None,
    },
    "desktop_set_sleep": {
        "description": "控制桌面宠物进入趴下酣睡状态或从睡眠中唤醒起床（单向输出不回喂）",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
                "sleeping": _P("boolean", "True=入睡，False=唤醒起床"),
            },
            "required": ["channel_ref", "sleeping"],
        },
        "returns": None,
    },
    "desktop_get_pose": {
        "description": "查询桌面宠物当前在屏幕上的实时归一化坐标 (x, y)、朝向、正在播放的动画状态、睡眠状态与显示器信息",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
            },
            "required": ["channel_ref"],
        },
        "returns": {
            "type": "object",
            "properties": {
                "x": _P("number", "当前水平归一化坐标 0~1"),
                "y": _P("number", "当前垂直归一化坐标 0~1"),
                "facing": _P("string", "当前朝向 left / right"),
                "state": _P("string", "当前动画/身体状态"),
                "sleeping": _P("boolean", "是否正在睡觉"),
                "monitor": _P("object", "所在显示器信息 {index, label, primary}"),
            },
            "required": ["x", "y", "facing", "state", "sleeping", "monitor"],
        },
    },
    "desktop_sense_environment": {
        "description": "按需感知或展示桌面环境与实时天气（所在城市、气温、天气现象、体感温度、昼夜时段）。平时零后台轮询零上下文占用，仅在需要了解天气或展示天气卡片气泡时调用",
        "params": {
            "type": "object",
            "properties": {
                "channel_ref": _P("string", "目标桌宠实例标识（对应 dsh-pet 的 petId）"),
                "show_bubble": _P("boolean", "可选：默认 False 仅静默返回数据；传 True 同时在桌宠头顶弹出天气卡片气泡"),
                "fresh": _P("boolean", "可选：默认 False 优先读近期缓存；传 True 强制重新联网拉取最新天气"),
            },
            "required": ["channel_ref"],
        },
        "returns": {
            "type": "object",
            "properties": {
                "region": _P("string", "省/州（查不到时为空字符串）"),
                "city": _P("string", "城市名称"),
                "temperature_c": _P("number", "当前气温（摄氏度）"),
                "apparent_temperature_c": _P("number", "体感温度（摄氏度）"),
                "weather_code": _P("integer", "WMO 天气码"),
                "weather_desc": _P("string", "天气现象描述"),
                "is_day": _P("boolean", "是否白天"),
                "time_period": _P("string", "昼夜时段"),
                "updated_at": _P("integer", "数据更新时间 epoch 秒"),
                "humidity": _P("number", "相对湿度（%）"),
                "wind_speed_kmh": _P("number", "风速（km/h）"),
                "weather": _P("object", "实时天气快照 {condition, temp_c, feels_like_c, humidity, wind_speed_kmh, code}"),
            },
            "required": [
                "region",
                "city",
                "temperature_c",
                "apparent_temperature_c",
                "weather_code",
                "weather_desc",
                "is_day",
                "time_period",
                "updated_at",
            ],
        },
    },
    "desktop_register_menu": {
        "description": "在桌宠右键菜单中注册一个自定义交互选项（写入独立持久化注册表，不依赖桌宠当前是否启动；用户点击后将作为消息发送给你）",
        "params": {
            "type": "object",
            "properties": {
                "persona_id": _P("string", "注册该菜单项的人格标识（组装层自动注入）"),
                "channel_ref": _P("string", "可选：目标桌宠实例标识，默认取模块配置的 channel_ref"),
                "item_id": _P("string", "菜单项唯一标识，如 'check_daily_report'"),
                "label": _P("string", "右键菜单上展示的文字"),
                "event_prompt": _P("string", "用户点击该菜单项时发给你的消息提示词"),
                "action_hint": _P("string", "可选：event_prompt 的兼容别名"),
                "group": _P("string", "可选：菜单分组标识，默认 'plugin'"),
                "order": _P("integer", "可选：排序权重，默认 50，越小越靠前"),
            },
            "required": ["item_id", "label", "event_prompt"],
        },
        "returns": {
            "type": "object",
            "properties": {
                "status": _P("string", "固定为 registered"),
                "item_id": _P("string", "注册的菜单项唯一标识"),
            },
            "required": ["status", "item_id"],
        },
    },
    "desktop_unregister_menu": {
        "description": "从桌宠右键菜单注册表中注销并移除一个已注册的自定义交互选项",
        "params": {
            "type": "object",
            "properties": {
                "persona_id": _P("string", "人格标识（组装层自动注入）"),
                "channel_ref": _P("string", "可选：目标桌宠实例标识"),
                "item_id": _P("string", "要移除的菜单项唯一标识"),
            },
            "required": ["item_id"],
        },
        "returns": {
            "type": "object",
            "properties": {
                "status": _P("string", "固定为 unregistered"),
                "item_id": _P("string", "被移除的菜单项唯一标识"),
            },
            "required": ["status", "item_id"],
        },
    },
}


class DesktopPetService:
    """桌宠桥接与观察主进程。"""

    def __init__(self, config: dict[str, Any], pet_config: dict[str, Any]) -> None:
        hub = config.get("hub") or {}
        self.client = HubClient(
            MODULE_NAME,
            "桌宠 SDK：11 个标准动作、独立菜单注册表、屏幕观察与情绪状态联动",
            f"ws://{hub.get('host', '127.0.0.1')}:{int(hub.get('port', 18790))}",
        )
        self.pet_config = dict(pet_config or {})
        self._root = project_root()
        self.channel_ref = str(self.pet_config.get("channel_ref") or self.pet_config.get("dsh_pet_id") or "main")
        self.owner_ref = str(self.pet_config.get("owner_ref") or "master_desktop")
        self.owner_name = str(self.pet_config.get("owner_name") or "主人")
        self.persona_id = str(self.pet_config.get("persona_id") or "")
        visible = [str(item) for item in (self.pet_config.get("personas_visible") or []) if str(item).strip()]
        if self.persona_id:
            visible = [self.persona_id]
        self.personas_visible = visible
        self.surface = str(self.pet_config.get("dsh_pet_surface") or self.pet_config.get("surface") or "desktop")
        self._bridge_timeout = float(self.pet_config.get("bridge_timeout_sec", 10.0))
        self._lock_ttl_ms = int(self.pet_config.get("lock_ttl_ms", 15000))
        self._playback_timeout_ms = int(self.pet_config.get("playback_timeout_ms", 15000))
        self._eat_anim = str(self.pet_config.get("eat_anim") or "吃白饭")
        # 公开属性便于替换/测试音频播放实现
        self.audio = LocalAudioPlayer(self._root)

        self.compat_log_path: Path | None = None
        compat_raw = self.pet_config.get("compat_log_path")
        if compat_raw:
            compat_path = Path(str(compat_raw)).expanduser()
            self.compat_log_path = compat_path if compat_path.is_absolute() else self._root / compat_path

        registry_raw = self.pet_config.get("menu_registry_path") or "runtime_data/desktop_menu_registry.json"
        registry_path = Path(str(registry_raw)).expanduser()
        if not registry_path.is_absolute():
            registry_path = self._root / registry_path
        self.registry = DesktopMenuRegistry(
            registry_path,
            channel_ref=self.channel_ref,
            compat_log_path=self.compat_log_path,
        )

        self.skin = DesktopPetSkin(visible)
        self.observer = ScreenObserver(self.client, self.skin, "desktop_pet.1")
        self._protocol_id: str | None = None
        self._chat_proxy: ChatProxy | None = None
        self._chat_proxy_port = int(
            self.pet_config.get("bridge_callback_port")
            or self.pet_config.get("chat_proxy_port")
            or 18795
        )

        self._endpoint_bridges: dict[tuple[str, str], DshPetBridge] = {}
        self.bridge: DshPetBridge | None = None
        self._online = False
        self._bridge_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._background: set[asyncio.Task[Any]] = set()
        self._bg_task: asyncio.Task[Any] | None = None
        self._stopping = False
        self._tokens_fed: dict[str, int] = {}
        self._manual_animations: dict[str, str] = {}
        self._manual_locks: dict[str, str] = {}
        self._bubble_pace: dict[str, tuple[str, float]] = {}
        self._bubble_pace_lock = asyncio.Lock()
        self._last_errors: list[str] = []
        self._registered = False

        # dsh-pet 子进程托管：仅在显式配置 auto_start（或环境变量 DSH_PET_AUTO_START=1）
        # 且 runtime.json 发现/连接失败时，才拉起本模块自己的子进程；默认不自动拉起。
        env_auto = os.environ.get("DSH_PET_AUTO_START")
        if env_auto is not None and env_auto.strip() != "":
            self.auto_start = _as_bool(env_auto, False)
        else:
            self.auto_start = _as_bool(self.pet_config.get("auto_start"), False)
        self._auto_start_timeout = float(
            self.pet_config.get("auto_start_timeout_sec")
            or self.pet_config.get("dsh_pet_startup_timeout_sec")
            or 10.0
        )
        self._auto_start_retry_sec = float(self.pet_config.get("auto_start_retry_sec") or 5.0)
        self._shutdown_timeout = float(self.pet_config.get("auto_shutdown_timeout_sec") or 8.0)
        self._launched_process: asyncio.subprocess.Process | None = None
        self._launched_pid: int | None = None
        self._launched_at: float | None = None
        self._launched_at_wall: float | None = None
        self._last_spawn_attempt: float = 0.0
        self._spawn_failures: int = 0
        self._spawn_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _default_persona(self) -> str:
        if self.personas_visible:
            return self.personas_visible[0]
        return self.persona_id or "dafeiyu"

    def _pet_id(self, payload: dict[str, Any] | None = None) -> str:
        if payload and payload.get("channel_ref"):
            return str(payload["channel_ref"])
        return self.channel_ref or str(self.pet_config.get("dsh_pet_id") or "main")

    def _bridge_pet_id(self) -> str:
        return self._pet_id(None)

    def _make_endpoint_bridge(self, endpoint: Any) -> DshPetBridge:
        key = (str(endpoint.base_url), str(endpoint.token))
        bridge = self._endpoint_bridges.get(key)
        if bridge is None:
            bridge = DshPetBridge.from_endpoint(
                endpoint,
                pet_id=self._bridge_pet_id(),
                surface=self.surface,
                timeout=self._bridge_timeout,
            )
            self._endpoint_bridges[key] = bridge
        return bridge

    @staticmethod
    async def _probe_bridge(bridge: Any, timeout: float) -> bool:
        probe = getattr(bridge, "probe", None)
        if probe is None:
            return True
        try:
            return bool(await probe(timeout=timeout))
        except TypeError:
            try:
                return bool(await probe())
            except Exception:  # noqa: BLE001
                return False
        except Exception:  # noqa: BLE001
            return False

    async def _active_bridge(self, *, probe_timeout: float = 0.6) -> DshPetBridge | None:
        """返回当前 bridge；离线时按 runtime.json/env/config 顺序探测并切换。"""

        if self._online and self.bridge is not None:
            # dsh-pet 每次重启会生成新的 runtime token；缓存桥接仍在线时也要
            # 检查 runtime 文件，避免继续使用旧 token 导致 /anim、/broadcast 返回 403。
            try:
                endpoints = discover_endpoints(self.pet_config, self._root)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("刷新 dsh-pet 端点失败: %s", exc)
                endpoints = []
            for endpoint in endpoints:
                if (
                    endpoint.base_url == self.bridge.base_url
                    and endpoint.token
                    and endpoint.token != self.bridge.token
                ):
                    old = self.bridge
                    self.bridge = self._make_endpoint_bridge(endpoint)
                    self._online = True
                    LOGGER.info("检测到 dsh-pet token 更新，已切换桥接端点")
                    if old is not self.bridge:
                        with contextlib.suppress(Exception):
                            await old.aclose()
                    return self.bridge
            return self.bridge
        async with self._bridge_lock:
            if self._online and self.bridge is not None:
                return self.bridge
            candidates: list[DshPetBridge] = []
            if self.bridge is not None:
                candidates.append(self.bridge)
            try:
                endpoints = discover_endpoints(self.pet_config, self._root)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("发现 dsh-pet 端点失败: %s", exc)
                endpoints = []
            for endpoint in endpoints:
                bridge = self._make_endpoint_bridge(endpoint)
                if not any(bridge is existing for existing in candidates):
                    candidates.append(bridge)
            if not candidates:
                self._online = False
                return None
            for bridge in candidates:
                if await self._probe_bridge(bridge, probe_timeout):
                    if bridge is not self.bridge:
                        old = self.bridge
                        self.bridge = bridge
                        if (
                            old is not None
                            and old not in self._endpoint_bridges.values()
                            and getattr(old, "_owns_client", True)
                        ):
                            with contextlib.suppress(Exception):
                                await old.aclose()
                    self._online = True
                    return bridge
            self._online = False
            if self.bridge is None:
                self.bridge = candidates[0]
            return self.bridge

    # ------------------------------------------------------------------
    # dsh-pet 子进程托管（auto_start）
    # ------------------------------------------------------------------

    def _resolve_dsh_pet_dir(self) -> Path:
        candidates = [self.pet_config.get(key) for key in ("dsh_pet_dir", "dsh_pet_home", "pet_dir")]
        candidates.append(os.environ.get("DSH_PET_DIR"))
        for raw in candidates:
            if not raw:
                continue
            path = Path(str(raw)).expanduser()
            if not path.is_absolute():
                path = self._root / path
            return path
        return self._root / "runtime_data" / "third_party" / "dsh-pet-fork" / "dsh-pet"

    def _resolve_node_executable(self) -> str | None:
        for key in ("node_executable", "dsh_pet_node", "node_path"):
            raw = self.pet_config.get(key)
            if raw:
                path = Path(str(raw)).expanduser()
                text = str(path)
                if path.is_file():
                    return str(path)
                if not path.is_absolute():
                    candidate = self._root / path
                    if candidate.is_file():
                        return str(candidate)
                resolved = shutil.which(text)
                return resolved or text
        for key in ("DSH_PET_NODE", "NODE"):
            raw = os.environ.get(key)
            if raw:
                return shutil.which(raw) or raw
        return shutil.which("node") or shutil.which("node.exe")

    def _prepare_launch(self) -> tuple[Path, Path, list[str]]:
        dsh_dir = self._resolve_dsh_pet_dir()
        entry_raw = self.pet_config.get("dsh_pet_entry") or "lib/standalone.js"
        entry = Path(str(entry_raw)).expanduser()
        if not entry.is_absolute():
            entry = dsh_dir / entry
        args_raw = self.pet_config.get("dsh_pet_args")
        if args_raw is None:
            args_raw = self.pet_config.get("auto_start_args") or []
        if isinstance(args_raw, str):
            args = shlex.split(args_raw)
        elif isinstance(args_raw, (list, tuple)):
            args = [str(item) for item in args_raw]
        else:
            args = []
        port = self.pet_config.get("dsh_pet_port") or self.pet_config.get("auto_start_port")
        if port and "--port" not in args and not any(str(item).startswith("--port=") for item in args):
            try:
                args.extend(["--port", str(int(port))])
            except (TypeError, ValueError):
                LOGGER.warning("忽略非法 dsh_pet_port=%r", port)
        if (
            _as_bool(self.pet_config.get("dsh_pet_local") or self.pet_config.get("auto_start_local"), False)
            and "--local" not in args
        ):
            args.append("--local")
        return dsh_dir, entry, args

    def _build_child_env(self) -> dict[str, str]:
        env = {str(key): str(value) for key, value in os.environ.items()}
        proxy = self.pet_config.get("chat_proxy_url") or f"http://127.0.0.1:{self._chat_proxy_port}/chat"
        env["DSH_PET_CHAT_PROXY"] = str(proxy)
        if not env.get("DEEPSEEK_API_KEY") and env.get("DSH_LLM_API_KEY"):
            # 桌宠自身余额/语音能力读取 DEEPSEEK_API_KEY；机器人工程凭据使用 DSH_LLM_API_KEY。
            env["DEEPSEEK_API_KEY"] = env["DSH_LLM_API_KEY"]
        for cfg_key, env_key in (
            ("dsh_home", "DSH_HOME"),
            ("dsh_pet_data_dir", "DSH_PET_DATA_DIR"),
            ("electron_path", "DSH_PET_ELECTRON_PATH"),
            ("dsh_pet_token", "DSH_PET_TOKEN"),
        ):
            value = self.pet_config.get(cfg_key)
            if value:
                env[env_key] = str(value)
        extra = self.pet_config.get("dsh_pet_env") or self.pet_config.get("auto_start_env")
        if isinstance(extra, dict):
            for key, value in extra.items():
                if value is not None:
                    env[str(key)] = str(value)
        return env

    async def _start_dsh_pet_process(self) -> bool:
        if self._stopping:
            return False
        async with self._spawn_lock:
            if self._launched_process is not None and self._launched_process.returncode is None:
                return True
            self._last_spawn_attempt = time.monotonic()
            dsh_dir, entry, args = self._prepare_launch()
            if not entry.is_file():
                message = f"自动拉起 dsh-pet 失败：入口不存在 {entry}（请检查 dsh_pet_dir/dsh_pet_entry 配置）"
                LOGGER.error(message)
                self._last_errors.append(message)
                self._spawn_failures += 1
                return False
            node = self._resolve_node_executable()
            if not node:
                message = "自动拉起 dsh-pet 失败：未找到 node 可执行文件（可配置 node_executable 或环境变量 DSH_PET_NODE）"
                LOGGER.error(message)
                self._last_errors.append(message)
                self._spawn_failures += 1
                return False
            env = self._build_child_env()
            log_raw = self.pet_config.get("dsh_pet_log_path")
            if log_raw:
                log_path = Path(str(log_raw)).expanduser()
                if not log_path.is_absolute():
                    log_path = self._root / log_path
            else:
                log_path = self._root / "runtime_data" / "desktop_pet" / "dsh_pet_child.log"
            log_handle: Any
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            try:
                log_handle = open(log_path, "ab")
            except OSError as exc:
                LOGGER.warning("无法打开 dsh-pet 子进程日志 %s: %s，改为丢弃子进程输出", log_path, exc)
                log_handle = asyncio.subprocess.DEVNULL
            command = [str(node), str(entry), *args]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *command,
                    cwd=str(dsh_dir),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=asyncio.subprocess.STDOUT,
                )
            except (OSError, ValueError) as exc:
                message = f"自动拉起 dsh-pet 失败（cmd={command!r}, cwd={dsh_dir}）: {type(exc).__name__}: {exc}"
                LOGGER.error(message)
                self._last_errors.append(message)
                self._spawn_failures += 1
                return False
            finally:
                if log_handle is not asyncio.subprocess.DEVNULL:
                    with contextlib.suppress(Exception):
                        log_handle.close()
            self._launched_process = proc
            self._launched_pid = proc.pid
            self._launched_at = time.monotonic()
            self._launched_at_wall = time.time()
            LOGGER.info(
                "已自动拉起 dsh-pet 子进程 pid=%s cmd=%s cwd=%s log=%s chat_proxy=%s",
                proc.pid,
                " ".join(command),
                dsh_dir,
                log_path,
                env.get("DSH_PET_CHAT_PROXY"),
            )
            return True

    async def _wait_child_online(self, proc: Any, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline and not self._stopping:
            if proc is not None and getattr(proc, "returncode", None) is not None:
                LOGGER.warning(
                    "dsh-pet 子进程在就绪前退出 pid=%s returncode=%s（详见子进程日志）",
                    getattr(proc, "pid", None),
                    proc.returncode,
                )
                return False
            await self._active_bridge(probe_timeout=min(0.3, max(0.05, deadline - time.monotonic())))
            if self._online and self.bridge is not None:
                return True
            await asyncio.sleep(0.2)
        return False

    async def _ensure_dsh_pet_started(self, *, wait: bool = True) -> bool:
        if not self.auto_start or self._stopping:
            return False
        if self._online and self.bridge is not None:
            return True
        proc = self._launched_process
        if proc is not None and proc.returncode is None:
            if not wait:
                return True
            return await self._wait_child_online(proc, self._auto_start_timeout)
        now = time.monotonic()
        backoff = self._auto_start_retry_sec * min(2 ** max(0, self._spawn_failures), 4)
        if self._last_spawn_attempt and now - self._last_spawn_attempt < backoff:
            return False
        bridge = await self._active_bridge(probe_timeout=0.4)
        if self._online and bridge is not None:
            return True
        if not await self._start_dsh_pet_process():
            return False
        if not wait:
            return True
        ok = await self._wait_child_online(self._launched_process, self._auto_start_timeout)
        if ok:
            self._spawn_failures = 0
            LOGGER.info("dsh-pet 子进程已就绪 pid=%s", self._launched_pid)
        else:
            self._spawn_failures += 1
            self._last_spawn_attempt = time.monotonic()
            LOGGER.warning(
                "等待 dsh-pet 子进程就绪超时 pid=%s timeout=%.1fs", self._launched_pid, self._auto_start_timeout
            )
        return ok

    async def ensure_dsh_pet_started(self, *, wait: bool = True) -> bool:
        """按 auto_start 配置确保 dsh-pet 在线（必要时拉起本模块自己的子进程）。"""

        return await self._ensure_dsh_pet_started(wait=wait)

    async def start_dsh_pet(self, *, wait: bool = True) -> bool:
        return await self._ensure_dsh_pet_started(wait=wait)

    async def _find_launched_endpoint(self, pid: int) -> Any | None:
        try:
            endpoints = discover_endpoints(self.pet_config, self._root)
        except Exception:  # noqa: BLE001
            return None
        for endpoint in endpoints:
            matched = bool(endpoint.pid and pid and endpoint.pid == pid)
            if not matched and not endpoint.pid and self._launched_at_wall:
                try:
                    source = Path(endpoint.source)
                    matched = source.is_file() and source.stat().st_mtime >= self._launched_at_wall - 1.0
                except OSError:
                    matched = False
            if not matched:
                continue
            bridge = self._make_endpoint_bridge(endpoint)
            if await self._probe_bridge(bridge, 0.6):
                return endpoint
        return None

    async def _stop_launched_dsh_pet(self) -> None:
        """仅关闭本模块自己拉起的 dsh-pet 子进程；不触碰用户手动启动的进程。"""

        proc = self._launched_process
        pid = self._launched_pid
        self._launched_process = None
        if proc is None:
            return
        if proc.returncode is not None:
            LOGGER.info("自拉起的 dsh-pet 子进程此前已退出 pid=%s returncode=%s", pid, proc.returncode)
            self._launched_pid = None
            return
        endpoint = await self._find_launched_endpoint(pid or 0)
        if endpoint is not None:
            bridge = self._make_endpoint_bridge(endpoint)
            ok = await bridge.shutdown(timeout=min(5.0, max(0.5, self._shutdown_timeout)))
            LOGGER.info(
                "请求自拉起的 dsh-pet 子进程优雅退出 pid=%s endpoint=%s ok=%s", pid, endpoint.base_url, ok
            )
        try:
            await asyncio.wait_for(proc.wait(), timeout=max(0.5, self._shutdown_timeout if endpoint is not None else 1.0))
        except asyncio.TimeoutError:
            LOGGER.warning("dsh-pet 子进程未在超时内优雅退出，发送 terminate pid=%s", pid)
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                LOGGER.warning("dsh-pet 子进程 terminate 后仍未退出，发送 kill pid=%s", pid)
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
        LOGGER.info("自拉起的 dsh-pet 子进程已关闭 pid=%s returncode=%s", pid, proc.returncode)
        self._launched_pid = None

    # ------------------------------------------------------------------
    # hub 注册
    # ------------------------------------------------------------------

    def register(self) -> None:
        if self._registered:
            return
        for action_name, spec in self._registration_specs().items():
            handler = getattr(self, f"_handle_{action_name}")
            self.client.register_action(
                action_name,
                spec["description"],
                params=spec["params"],
                returns=spec["returns"],
            )(handler)
        self._registered = True

    @staticmethod
    def _collect_animation_names(config: dict[str, Any]) -> list[str]:
        animations = config.get("animations")
        if not isinstance(animations, dict):
            return []
        names: list[str] = []

        def add(values: Any) -> None:
            if not isinstance(values, list):
                return
            for value in values:
                if isinstance(value, str) and value.strip() and value not in names:
                    names.append(value)

        for key, value in animations.items():
            if key in ("categories", "events", "moves"):
                continue
            if isinstance(value, list):
                add(value)
        for category in animations.get("categories") or []:
            if isinstance(category, dict):
                add(category.get("actions"))
        events = animations.get("events")
        if isinstance(events, dict):
            for value in events.values():
                add(value)
        moves = animations.get("moves")
        if isinstance(moves, dict):
            for action in moves.get("actions") or []:
                if isinstance(action, dict):
                    add([action.get("name")])
        return names

    def _available_animations(self) -> list[str]:
        roots: list[Path] = []
        for value in (self.pet_config.get("dsh_pet_dir"), self.pet_config.get("dsh_pet_home")):
            if value:
                roots.append(Path(str(value)) if Path(str(value)).is_absolute() else self._root / str(value))
        roots.append(self._root / "runtime_data" / "third_party" / "dsh-pet-fork" / "dsh-pet")
        seen: set[Path] = set()
        for root in roots:
            if root in seen:
                continue
            seen.add(root)
            for relative in ("data/main-config.jsonc", "main-config.jsonc", "assets/config.jsonc"):
                path = root / relative
                if not path.exists():
                    continue
                try:
                    config = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(config, dict):
                    continue
                if "animations" not in config and isinstance(config.get("main"), dict):
                    config = config["main"]
                names = self._collect_animation_names(config)
                if names:
                    return names
        return []

    def _registration_specs(self) -> dict[str, dict[str, Any]]:
        specs = copy.deepcopy(ACTION_SPECS)
        animations = self._available_animations()
        if animations:
            play = specs["desktop_play_anim"]
            name_schema = play["params"]["properties"].get("name")
            if isinstance(name_schema, dict):
                name_schema["enum"] = animations
                name_schema["description"] = "动画池内的动作名称；可用值见本字段枚举"
            play["description"] = (
                str(play.get("description") or "")
                + "。可用动作名称以 name 字段的枚举为准，先从中选择，不要猜名字。"
            )
        return specs

    async def connect(self) -> None:
        self._stopping = False
        self.register()
        await self.client.start()
        try:
            protocol_id = await self.client.register_protocol(
                "observation",
                {"type": "object", "properties": {"kind": {}, "sensitivity": {}, "content": {}}},
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("注册观察动态协议失败，回退协议编号 desktop_pet.1")
            protocol_id = "desktop_pet.1"
        self._protocol_id = protocol_id
        self.observer.protocol_id = protocol_id
        self.client.on_protocol("bot.1", self._on_emotion)
        if self._chat_proxy is None:
            try:
                self._chat_proxy = ChatProxy(self._chat_proxy_port, asyncio.get_running_loop(), self.submit_input)
                self._chat_proxy.start()
            except OSError as exc:
                LOGGER.warning("桌宠输入代理端口 %s 不可用（%s），聊天面板输入将无法转发", self._chat_proxy_port, exc)
                self._chat_proxy = None
        if self.auto_start:
            # 仅在 runtime.json 发现/连接失败时才拉起本模块自己的 dsh-pet 子进程；
            # 已有用户手动启动的实例会被发现并直接附着，不会重复拉起。
            with contextlib.suppress(Exception):
                await self._ensure_dsh_pet_started(wait=True)
        self._start_background()
        if self.registry.count() > 0:
            # 启动时若本地已有菜单注册表，立即尝试一次上线对账（WebSocket 重连后的对账由后台循环负责）。
            with contextlib.suppress(Exception):
                await self._sync_menu_registry()

    def _start_background(self) -> None:
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._bridge_loop(), name="desktop-pet-bridge-loop")

    async def stop(self) -> None:
        self._stopping = True
        tasks = [task for task in self._background if not task.done()]
        if self._bg_task is not None and not self._bg_task.done():
            tasks.append(self._bg_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background.clear()
        self._bg_task = None
        # 只优雅关闭本模块自己拉起的 dsh-pet；用户手动启动的进程绝不触碰。
        with contextlib.suppress(Exception):
            await self._stop_launched_dsh_pet()
        for bridge in list(self._endpoint_bridges.values()):
            with contextlib.suppress(Exception):
                await bridge.aclose()
        self._endpoint_bridges.clear()
        if self.bridge is not None and getattr(self.bridge, "_owns_client", True):
            with contextlib.suppress(Exception):
                await self.bridge.aclose()
        self.bridge = None
        self._online = False
        if self._chat_proxy is not None:
            with contextlib.suppress(Exception):
                self._chat_proxy.stop()
            self._chat_proxy = None
        with contextlib.suppress(Exception):
            await self.client.stop()

    # ------------------------------------------------------------------
    # 后台：桥接探活、菜单对账与点击事件推送
    # ------------------------------------------------------------------

    async def _bridge_loop(self) -> None:
        previous_online = False
        while not self._stopping:
            try:
                if self.bridge is not None and self._online:
                    if not await self._probe_bridge(self.bridge, 1.5):
                        self._online = False
                if not self._online:
                    await self._active_bridge(probe_timeout=0.8)
                if not self._online and self.auto_start:
                    with contextlib.suppress(Exception):
                        await self._ensure_dsh_pet_started(wait=False)
                online = bool(self._online and self.bridge is not None)
                if online:
                    self._spawn_failures = 0
                if online and not previous_online:
                    await self._sync_menu_registry()
                    with contextlib.suppress(Exception):
                        await self.bridge.work_status("idle")
                previous_online = online
                if online and self.bridge is not None:
                    bridge = self.bridge
                    if self.registry.count() > 0:
                        poll_started = time.monotonic()
                        try:
                            events, need_reconcile = await self.registry.poll_events(bridge, wait_ms=10000)
                        except DshPetUnavailable as exc:
                            LOGGER.warning("桌宠菜单事件轮询断连: %s", exc)
                            self._online = False
                            await asyncio.sleep(1.0)
                            continue
                        except DshPetError as exc:
                            LOGGER.debug("桌宠菜单事件轮询失败: %s", exc)
                            await asyncio.sleep(1.0)
                            continue
                        if need_reconcile:
                            await self._sync_menu_registry()
                        for entry, pet_id in events:
                            await self._emit_menu_click(entry, pet_id)
                        # 若服务端没有真正长轮询（立即返回空事件），避免忙等刷请求。
                        if not events and not need_reconcile and time.monotonic() - poll_started < 0.2:
                            await asyncio.sleep(0.25)
                    else:
                        await asyncio.sleep(1.0)
                else:
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("桌宠桥接后台循环异常: %s", exc)
                self._online = False
                previous_online = False
                await asyncio.sleep(2.0)

    async def _sync_menu_registry(self) -> dict[str, Any]:
        async with self._sync_lock:
            bridge = await self._active_bridge(probe_timeout=0.6)
            if bridge is None or not self._online:
                return {"ok": False, "reason": "offline", "detail": "dsh-pet 离线，菜单已保存在本地注册表，待上线自动对账同步"}
            try:
                result = await self.registry.reconcile(bridge)
                LOGGER.info("桌宠菜单注册表已同步 dsh-pet: %s", result)
                return result
            except DshPetUnavailable as exc:
                self._online = False
                LOGGER.warning("桌宠菜单同步失败（dsh-pet 不可达）: %s", exc)
                return {"ok": False, "reason": "unavailable", "error": str(exc)}
            except DshPetError as exc:
                LOGGER.warning("桌宠菜单同步失败: %s", exc)
                return {"ok": False, "reason": "api-error", "error": str(exc)}

    async def sync_menu_registry(self) -> dict[str, Any]:
        """公开的对账入口（供启动/测试/重连场景显式触发）。"""

        return await self._sync_menu_registry()

    async def _emit_menu_click(self, entry: dict[str, Any], pet_id: str) -> None:
        persona_id = str(entry.get("persona_id") or self._default_persona())
        channel_ref = str(entry.get("channel_ref") or self.channel_ref)
        prompt = str(entry.get("action_hint") or entry.get("event_prompt") or entry.get("label") or "菜单项被点击")
        payload = {
            "platform": "desktop",
            "scene": "private",
            "session_id": channel_ref,
            "message_id": f"desktop-menu-{uuid.uuid4().hex}",
            "sender": {"platform": "desktop", "ref": self.owner_ref, "name": self.owner_name, "kind": "user"},
            "receiver": {"platform": "bot", "ref": persona_id, "name": persona_id, "kind": "persona"},
            "segments": [{"type": "text", "content": prompt}],
            "raw": {
                "channel_ref": channel_ref,
                "event_type": "menu_click",
                "menu_item_id": str(entry.get("item_id") or entry.get("id") or ""),
                "pet_id": str(pet_id),
                "persona_id": persona_id,
            },
        }
        try:
            await self.client.send_message("bot", payload)
        except Exception as exc:  # noqa: BLE001 - 菜单点击不因 bot 离线崩掉轮询
            LOGGER.warning("菜单点击信包发送失败（bot 可能离线）: %s", exc)

    # ------------------------------------------------------------------
    # 11 个标准动作处理器
    # ------------------------------------------------------------------

    async def _resolve_audio(self, audio_ref: Any) -> Path | None:
        if audio_ref in (None, "", {}):
            return None
        try:
            if isinstance(audio_ref, dict) and str(audio_ref.get("type") or "").lower() == "attachment":
                handle = str(audio_ref.get("ref") or "")
                if not handle:
                    raise AudioPlaybackError("attachment audio_ref 缺少文件句柄")
                info = await self.client.call_action(
                    "file", "file.info", {"handle": handle}, timeout=15.0
                )
                local_path = info.get("local_path") if isinstance(info, dict) else None
                if not isinstance(local_path, str) or not local_path:
                    raise AudioPlaybackError(f"文件模块未返回音频本地路径: {handle}")
                audio_ref = {"type": "path", "ref": local_path}
            return self.audio.resolve(audio_ref)
        except AudioPlaybackError as exc:
            self._last_errors.append(str(exc))
            raise

    @staticmethod
    def _split_image(image: Any) -> tuple[str | None, str | None]:
        if image in (None, ""):
            return None, None
        text = str(image).strip()
        if not text:
            return None, None
        lowered = text.lower()
        if lowered.startswith(("http://", "https://")):
            return None, text
        if lowered.startswith("data:"):
            return None, text
        if lowered.startswith("file:"):
            text = text[5:].lstrip("/\\")
        candidate = Path(text)
        if candidate.is_file():
            try:
                data = candidate.read_bytes()
                media_type = mimetypes.guess_type(str(candidate))[0] or "image/png"
                return None, f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"
            except OSError as exc:
                LOGGER.warning("读取桌宠配图路径失败: %s (%s)", text, exc)
                return None, None
        return text, None

    def _record_local_bubble(self, persona_id: str, text: str, image: Any, duration_ms: int, kind: str) -> None:
        bubble = {
            "persona_id": persona_id,
            "text": text,
            "image": image,
            "duration_ms": duration_ms,
            "kind": kind,
        }
        self.skin.last_bubble = bubble
        if kind == "whisper":
            self.skin.render_whisper(persona_id, text, "whisper")

    async def _handle_desktop_say(self, payload: dict[str, Any]) -> None:
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValueError("desktop_say.text 不能为空")
        persona_id = str(payload.get("persona_id") or self._default_persona())
        pet_id = self._pet_id(payload)
        duration_ms = max(0, _as_int(payload.get("duration_ms"), 10000))
        anim = _as_bool(payload.get("anim"), True)
        if self._pet_id(payload) in self._manual_animations:
            # 模型明确点播的动作正在播放时，说话只弹气泡，不联动切换说话动画。
            anim = False
        image_name, image_url = self._split_image(payload.get("image"))
        audio_path = await self._resolve_audio(payload.get("audio_ref"))
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is not None and self._online:
            try:
                await self._pace_bubble(pet_id, text)
                await bridge.broadcast(
                    text,
                    image=image_name,
                    url=image_url,
                    duration_ms=duration_ms,
                    anim=anim,
                    pet_id=pet_id,
                    lock_id=self._manual_locks.get(pet_id),
                )
                self._record_local_bubble(persona_id, text, payload.get("image"), duration_ms, "say")
            except DshPetUnavailable as exc:
                LOGGER.error("desktop_say 无法送达 dsh-pet(pet=%s): %s", pet_id, exc)
                self._last_errors.append(str(exc))
                self._record_local_bubble(persona_id, text, payload.get("image"), duration_ms, "say")
            except DshPetError as exc:
                self._last_errors.append(str(exc))
                LOGGER.error("desktop_say 执行失败: %s", exc)
                raise
        else:
            LOGGER.warning("desktop_say：dsh-pet 未配置/离线，仅记录本地气泡: %s", text)
            self._record_local_bubble(persona_id, text, payload.get("image"), duration_ms, "say")
        if audio_path is not None:
            await self.audio.play_resolved(audio_path)

    async def _handle_desktop_whisper(self, payload: dict[str, Any]) -> None:
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValueError("desktop_whisper.text 不能为空")
        persona_id = str(payload.get("persona_id") or self._default_persona())
        pet_id = self._pet_id(payload)
        image_name, image_url = self._split_image(payload.get("image"))
        audio_path = await self._resolve_audio(payload.get("audio_ref"))
        channel_hint = payload.get("channel_hint")
        if channel_hint not in (None, "", "whisper"):
            LOGGER.debug("desktop_whisper 忽略不支持的 channel_hint=%r", channel_hint)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is not None and self._online:
            try:
                await self._pace_bubble(pet_id, text)
                await bridge.broadcast(
                    text,
                    image=image_name,
                    url=image_url,
                    duration_ms=4500,
                    anim=False,
                    pet_id=pet_id,
                    lock_id=self._manual_locks.get(pet_id),
                )
                self._record_local_bubble(persona_id, text, payload.get("image"), 4500, "whisper")
            except DshPetUnavailable as exc:
                LOGGER.error("desktop_whisper 无法送达 dsh-pet(pet=%s): %s", pet_id, exc)
                self._last_errors.append(str(exc))
                self._record_local_bubble(persona_id, text, payload.get("image"), 4500, "whisper")
            except DshPetError as exc:
                self._last_errors.append(str(exc))
                LOGGER.error("desktop_whisper 执行失败: %s", exc)
                raise
        else:
            self._record_local_bubble(persona_id, text, payload.get("image"), 4500, "whisper")
        if audio_path is not None:
            await self.audio.play_resolved(audio_path)

    async def _handle_desktop_clear_bubble(self, payload: dict[str, Any]) -> None:
        pet_id = self._pet_id(payload)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is not None and self._online:
            try:
                await bridge.clear_bubble(pet_id=pet_id, lock_id=self._manual_locks.get(pet_id))
            except DshPetUnavailable as exc:
                LOGGER.error("desktop_clear_bubble 无法送达 dsh-pet(pet=%s): %s", pet_id, exc)
                self._last_errors.append(str(exc))
            except DshPetError as exc:
                self._last_errors.append(str(exc))
                LOGGER.error("desktop_clear_bubble 执行失败: %s", exc)
                raise
        self.skin.last_bubble = None
        self._bubble_pace.pop(pet_id, None)

    async def _pace_bubble(self, pet_id: str, text: str) -> None:
        """桌面气泡发送节奏：平台适配层负责，避免多条气泡瞬间互相覆盖。"""

        config = self.pet_config.get("pacing_config")
        config = config if isinstance(config, dict) else {}
        base_ms = max(0, _as_int(config.get("base_delay_ms"), 600))
        per_char_ms = max(0, _as_int(config.get("ms_per_char"), 45))
        max_ms = max(base_ms, _as_int(config.get("max_delay_ms"), 5000))
        async with self._bubble_pace_lock:
            previous = self._bubble_pace.get(pet_id)
            if previous is not None:
                previous_text, previous_at = previous
                delay_ms = min(max_ms, base_ms + len(previous_text) * per_char_ms)
                remaining = delay_ms / 1000.0 - (time.monotonic() - previous_at)
                if remaining > 0:
                    await asyncio.sleep(remaining)
            self._bubble_pace[pet_id] = (str(text), time.monotonic())

    def _playback_duration_ms(self, receipt: dict[str, Any], started_monotonic: float) -> int:
        created = receipt.get("createdAt")
        ended = receipt.get("endedAt") or receipt.get("updatedAt")
        if isinstance(created, (int, float)) and isinstance(ended, (int, float)):
            duration = int(ended - created)
            if duration >= 0:
                return duration
        return max(0, int((time.monotonic() - started_monotonic) * 1000))

    async def _release_lock_when_done(
        self,
        bridge: DshPetBridge,
        pet_id: str,
        lock_id: str,
        playback_id: str,
    ) -> None:
        try:
            deadline = time.monotonic() + max(self._lock_ttl_ms / 1000.0, 15.0)
            while time.monotonic() < deadline:
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                try:
                    receipt = await bridge.playback(
                        playback_id,
                        timeout_ms=min(remaining, 10000),
                        pet_id=pet_id,
                    )
                except DshPetError:
                    break
                status = str(receipt.get("status") or "").lower()
                if status in ("ended", "failed", "cancelled") or not status:
                    break
                await asyncio.sleep(0.3)
        finally:
            with contextlib.suppress(Exception):
                await bridge.release(lock_id, pet_id=pet_id)
            if self._manual_locks.get(pet_id) == lock_id:
                self._manual_locks.pop(pet_id, None)

    async def _watch_manual_animation(
        self,
        bridge: DshPetBridge,
        pet_id: str,
        playback_id: str,
    ) -> None:
        """等待模型点播的动作真正播完，再解除对自动动画的抑制。"""

        try:
            deadline = time.monotonic() + max(60.0, self._playback_timeout_ms / 1000.0)
            while time.monotonic() < deadline:
                remaining_ms = max(1000, min(10000, int((deadline - time.monotonic()) * 1000)))
                try:
                    receipt = await bridge.playback(
                        playback_id,
                        timeout_ms=remaining_ms,
                        pet_id=pet_id,
                    )
                except DshPetError:
                    break
                status = str(receipt.get("status") or "").lower()
                if status in ("ended", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.3)
        finally:
            if self._manual_animations.get(pet_id) == playback_id:
                self._manual_animations.pop(pet_id, None)

    def _spawn_background(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name="desktop-pet-release-lock")
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _handle_desktop_play_anim(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("desktop_play_anim.name 不能为空")
        facing = payload.get("facing")
        if facing in (None, ""):
            facing = None
        if facing not in (None, "left", "right"):
            raise ValueError("facing 只能是 left 或 right")
        wait = _as_bool(payload.get("wait"), False)
        exclusive = _as_bool(payload.get("exclusive"), False)
        pet_id = self._pet_id(payload)

        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is None:
            # 没有 dsh-pet 时的本地无头回退（便于旧的无头测试/纯观察模式）
            result = self.skin.play_animation(name)
            if not result.get("ok"):
                raise RuntimeError(str(result.get("error_message") or f"未知桌宠动作: {name}"))
            self.skin.played_animations.append(name)
            return {"playback_id": f"local-{uuid.uuid4().hex[:12]}", "status": "ended" if wait else "started", "duration_ms": 0}

        started = time.monotonic()
        lock_id: str | None = None
        keep_lock = False
        playback_id = ""
        manual_marker_set = False
        watcher_spawned = False
        try:
            if exclusive:
                lock_id = await bridge.lock(
                    self._lock_ttl_ms,
                    "bot_choreography",
                    pet_id=pet_id,
                )
                self._manual_locks[pet_id] = lock_id
            result = await bridge.anim(
                name,
                facing=facing,
                pet_id=pet_id,
                lock_id=lock_id,
                wake=True,
            )
            playback_id = str(result.get("playbackId") or result.get("playback_id") or "")
            if playback_id:
                self._manual_animations[pet_id] = playback_id
                manual_marker_set = True
            if not wait:
                if exclusive and lock_id and playback_id:
                    keep_lock = True
                    self._spawn_background(
                        self._release_lock_when_done(bridge, pet_id, lock_id, playback_id)
                    )
                elif lock_id:
                    with contextlib.suppress(Exception):
                        await bridge.release(lock_id, pet_id=pet_id)
                    lock_id = None
                if playback_id:
                    self._spawn_background(
                        self._watch_manual_animation(bridge, pet_id, playback_id)
                    )
                    watcher_spawned = True
                return {"playback_id": playback_id, "status": "started", "duration_ms": 0}
            if not playback_id:
                return {
                    "playback_id": "",
                    "status": "ended",
                    "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
                }
            receipt = await bridge.playback(
                playback_id,
                timeout_ms=self._playback_timeout_ms,
                pet_id=pet_id,
            )
            status = str(receipt.get("status") or ("ended" if receipt.get("ok") is not False else "failed"))
            duration_ms = self._playback_duration_ms(receipt, started)
            return {"playback_id": playback_id, "status": status, "duration_ms": duration_ms}
        finally:
            if (
                manual_marker_set
                and playback_id
                and self._manual_animations.get(pet_id) == playback_id
                and (wait or not watcher_spawned)
            ):
                self._manual_animations.pop(pet_id, None)
            if lock_id and not keep_lock:
                with contextlib.suppress(Exception):
                    await bridge.release(lock_id, pet_id=pet_id)
                if self._manual_locks.get(pet_id) == lock_id:
                    self._manual_locks.pop(pet_id, None)

    async def _handle_desktop_move(self, payload: dict[str, Any]) -> None:
        x = _clamp(_as_float(payload.get("x"), "x"), 0.0, 1.0)
        y = _clamp(_as_float(payload.get("y"), "y"), 0.0, 1.0)
        mode = str(payload.get("mode") or "line").strip().lower()
        if mode not in ("line", "spring", "instant"):
            raise ValueError("mode 只能是 line / spring / instant")
        duration_ms = _clamp(float(_as_int(payload.get("duration_ms"), 1500)), 100.0, 10000.0)
        pet_id = self._pet_id(payload)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is None:
            LOGGER.warning("desktop_move：未配置 dsh-pet 桥接，忽略移动指令 x=%s y=%s", x, y)
            return
        await bridge.position(x, y, mode, int(duration_ms), pet_id=pet_id)

    async def _handle_desktop_throw(self, payload: dict[str, Any]) -> None:
        angle = _clamp(_as_float(payload.get("angle"), "angle"), -180.0, 180.0)
        power = _clamp(_as_float(payload.get("power"), "power"), 1.0, 20.0)
        pet_id = self._pet_id(payload)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is None:
            LOGGER.warning("desktop_throw：未配置 dsh-pet 桥接，忽略抛掷指令 angle=%s power=%s", angle, power)
            return
        await bridge.throw(angle, power, pet_id=pet_id)

    async def _handle_desktop_set_sleep(self, payload: dict[str, Any]) -> None:
        sleeping = _as_bool(payload.get("sleeping"), False)
        pet_id = self._pet_id(payload)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is None:
            LOGGER.warning("desktop_set_sleep：未配置 dsh-pet 桥接，忽略 sleeping=%s", sleeping)
            return
        if sleeping:
            await bridge.sleep(pet_id=pet_id)
        else:
            await bridge.wake(pet_id=pet_id)

    async def _handle_desktop_get_pose(self, payload: dict[str, Any]) -> dict[str, Any]:
        pet_id = self._pet_id(payload)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is None:
            raise RuntimeError("未发现 dsh-pet 控制面：请确认 dsh-pet 已启动并生成 runtime.json，或配置 DSH_PET_URL/DSH_PET_PORT")
        pose: dict[str, Any] = {}
        try:
            pose = await bridge.pose(pet_id)
        except DshPetApiError as exc:
            if exc.reason not in ("pose-unavailable", "unsupported"):
                raise
            LOGGER.debug("dsh-pet /pose 暂时无实况(%s)，尝试从 /state 回退", exc.reason)
        state: dict[str, Any] = {}
        try:
            state = await bridge.state()
        except DshPetError:
            state = {}
        pets = state.get("pets") if isinstance(state, dict) else None
        leaves = pets.get(pet_id) if isinstance(pets, dict) else None
        sleep_data = _leaf_data(leaves, "sleep") or {}
        anim_data = _leaf_data(leaves, "anim") or {}
        position_data = _leaf_data(leaves, "position") or {}
        sleeping = pose.get("sleeping")
        if not isinstance(sleeping, bool):
            sleeping = bool(sleep_data.get("sleeping", False)) if isinstance(sleep_data, dict) else False
        if pose.get("x") is None and isinstance(position_data, dict):
            pose["x"] = position_data.get("x")
            pose["y"] = position_data.get("y")
        if pose.get("x") is None or pose.get("y") is None:
            raise DshPetApiError(
                "无法获取桌宠实时姿态：/pose 无可用快照且 /state 无位置信息",
                reason="pose-unavailable",
                data=pose,
            )
        state_text = pose.get("state")
        if not isinstance(state_text, str) or not state_text:
            if sleeping:
                state_text = "sleeping"
            elif isinstance(anim_data, dict) and (anim_data.get("name") or anim_data.get("url")):
                state_text = f"action:{anim_data.get('name') or anim_data.get('url')}"
            else:
                state_text = "idle"
        monitor = pose.get("monitor")
        if not isinstance(monitor, dict):
            monitor = {"index": 0, "label": "", "primary": True}
        facing = pose.get("facing")
        if facing not in ("left", "right"):
            facing = "left"
        return {
            "x": round(float(pose["x"]), 6),
            "y": round(float(pose["y"]), 6),
            "facing": str(facing),
            "state": str(state_text),
            "sleeping": bool(sleeping),
            "monitor": monitor,
        }

    @staticmethod
    def _first_value(*values: Any) -> Any:
        for value in values:
            if value is None or value == "":
                continue
            return value
        return None

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if isinstance(value, bool) or value is None or value == "":
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number == number and number not in (float("inf"), float("-inf")) else None

    def _normalize_environment(self, raw: dict[str, Any]) -> dict[str, Any]:
        weather = raw.get("weather") if isinstance(raw.get("weather"), dict) else {}
        city = str(self._first_value(raw.get("city"), weather.get("city"), raw.get("weather_city")) or "")
        region = str(raw.get("region") or "")
        temp = self._to_float(
            self._first_value(
                raw.get("temperature_c"),
                weather.get("temp_c"),
                weather.get("temperatureC"),
                raw.get("temperatureC"),
                raw.get("temp_c"),
            )
        )
        apparent = self._to_float(
            self._first_value(
                raw.get("apparent_temperature_c"),
                weather.get("feels_like_c"),
                weather.get("apparentC"),
                raw.get("apparentC"),
            )
        )
        humidity = self._to_float(
            self._first_value(
                raw.get("humidity"),
                weather.get("humidity"),
                weather.get("humidityPercent"),
                raw.get("humidityPercent"),
            )
        )
        wind = self._to_float(
            self._first_value(
                raw.get("wind_speed_kmh"),
                weather.get("wind_speed_kmh"),
                weather.get("windKph"),
                raw.get("windKph"),
            )
        )
        code_val = self._first_value(raw.get("weather_code"), weather.get("code"), raw.get("code"))
        try:
            weather_code = int(float(code_val)) if code_val is not None else 0
        except (TypeError, ValueError):
            weather_code = 0
        desc = str(
            self._first_value(
                raw.get("weather_desc"),
                weather.get("condition"),
                weather.get("summary"),
                raw.get("summary"),
                raw.get("condition"),
            )
            or ""
        )
        observed_raw = self._first_value(
            raw.get("updated_at"), raw.get("updatedAt"), raw.get("ts"), weather.get("observedAt")
        )
        hour: int | None = None
        updated_at: int | None = None
        if isinstance(observed_raw, (int, float)) and not isinstance(observed_raw, bool):
            updated_at = int(observed_raw)
        elif isinstance(observed_raw, str) and observed_raw.strip():
            try:
                parsed = datetime.fromisoformat(observed_raw.strip().replace("Z", "+00:00"))
                updated_at = int(parsed.timestamp())
                hour = parsed.hour
            except ValueError:
                updated_at = None
        if updated_at is None:
            updated_at = int(time.time())
        if hour is None:
            hour = time.localtime(updated_at).tm_hour
        is_day_raw = raw.get("is_day")
        if isinstance(is_day_raw, bool):
            is_day = is_day_raw
        else:
            is_day = 6 <= hour < 18
        period = str(raw.get("time_period") or "").strip()
        if not period:
            if hour < 5:
                period = "night"
            elif hour < 8:
                period = "dawn"
            elif hour < 11:
                period = "morning"
            elif hour < 13:
                period = "noon"
            elif hour < 18:
                period = "afternoon"
            elif hour < 22:
                period = "evening"
            else:
                period = "night"
        temp_value = temp if temp is not None else 0.0
        apparent_value = apparent if apparent is not None else temp_value
        humidity_value = humidity if humidity is not None else 0.0
        wind_value = wind if wind is not None else 0.0
        return {
            "region": region,
            "city": city,
            "temperature_c": temp_value,
            "apparent_temperature_c": apparent_value,
            "weather_code": weather_code,
            "weather_desc": desc,
            "is_day": is_day,
            "time_period": period,
            "updated_at": updated_at,
            "humidity": humidity_value,
            "wind_speed_kmh": wind_value,
            "weather": {
                "condition": desc,
                "temp_c": temp_value,
                "feels_like_c": apparent_value,
                "humidity": humidity_value,
                "wind_speed_kmh": wind_value,
                "code": weather_code,
            },
        }

    async def _handle_desktop_sense_environment(self, payload: dict[str, Any]) -> dict[str, Any]:
        show_bubble = _as_bool(payload.get("show_bubble"), False)
        fresh = _as_bool(payload.get("fresh"), False)
        pet_id = self._pet_id(payload)
        bridge = await self._active_bridge(probe_timeout=0.5)
        if bridge is None:
            raise RuntimeError("未发现 dsh-pet 控制面：无法查询环境天气")
        raw = await bridge.environment(show_bubble=show_bubble, fresh=fresh, pet_id=pet_id)
        return self._normalize_environment(raw if isinstance(raw, dict) else {})

    async def _handle_desktop_register_menu(self, payload: dict[str, Any]) -> dict[str, Any]:
        item_id = str(payload.get("item_id") or "").strip()
        label = str(payload.get("label") or "").strip()
        if not item_id:
            raise ValueError("item_id 不能为空")
        if not label:
            raise ValueError("label 不能为空")
        persona_id = str(payload.get("persona_id") or self._default_persona())
        action_hint = str(payload.get("action_hint") or payload.get("event_prompt") or "").strip() or label
        group = str(payload.get("group") or "plugin").strip() or "plugin"
        try:
            order = _as_int(payload.get("order"), 50)
        except ValueError:
            order = 50
        channel_ref = str(payload.get("channel_ref") or self.channel_ref)
        entry = self.registry.register(
            item_id,
            label,
            persona_id=persona_id,
            action_hint=action_hint,
            group=group,
            order=order,
            channel_ref=channel_ref,
        )
        try:
            bridge = await self._active_bridge(probe_timeout=0.4)
            if bridge is not None and self._online:
                await self._sync_menu_registry()
        except Exception as exc:  # noqa: BLE001 - 本地持久化成功即可返回
            LOGGER.warning("菜单项 %s 已写入本地注册表，但即时同步 dsh-pet 失败: %s", item_id, exc)
        return {"status": "registered", "item_id": str(entry["item_id"])}

    async def _handle_desktop_unregister_menu(self, payload: dict[str, Any]) -> dict[str, Any]:
        item_id = str(payload.get("item_id") or "").strip()
        if not item_id:
            raise ValueError("item_id 不能为空")
        self.registry.unregister(item_id, str(payload.get("persona_id") or "") or None)
        try:
            bridge = await self._active_bridge(probe_timeout=0.4)
            if bridge is not None and self._online:
                await self._sync_menu_registry()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("菜单项 %s 已从本地注册表移除，但即时同步 dsh-pet 失败: %s", item_id, exc)
        return {"status": "unregistered", "item_id": item_id}

    # ------------------------------------------------------------------
    # 情绪 / 工作状态 / 吃白饭（bot.1 动态协议）
    # ------------------------------------------------------------------

    async def _on_emotion(self, packet: Packet) -> None:
        payload = dict(packet.payload or {})
        persona_id = str(payload.get("persona_id") or "")
        emotions = payload.get("emotions") or {}
        parsed: dict[str, float] = {}
        if persona_id and isinstance(emotions, dict):
            for key, value in emotions.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    parsed[str(key)] = float(value)
            self.skin.consume_emotion(persona_id, parsed)

        work_status = payload.get("work_status")
        tokens_raw = payload.get("tokens_fed")
        tokens_fed = 0
        if isinstance(tokens_raw, (int, float)) and not isinstance(tokens_raw, bool):
            tokens_fed = max(0, int(tokens_raw))

        bridge: DshPetBridge | None = None
        try:
            bridge = await self._active_bridge(probe_timeout=0.4)
        except Exception:  # noqa: BLE001
            bridge = None
        online = bool(bridge is not None and self._online)
        manual_animation_active = self._pet_id(None) in self._manual_animations

        if work_status not in (None, "") and online and bridge is not None and not manual_animation_active:
            try:
                await bridge.work_status(str(work_status), task=str(payload.get("work_task") or "") or None)
            except Exception as exc:  # noqa: BLE001 - 状态同步失败不影响主流程
                LOGGER.warning("同步 dsh-pet work_status 失败: %s", exc)
                self._last_errors.append(str(exc))

        if tokens_fed > 0:
            key = persona_id or "default"
            self._tokens_fed[key] = self._tokens_fed.get(key, 0) + tokens_fed
            if online and bridge is not None and not manual_animation_active:
                try:
                    await bridge.anim(self._eat_anim, pet_id=self._pet_id(None))
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("触发吃白饭动画失败(name=%s): %s", self._eat_anim, exc)
                    self._last_errors.append(str(exc))

        if parsed and not work_status and tokens_fed <= 0:
            alias = "happy" if float(parsed.get("happy", 0.0)) >= 0.6 else "idle"
            anim_name = self.skin.resolve_animation(alias)
            if online and bridge is not None:
                if not manual_animation_active:
                    try:
                        await bridge.anim(anim_name, pet_id=self._pet_id(None))
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("驱动情绪动画失败(name=%s): %s", anim_name, exc)
            else:
                with contextlib.suppress(Exception):
                    self.skin.play_animation(anim_name)

    # ------------------------------------------------------------------
    # 对话入口 / 观察事件（保持原有能力）
    # ------------------------------------------------------------------

    async def submit_input(self, text: str, attachment: dict[str, Any] | None = None) -> int:
        payloads = self.skin.build_messages(text, self.channel_ref, self.owner_ref, self.owner_name)
        if attachment and isinstance(attachment.get("data"), str):
            media_type = str(attachment.get("mediaType") or "image/png")
            try:
                stored = await self.client.call_action(
                    "file",
                    "file.store",
                    {
                        "content": attachment["data"],
                        "type": "image",
                        "name": f"desktop-image.{media_type.rsplit('/', 1)[-1] or 'png'}",
                    },
                    timeout=30.0,
                )
                handle = stored.get("handle") if isinstance(stored, dict) else None
                if handle:
                    for payload in payloads:
                        payload.setdefault("segments", []).append(
                            {
                                "type": "file",
                                "file_ref": {
                                    "category": "image",
                                    "handle": str(handle),
                                    "name": "desktop-image",
                                },
                            }
                        )
            except Exception:  # noqa: BLE001
                LOGGER.exception("桌宠图片存入文件模块失败")
        for payload in payloads:
            await self.client.send_message("bot", payload)
        return len(payloads)

    async def emit_observation(self, event: dict[str, Any]) -> dict[str, Any]:
        return await self.observer.emit(event)

    # ------------------------------------------------------------------
    # 运行时
    # ------------------------------------------------------------------

    async def run_gui(self, asset_path: str, app: Any | None = None) -> None:
        LOGGER.warning("内置 Qt 桌宠窗口已由 dsh-pet 渲染进程取代，--gui 参数按无头桥接模式运行")
        await self.run()

    async def run(self) -> None:
        await self.connect()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="desktop_pet", description="桌宠 SDK（dsh-pet 桥接）")
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    parser.add_argument("--gui", action="store_true", help="已废弃：桌宠界面由 dsh-pet 提供，仅为兼容旧启动参数保留")
    parser.add_argument("--asset", default="modules/desktop_pet/assets/main-character.png")
    args = parser.parse_args(argv)
    configure_stdio()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    root = project_root()
    try:
        config = _load_yaml(Path(args.config) if args.config else root / "config" / "system.yaml")
        pet_config = _load_yaml(root / "config" / "desktop_pet.yaml")
        service = DesktopPetService(config, pet_config)
        asyncio.run(service.run())
    except KeyboardInterrupt:
        LOGGER.info("桌宠 SDK 已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("桌宠 SDK 异常退出")
        return 1
    return 0


__all__ = ["ACTION_SPECS", "DesktopPetService", "MODULE_NAME", "main", "project_root"]


if __name__ == "__main__":
    raise SystemExit(main())
