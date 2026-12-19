"""独立右键菜单持久化注册表（DesktopMenuRegistry）。

本地持久化于 ``runtime_data/desktop_menu_registry.json``，读写完全不依赖 dsh-pet
是否启动。dsh-pet 在线/重连时由服务调用 :meth:`DesktopMenuRegistry.reconcile`
全量对账同步到 ``POST /dsh-pet-7340/menu/item``，后台长轮询 ``/menu/events``
把点击事件映射回本地注册表条目（item_id / label / persona_id / action_hint）。

dsh-pet fork 的菜单 API 只支持 ``{owner, labels[], target?}``（按 owner 整体覆盖、
label 长度 <=32、每 owner <=20 项、事件回执是 ``{label: petId|null}``），
与实现文档中的逐项字段（item_id/group/order/action_hint/channel_ref）不同，
这里做双向兼容映射并记录兼容说明；也保留旧版逐项菜单 API 的回退路径。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from .compat import record_compat
from .dshpet_bridge import DshPetApiError, DshPetBridge

LOGGER = logging.getLogger("desktop_pet.menu_registry")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_LABEL_MAX = 32
_OWNER_MAX = 64
_ITEMS_PER_OWNER = 20


class _MenuApiUnsupported(Exception):
    """当前 dsh-pet 菜单 API 不接受 owner+labels 形态。"""


def _clean_text(value: Any) -> str:
    return _CONTROL_RE.sub("", str(value or "")).strip()


def _clean_owner(value: Any) -> str:
    return (_clean_text(value) or "plugin")[:_OWNER_MAX]


def _clean_label(value: Any) -> str:
    return _clean_text(value) or "menu"


def _truncate_label(label: str, limit: int = _LABEL_MAX) -> str:
    if len(label) <= limit:
        return label
    return label[: max(1, limit - 1)] + "…"


class DesktopMenuRegistry:
    """持久化菜单注册表 + 与 dsh-pet 的同步/事件映射。"""

    def __init__(
        self,
        path: str | Path,
        *,
        channel_ref: str = "main",
        compat_log_path: str | Path | None = None,
    ) -> None:
        self.path = Path(path)
        self.channel_ref = str(channel_ref or "main")
        self.compat_log_path = Path(compat_log_path) if compat_log_path else None
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, Any]] = {}
        self._synced_owners: set[str] = set()
        self._synced_item_ids: set[str] = set()
        self._legacy_cursor = 0
        self.menu_style: str | None = None
        self._base_compat_recorded = False
        self._events_compat_recorded = False
        self._load()

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    def _normalize_entry(self, item_id: str, raw: Mapping[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        hint = _clean_text(raw.get("action_hint") or raw.get("event_prompt") or "")
        try:
            order = int(raw.get("order", 50))
        except (TypeError, ValueError):
            order = 50
        try:
            registered_ts = int(raw.get("registered_ts", now))
        except (TypeError, ValueError):
            registered_ts = now
        return {
            "id": item_id,
            "item_id": item_id,
            "label": _clean_label(raw.get("label") or item_id),
            "group": _clean_owner(raw.get("group") or "plugin"),
            "order": order,
            "persona_id": _clean_text(raw.get("persona_id") or ""),
            "channel_ref": _clean_text(raw.get("channel_ref") or self.channel_ref),
            "action_hint": hint,
            "event_prompt": hint,
            "registered_ts": registered_ts,
            "updated_ts": int(raw.get("updated_ts", registered_ts)),
        }

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            backup = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}.bak")
            try:
                shutil.copyfile(self.path, backup)
            except OSError:
                backup = None  # type: ignore[assignment]
            LOGGER.warning("桌宠菜单注册表损坏，忽略并保留备份(%s): %s", backup, exc)
            return
        if not isinstance(raw, dict):
            LOGGER.warning("桌宠菜单注册表顶层必须是对象，已忽略: %s", self.path)
            return
        items_raw: Any = raw.get("items") if isinstance(raw.get("items"), dict) else raw
        if not isinstance(items_raw, dict):
            LOGGER.warning("桌宠菜单注册表 items 必须是对象，已忽略: %s", self.path)
            return
        loaded: dict[str, dict[str, Any]] = {}
        for key, value in items_raw.items():
            if not isinstance(value, dict):
                continue
            item_id = _clean_text(value.get("item_id") or value.get("id") or key)
            if not item_id:
                continue
            loaded[item_id] = self._normalize_entry(item_id, value)
        self._items = loaded

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {item_id: dict(entry) for item_id, entry in sorted(self._items.items())}
        tmp = self.path.with_name(f"{self.path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise RuntimeError(f"写入桌宠菜单注册表失败({self.path}): {exc}") from exc

    # ------------------------------------------------------------------
    # 本地读写接口（离线可用）
    # ------------------------------------------------------------------

    def register(
        self,
        item_id: str,
        label: str,
        *,
        persona_id: str = "",
        action_hint: str = "",
        event_prompt: str | None = None,
        group: str = "plugin",
        order: int | None = 50,
        channel_ref: str | None = None,
    ) -> dict[str, Any]:
        item_key = _clean_text(item_id)
        if not item_key:
            raise ValueError("item_id 不能为空")
        label_text = _clean_label(label)
        hint = _clean_text(action_hint or event_prompt or "")
        try:
            order_value = int(order) if order is not None else 50
        except (TypeError, ValueError):
            order_value = 50
        now = int(time.time())
        with self._lock:
            existing = self._items.get(item_key)
            entry = {
                "id": item_key,
                "item_id": item_key,
                "label": label_text,
                "group": _clean_owner(group),
                "order": order_value,
                "persona_id": _clean_text(persona_id),
                "channel_ref": _clean_text(channel_ref or self.channel_ref),
                "action_hint": hint,
                "event_prompt": hint,
                "registered_ts": int(existing.get("registered_ts", now)) if existing else now,
                "updated_ts": now,
            }
            self._items[item_key] = entry
            self._save()
            return dict(entry)

    def unregister(self, item_id: str, persona_id: str | None = None) -> dict[str, Any] | None:
        item_key = _clean_text(item_id)
        if not item_key:
            raise ValueError("item_id 不能为空")
        with self._lock:
            removed = self._items.pop(item_key, None)
            if removed is not None:
                self._save()
            return dict(removed) if removed else None

    def get(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._items.get(_clean_text(item_id))
            return dict(entry) if entry else None

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            entries = [dict(entry) for entry in self._items.values()]
        entries.sort(key=lambda item: (int(item.get("order", 50)), str(item.get("item_id", ""))))
        return entries

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    # ------------------------------------------------------------------
    # 同步计划：把文档字段映射为 fork 菜单 API 的 owner + labels
    # ------------------------------------------------------------------

    def _build_plan(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        items = self.list_items()
        notes: list[str] = []
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            groups.setdefault(_clean_owner(item.get("group") or "plugin"), []).append(item)

        plan: dict[str, dict[str, Any]] = {}
        for group, group_items in groups.items():
            chunks = [
                group_items[index : index + _ITEMS_PER_OWNER]
                for index in range(0, len(group_items), _ITEMS_PER_OWNER)
            ]
            if len(chunks) > 1:
                notes.append(f"分组 {group!r} 菜单项超过 {_ITEMS_PER_OWNER} 个，自动拆分为 {len(chunks)} 个 owner 分片")
            for index, chunk in enumerate(chunks):
                base_owner = group if index == 0 else _clean_owner(f"{group}#{index + 1}")
                owner = base_owner
                suffix = 2
                while owner in plan:
                    owner = _clean_owner(f"{base_owner}-{suffix}")
                    suffix += 1
                labels: list[str] = []
                label_to_item: dict[str, str] = {}
                used: set[str] = set()
                for item in chunk:
                    item_id = str(item["item_id"])
                    raw_label = _clean_label(item.get("label") or item_id)
                    label = raw_label
                    if len(label) > _LABEL_MAX:
                        label = _truncate_label(label)
                        notes.append(f"菜单项 {item_id!r} 的 label 超过 {_LABEL_MAX} 字符，已截断为 {label!r}（本地保留原文）")
                    candidate = label
                    counter = 2
                    while candidate in used:
                        tail = f" #{counter}"
                        candidate = _truncate_label(label, _LABEL_MAX - len(tail)) + tail
                        counter += 1
                    used.add(candidate)
                    labels.append(candidate)
                    label_to_item[candidate] = item_id
                plan[owner] = {
                    "labels": labels,
                    "label_to_item": label_to_item,
                    "group": group,
                    "items": chunk,
                }
        return plan, notes

    def build_sync_plan(self) -> dict[str, dict[str, Any]]:
        """对外可检查的同步计划（owner -> labels/item 映射）。"""

        plan, _ = self._build_plan()
        return plan

    def _record(self, key: str, detail: str) -> None:
        record_compat(key, detail, path=self.compat_log_path)

    def _record_base_compat(self, notes: list[str]) -> None:
        if not self._base_compat_recorded:
            self._base_compat_recorded = True
            self._record(
                "menu_fields_mapping",
                "dsh-pet(fork) /menu/item 仅支持 {owner, labels[], target} 整体覆盖："
                "本地 group → owner；order → labels 排序；label 超过 32 字符截断/重名加后缀；"
                "每 owner 超过 20 项自动分片；item_id/persona_id/action_hint/channel_ref 仅保存在本地注册表，"
                "点击事件按 label/petId 映射回 item_id 再取 action_hint。",
            )
        if notes:
            self._record("menu_plan_adaptation", "；".join(dict.fromkeys(notes)))

    @staticmethod
    def _is_unsupported_response(status: int, data: Mapping[str, Any]) -> bool:
        if status in (404, 405):
            return True
        if data.get("ok") is True:
            return False
        reason = str(data.get("reason") or "")
        return reason in {
            "invalid-owner",
            "invalid-labels",
            "invalid-label",
            "too-many-items",
            "too-many-owners",
            "invalid-target",
            "bad-request",
            "unsupported",
        } or status == 400

    # ------------------------------------------------------------------
    # 对账同步
    # ------------------------------------------------------------------

    async def reconcile(self, bridge: DshPetBridge) -> dict[str, Any]:
        """把本地注册表全量同步到 dsh-pet（上线/重连/每次注册注销后调用）。"""

        if self.menu_style == "legacy_item":
            return await self._reconcile_legacy(bridge)
        plan, notes = self._build_plan()
        try:
            for owner, entry in plan.items():
                status, data = await bridge.register_menu_owner(owner, entry["labels"], target="both")
                if data.get("ok") is True:
                    continue
                if self.menu_style != "owner_labels" and self._is_unsupported_response(status, data):
                    raise _MenuApiUnsupported(f"http={status}, reason={data.get('reason')}, message={data.get('message')}")
                reason = str(data.get("reason") or "")
                message = str(data.get("message") or "")
                raise DshPetApiError(
                    f"dsh-pet /menu/item 注册失败（owner={owner!r}, http={status}, reason={reason}, message={message}）",
                    reason=reason,
                    status=status,
                    data=dict(data),
                )
            for owner in sorted(self._synced_owners - set(plan)):
                status, data = await bridge.clear_menu_owner(owner)
                if data.get("ok") is True or status in (204, 404, 405):
                    continue
                reason = str(data.get("reason") or "")
                message = str(data.get("message") or "")
                raise DshPetApiError(
                    f"dsh-pet /menu/item 清理失败（owner={owner!r}, http={status}, reason={reason}, message={message}）",
                    reason=reason,
                    status=status,
                    data=dict(data),
                )
            self._synced_owners = set(plan)
            self.menu_style = "owner_labels"
            self._record_base_compat(notes)
            return {"ok": True, "style": self.menu_style, "owners": sorted(plan), "items": self.count()}
        except _MenuApiUnsupported as exc:
            self.menu_style = "legacy_item"
            self._record(
                "menu_api_legacy_fallback",
                f"dsh-pet 不支持 owner+labels 菜单 API（{exc}），回退为逐项 /menu/item 兼容模式"
                "（提交本地完整字段 id/item_id/label/group/order/persona_id/channel_ref/action_hint/event_prompt）。",
            )
            return await self._reconcile_legacy(bridge)

    async def _reconcile_legacy(self, bridge: DshPetBridge) -> dict[str, Any]:
        items = self.list_items()
        current: set[str] = set()
        for item in items:
            item_id = str(item["item_id"])
            payload = dict(item)
            payload["id"] = item_id
            payload["item_id"] = item_id
            payload.setdefault("event_prompt", item.get("action_hint") or item.get("event_prompt") or "")
            status, data = await bridge.register_menu_item_legacy(payload)
            if data.get("ok") is True or (status < 400 and "ok" not in data):
                current.add(item_id)
                continue
            reason = str(data.get("reason") or "")
            message = str(data.get("message") or "")
            raise DshPetApiError(
                f"dsh-pet /menu/item 逐项注册失败（item_id={item_id!r}, http={status}, reason={reason}, message={message}）",
                reason=reason,
                status=status,
                data=dict(data),
            )
        for stale in sorted(self._synced_item_ids - current):
            status, data = await bridge.delete_menu_item_legacy(stale)
            if data.get("ok") is True or status in (204, 404, 405):
                continue
            reason = str(data.get("reason") or "")
            message = str(data.get("message") or "")
            raise DshPetApiError(
                f"dsh-pet /menu/item 逐项注销失败（item_id={stale!r}, http={status}, reason={reason}, message={message}）",
                reason=reason,
                status=status,
                data=dict(data),
            )
        self._synced_item_ids = current
        self._synced_owners = set()
        self.menu_style = "legacy_item"
        return {"ok": True, "style": self.menu_style, "owners": [], "items": len(current)}

    # ------------------------------------------------------------------
    # 事件轮询与映射
    # ------------------------------------------------------------------

    def _update_cursor(self, data: Mapping[str, Any]) -> None:
        for key in ("seq", "last_seq", "next_seq", "cursor", "after"):
            value = data.get(key)
            if isinstance(value, (int, float)):
                self._legacy_cursor = max(self._legacy_cursor, int(value))
                return
        events = data.get("events")
        if isinstance(events, list):
            for event in events:
                if isinstance(event, dict):
                    value = event.get("seq") or event.get("sequence") or event.get("ts")
                    if isinstance(value, (int, float)):
                        self._legacy_cursor = max(self._legacy_cursor, int(value))

    def _find_by_label(self, label: str, entry: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        if entry:
            mapping = entry.get("label_to_item") or {}
            if isinstance(mapping, Mapping) and label in mapping:
                found = self.get(str(mapping[label]))
                if found:
                    return found
        for item in self.list_items():
            if str(item.get("label") or "") == label:
                return item
        # 截断/重名后缀后的 label 也允许按当前同步计划反查
        plan, _ = self._build_plan()
        for owner_entry in plan.values():
            mapping = owner_entry.get("label_to_item") or {}
            if label in mapping:
                found = self.get(str(mapping[label]))
                if found:
                    return found
        return None

    def _resolve_item(
        self,
        entry: Mapping[str, Any] | None,
        *,
        item_id: Any = None,
        label: Any = None,
        key: Any = None,
    ) -> dict[str, Any] | None:
        if item_id:
            found = self.get(str(item_id))
            if found:
                return found
        if label:
            found = self._find_by_label(str(label), entry)
            if found:
                return found
        if key:
            found = self.get(str(key)) or self._find_by_label(str(key), entry)
            if found:
                return found
        return None

    def _parse_events(self, data: Mapping[str, Any], entry: Mapping[str, Any] | None) -> list[tuple[dict[str, Any], str]]:
        events: list[tuple[dict[str, Any], str]] = []

        def emit(item: dict[str, Any] | None, pet_id: str) -> None:
            if item is not None and pet_id:
                events.append((item, pet_id))

        def pet_of(value: Mapping[str, Any]) -> str:
            pet = value.get("pet_id") or value.get("petId") or value.get("pet") or ""
            if isinstance(pet, dict):
                pet = pet.get("id") or pet.get("petId") or ""
            return str(pet or "")

        raw = data.get("events")
        if isinstance(raw, dict):
            for key, value in raw.items():
                if value is None:
                    continue
                if isinstance(value, Mapping):
                    item = self._resolve_item(
                        entry,
                        item_id=value.get("item_id") or value.get("menu_item_id") or value.get("id"),
                        label=value.get("label"),
                        key=key,
                    )
                    emit(item, pet_of(value))
                else:
                    # fork: {label: petId}；旧版可能是 {item_id: petId}
                    item = self._resolve_item(entry, label=key, key=key)
                    emit(item, str(value))
        elif isinstance(raw, list):
            for value in raw:
                if not isinstance(value, Mapping):
                    continue
                item = self._resolve_item(
                    entry,
                    item_id=value.get("item_id") or value.get("menu_item_id") or value.get("id"),
                    label=value.get("label"),
                    key=value.get("key"),
                )
                emit(item, pet_of(value))
        elif data.get("id") or data.get("item_id") or data.get("menu_item_id"):
            item = self._resolve_item(
                entry,
                item_id=data.get("item_id") or data.get("menu_item_id") or data.get("id"),
                label=data.get("label"),
            )
            emit(item, pet_of(data))
        self._update_cursor(data)
        return events

    async def poll_events(
        self,
        bridge: DshPetBridge,
        *,
        wait_ms: int = 10000,
    ) -> tuple[list[tuple[dict[str, Any], str]], bool]:
        """轮询一次菜单点击事件。

        返回 ``(events, need_reconcile)``；事件是 ``(注册表条目, 触发它的 petId)``。
        fork 一次只能按 owner 长轮询，owner 不存在（dsh-pet 重启/被覆盖）时要求重新对账。
        """

        plan, _ = self._build_plan()
        if not self.menu_style and not plan:
            return [], False
        if not plan:
            return [], False
        if not self._events_compat_recorded:
            self._events_compat_recorded = True
            self._record(
                "menu_events_adapter",
                "dsh-pet(fork) /menu/events 使用 owner+wait(<=10000ms)，响应为 {events:{label:petId|null}}；"
                "桥接层同时附带旧版 after/waitMs 参数，并按 label/petId 或旧版事件列表映射回注册表条目。",
            )
        if self.menu_style == "legacy_item":
            owner = next(iter(plan))
            status, data = await bridge.poll_menu_events(owner, wait_ms=wait_ms, after=self._legacy_cursor)
            if status in (404, 405):
                return [], True
            if data.get("ok") is False:
                reason = str(data.get("reason") or "")
                if reason in ("unknown-owner", "bad-request"):
                    return [], True
                return [], False
            return self._parse_events(data, plan[owner]), False

        async def poll_owner(owner: str, entry: dict[str, Any]) -> tuple[str, dict[str, Any], int, dict[str, Any]]:
            status, data = await bridge.poll_menu_events(owner, wait_ms=wait_ms, after=self._legacy_cursor)
            return owner, entry, status, data

        results = await asyncio.gather(
            *[poll_owner(owner, entry) for owner, entry in plan.items()]
        )
        events: list[tuple[dict[str, Any], str]] = []
        need_reconcile = False
        for owner, entry, status, data in results:
            if data.get("ok") is False:
                reason = str(data.get("reason") or "")
                if reason == "unknown-owner" or status in (404, 405):
                    need_reconcile = True
                    continue
                if reason in ("bad-request", "unsupported"):
                    need_reconcile = True
                    continue
                LOGGER.debug("菜单事件轮询返回失败 owner=%s: %s", owner, data)
                continue
            events.extend(self._parse_events(data, entry))
        return events, need_reconcile


__all__ = ["DesktopMenuRegistry"]
