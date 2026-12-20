"""机器人核心模块进程入口：``python -m modules.bot_core.main``（module_id = ``bot``）。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import mimetypes
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from common.embedding_client import EmbeddingClient
from common.console import configure_stdio
from common.env import load_env_file
from common.hub_client import HubClient
from common.logging_helper import LogEmitter
from common.packet import MessagePayload, Packet, strip_routing_metadata

from .assembler import Assembler
from .cost.tracker import CostTracker
from .llm_client import LLMClient
from .memory.profile_manager import ProfileManager
from .memory.service import DataGateway, MemoryService
from .native_tools import NativeTools
from .persona_manager import PersonaError, PersonaManager
from .selfbuilt_tools import SelfbuiltToolManager
from .session.manager import SessionManager
from .whitelist.manager import WhitelistManager

LOGGER = logging.getLogger("bot_core.main")
MODULE_NAME = "bot"


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件顶层必须是映射: {path}")
    return data


def _path(root: Path, config: dict[str, Any], key: str, default: str) -> Path:
    paths = config.get("paths", {})
    return root / str(paths.get(key, default))


class BotService:
    def __init__(self, config: dict[str, Any], root: Path) -> None:
        self.config = config
        self.root = root
        bot_core = config.get("bot_core", {}) or {}
        self.persona_root = _path(root, config, "bot_private", "runtime_data/bot_private")
        self.memory_root = self.persona_root
        self.whitelist_db = self.persona_root / "whitelist.db"
        self.sessions_db = self.persona_root / "sessions.db"
        self.costs_db = self.persona_root / "costs.db"
        self.selfbuilt_db = self.persona_root / "selfbuilt_tools.db"
        self.selfbuilt_workspaces = self.persona_root / "selfbuilt_workspaces"

        self.model_base_url = str((config.get("local_models") or {}).get("base_url", "http://127.0.0.1:18791"))
        llm_config = config.get("llm", {}) or {}
        self.costs = CostTracker(self.costs_db, dict((llm_config.get("pricing") or {})))
        model_name = str(llm_config.get("model") or "")
        self.llm = LLMClient(
            str(llm_config.get("base_url") or "http://127.0.0.1:11434/v1"),
            main_model=str(llm_config.get("main_model") or model_name or "qwen2.5:1.5b-instruct"),
            light_model=str(llm_config.get("light_model") or model_name or "qwen2.5:1.5b-instruct"),
            api_key=os.environ.get(str(llm_config.get("api_key_env", "DSH_LLM_API_KEY")), None),
            timeout=float(llm_config.get("timeout_sec", 60.0)),
            max_retries=int(llm_config.get("max_retries", 2)),
            budget_tracker=self.costs,
        )
        self.embedding = EmbeddingClient(self.model_base_url, timeout=60.0)
        self.hub_url = f"ws://{(config.get('hub') or {}).get('host', '127.0.0.1')}:{int((config.get('hub') or {}).get('port', 18790))}"
        self.client = HubClient(MODULE_NAME, "机器人核心：组装层、记忆、人格、长会话与工具", self.hub_url)
        self.log_emitter = LogEmitter(self.client, MODULE_NAME)
        self.gateway = DataGateway(self.client)
        memory_cfg = bot_core.get("memory", {}) or {}
        from .memory.recall import RecallParams

        params = RecallParams(
            semantic_top_k=int(memory_cfg.get("semantic_top_k", 30)),
            bm25_top_k=int(memory_cfg.get("bm25_top_k", 30)),
            recent_count=int(memory_cfg.get("recent_count", 10)),
            edge_per_node=int(memory_cfg.get("edge_per_node", 5)),
            final_top_n=int(memory_cfg.get("final_top_n", 15)),
            per_subject_cap=int(memory_cfg.get("per_subject_cap", 5)),
            mmr_lambda=float(memory_cfg.get("mmr_lambda", 0.7)),
        )
        self.profile_manager = ProfileManager(
            max_chars=int(bot_core.get("profile_max_chars", 1500)),
        )
        self.memory = MemoryService(
            self.memory_root,
            self.embedding,
            self.gateway,
            params=params,
            profile_manager=self.profile_manager,
            embedding_version=str((config.get("local_models") or {}).get("embedding_model_version", "bge-m3-v1")),
        )
        self.whitelist = WhitelistManager(
            self.whitelist_db,
            default_allowed=(bot_core.get("whitelist") or {}).get("default_allowed") or [],
        )
        session_cfg = bot_core.get("sessions", {}) or {}
        self.sessions = SessionManager(
            self.sessions_db,
            self.client,
            inactive_days=int(session_cfg.get("inactive_days", 7)),
            archive_days=int(session_cfg.get("archive_days", 90)),
        )
        self.persona = PersonaManager(
            self.persona_root,
            self.embedding,
            min_seed_similarity=float((bot_core.get("evolution") or {}).get("min_seed_similarity", 0.65)),
            min_prev_similarity=float((bot_core.get("evolution") or {}).get("min_prev_similarity", 0.80)),
            max_file_chars=int((bot_core.get("evolution") or {}).get("max_file_chars", 2000)),
            persona_config_dir=self.root / "config" / "personas",
            project_root=self.root,
        )
        self.native = NativeTools(
            self.client,
            model_base_url=self.model_base_url,
            allowed_roots=[self.persona_root],
            allowed_domains=list((config.get("tools") or {}).get("allowed_domains") or []),
            web_search_config=dict((config.get("tools") or {}).get("web_search") or {}),
            vision_config=dict((config.get("tools") or {}).get("vision") or {}),
        )
        self.selfbuilt = SelfbuiltToolManager(
            self.selfbuilt_db,
            self.selfbuilt_workspaces,
            code_generator=lambda description, persona_id: self.assembler.generate_tool_code(description, persona_id),
            artifact_sink=self._store_sandbox_artifacts,
            sandbox_read_roots=(
                Path(self.root) / str((config.get("paths") or {}).get("file_store", "runtime_data/file_store")),
            ),
        )
        self.assembler = Assembler(
            self.client,
            memory=self.memory,
            whitelist=self.whitelist,
            sessions=self.sessions,
            persona=self.persona,
            costs=self.costs,
            native=self.native,
            selfbuilt=self.selfbuilt,
            llm=self.llm,
            max_steps=int(bot_core.get("max_tool_steps", 32)),
            enable_post_extraction=bool((bot_core.get("enable_post_extraction", True))),
            proactive_reply_gate=dict(bot_core.get("proactive_reply_gate") or {}),
            session_compress_threshold=float(session_cfg.get("compress_threshold", 0.8)),
            session_compress_keep_recent=int(session_cfg.get("compress_keep_recent", 6)),
        )
        self.profile_manager.bind(
            compressor=self.assembler.compress_profile,
            merger=self.assembler.merge_profiles,
            splitter=self.assembler.split_profiles,
        )
        self.emotion_protocol: str | None = None
        self._background: list[asyncio.Task[Any]] = []
        self._last_emotion_push = 0.0

    @staticmethod
    def _artifact_category(name: str) -> str:
        mime = mimetypes.guess_type(name)[0] or ""
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("audio/"):
            return "audio"
        if mime.startswith("video/"):
            return "video"
        return "document"

    async def _store_sandbox_artifacts(
        self, artifacts: list[tuple[str, bytes]]
    ) -> list[dict[str, Any]]:
        stored: list[dict[str, Any]] = []
        for name, data in artifacts:
            category = self._artifact_category(name)
            try:
                result = await self.client.call_action(
                    "file",
                    "file.store",
                    {
                        "content": base64.b64encode(data).decode("ascii"),
                        "type": category,
                        "name": name,
                    },
                    timeout=60.0,
                )
            except Exception as exc:  # noqa: BLE001
                stored.append(
                    {
                        "name": name,
                        "ok": False,
                        "error_message": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            handle = result.get("handle") if isinstance(result, dict) else None
            if isinstance(result, dict) and result.get("ok") and handle:
                stored.append(
                    {
                        "name": name,
                        "handle": str(handle),
                        "type": category,
                        "size_bytes": len(data),
                        "file_ref": {
                            "handle": str(handle),
                            "name": name,
                            "category": category,
                        },
                    }
                )
            else:
                stored.append(
                    {
                        "name": name,
                        "ok": False,
                        "error_message": f"文件模块未返回句柄: {result!r}",
                    }
                )
        return stored

    # ------------------------------------------------------------------
    # 后台调度：反思 / 自发想法 / 睡眠状态机（测试可显式触发）
    # ------------------------------------------------------------------

    def _personas(self) -> list[str]:
        names = set(self.persona.enabled_personas())
        if self.persona_root.exists():
            for path in self.persona_root.iterdir():
                if path.is_dir() and (path / "identity.md").exists() and self.persona.is_enabled(path.name):
                    names.add(path.name)
        return sorted(names)

    async def trigger_spontaneous(self, persona_id: str) -> dict[str, Any]:
        data = await self.assembler.spontaneous_payload(persona_id)
        delta = data.get("emotion_delta") or {}
        emotions = self.persona.emotion_state(persona_id)
        for key, value in delta.items():
            if isinstance(value, (int, float)):
                emotions[str(key)] = emotions.get(str(key), 0.0) + float(value)
        if emotions:
            self.persona.set_emotion_state(persona_id, emotions)
            await self.push_emotion(persona_id, emotions)
        thought = data.get("stage_thought")
        if isinstance(thought, str) and thought.strip():
            self.persona.stage_thought(persona_id, thought.strip(), "timer")
        acted = False
        if data.get("want_to_act"):
            from common.packet import MessagePayload, Packet

            payload = MessagePayload(
                platform="bot",
                scene="private",
                session_id=f"self:{persona_id}",
                message_id=f"spontaneous-{persona_id}-{time.time_ns()}",
                sender={"platform": "bot", "ref": "self", "name": "自发想法", "kind": "event_source"},
                receiver={"platform": "bot", "ref": persona_id, "name": persona_id, "kind": "persona"},
                segments=[{"type": "text", "content": thought or "想做点什么"}],
                raw={"self_id": "self"},
            )
            await self.assembler.handle_message(
                Packet(type="proto.message", from_module="bot", to_module="bot", payload=payload.model_dump(mode="python"), timestamp=time.time())
            )
            acted = True
        return {"emotions": emotions, "thought": thought, "acted": acted}

    async def trigger_reflection(self, persona_id: str, date: str | None = None) -> dict[str, Any]:
        diary_date = date or time.strftime("%Y-%m-%d")

        async def _reflection_llm(payload: dict[str, Any]) -> dict[str, Any]:
            return await self.assembler.reflect_payload(payload, list(payload.get("staged_thoughts") or []))

        async def _extractor(diary: str) -> int:
            return await self.assembler.extract_diary_memories(persona_id, diary)

        return await self.persona.run_reflection(
            persona_id,
            _reflection_llm,
            date=diary_date,
            context={"recent": [], "generated_at": time.time()},
            extractor=_extractor,
        )

    @staticmethod
    def _in_window(now_minutes: int, start: str, end: str) -> bool:
        def parse(value: str) -> int:
            hour, minute = value.split(":")
            return int(hour) * 60 + int(minute)

        start_minutes, end_minutes = parse(start), parse(end)
        if start_minutes <= end_minutes:
            return start_minutes <= now_minutes < end_minutes
        return now_minutes >= start_minutes or now_minutes < end_minutes

    @staticmethod
    def _sleep_window_of(state: dict[str, Any], fallback: dict[str, str] | None = None) -> dict[str, str]:
        window = state.get("sleep_window") if isinstance(state, dict) else None
        if isinstance(window, dict) and window.get("start") and window.get("end"):
            return {"start": str(window["start"]), "end": str(window["end"])}
        return fallback or {"start": "23:30", "end": "07:30"}

    def _sleep_window_for(self, persona_id: str, state: dict[str, Any]) -> dict[str, str]:
        fallback = self.persona.sleep_window(persona_id) or {"start": "23:30", "end": "07:30"}
        return self._sleep_window_of(state, fallback)

    def _in_sleep_window(self, now_ts: float, window: dict[str, str]) -> bool:
        current = time.localtime(now_ts)
        return self._in_window(
            current.tm_hour * 60 + current.tm_min,
            str(window.get("start", "23:30")),
            str(window.get("end", "07:30")),
        )

    @staticmethod
    def _sleep_window_end_ts(now_ts: float, window: dict[str, str]) -> float:
        current = time.localtime(now_ts)
        now_minutes = current.tm_hour * 60 + current.tm_min

        def parse(value: str) -> int:
            hour, minute = value.split(":")
            return int(hour) * 60 + int(minute)

        start_minutes, end_minutes = parse(str(window.get("start", "23:30"))), parse(str(window.get("end", "07:30")))
        base = time.mktime((current.tm_year, current.tm_mon, current.tm_mday, 0, 0, 0, 0, 0, -1))
        if start_minutes <= end_minutes:
            in_window = start_minutes <= now_minutes < end_minutes
            end_ts = base + end_minutes * 60 if in_window else base + 24 * 3600 + end_minutes * 60
        else:
            if now_minutes >= start_minutes:
                end_ts = base + 24 * 3600 + end_minutes * 60
            elif now_minutes < end_minutes:
                end_ts = base + end_minutes * 60
            else:
                end_ts = base + 24 * 3600 + end_minutes * 60
        return end_ts if end_ts > now_ts else now_ts + 3600

    # ------------------------------------------------------------------
    # 动态主人解析（记忆 relations -> data.query_user 同一人组）
    # ------------------------------------------------------------------

    def _memory_db_path(self, persona_id: str) -> Path | None:
        method = getattr(self.memory, "_db_path", None)
        if callable(method):
            try:
                return Path(method(persona_id))
            except Exception:  # noqa: BLE001
                pass
        root = getattr(self.memory, "root", None)
        if root is not None:
            return Path(root) / persona_id / "memory.db"
        return None

    @staticmethod
    def _is_master_role(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        normalized = value.strip().lower()
        return "主人" in normalized or normalized in ("master", "owner")

    def _read_master_subjects(self, persona_id: str) -> list[str]:
        path = self._memory_db_path(persona_id)
        if path is None or not path.exists():
            return []
        self_subject = f"bot:{persona_id}"
        rows: list[Any] = []
        try:
            connection = sqlite3.connect(str(path), timeout=5.0)
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    "SELECT from_subject, to_subject, kind, from_role, to_role, roles_json "
                    "FROM relations WHERE persona_id = ? AND source = 'seed' "
                    "ORDER BY ts DESC, relation_id DESC",
                    (persona_id,),
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            return []
        masters: list[str] = []

        def add(candidate: str) -> None:
            candidate = candidate.strip()
            if not candidate or candidate == self_subject or candidate.startswith(("bot:", "persona:")):
                return
            if candidate not in masters:
                masters.append(candidate)

        for row in rows:
            from_subject = str(row["from_subject"] or "").strip()
            to_subject = str(row["to_subject"] or "").strip()
            kind = str(row["kind"] or "").strip()
            from_role = str(row["from_role"] or "").strip()
            to_role = str(row["to_role"] or "").strip()
            try:
                roles = json.loads(row["roles_json"] or "{}")
            except (TypeError, ValueError):
                roles = {}
            if not isinstance(roles, dict):
                roles = {}
            is_master_relation = (
                self._is_master_role(kind)
                or self._is_master_role(from_role)
                or self._is_master_role(to_role)
                or any(self._is_master_role(value) for value in roles.values())
            )
            if not is_master_relation:
                continue
            if from_subject == self_subject and to_subject:
                add(to_subject)
            elif to_subject == self_subject and from_subject:
                add(from_subject)
        return masters

    async def resolve_master_accounts(self, persona_id: str) -> set[str]:
        """动态解析主人账号及其同一人组全部关联账号（不写死任何账号）。"""

        masters = self._read_master_subjects(persona_id)
        accounts: set[str] = set(masters)
        gateway = getattr(self.memory, "gateway", None) or self.gateway
        for master in masters:
            expanded: Any = None
            linked = getattr(self.memory, "linked_accounts", None)
            if callable(linked):
                try:
                    expanded = await linked(master)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("同一人组展开失败（memory.linked_accounts）: %s", exc)
                    expanded = None
            if not expanded and gateway is not None:
                try:
                    expanded = await gateway.linked_accounts(master)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("同一人组展开失败（data.query_user）: %s", exc)
                    expanded = None
            if not expanded:
                expanded = [master]
            for item in expanded or []:
                if isinstance(item, str) and item.strip():
                    accounts.add(item.strip())
                elif isinstance(item, dict) and item.get("account"):
                    accounts.add(str(item["account"]).strip())
        accounts.discard("")
        return accounts

    async def handle_persona_update_sleep(self, args: dict[str, Any]) -> dict[str, Any]:
        """组装层内部工具 persona.update_sleep 的 handler（persona_id 必须由组装层强制注入）。"""

        if not isinstance(args, dict):
            raise PersonaError("persona.update_sleep 参数必须是对象")
        payload = dict(args)
        persona_id = payload.pop("persona_id", None)
        if not isinstance(persona_id, str) or not persona_id.strip():
            raise PersonaError("persona.update_sleep 缺少由组装层注入的 persona_id")
        return self.persona.update_sleep(persona_id.strip(), **payload)

    # ------------------------------------------------------------------
    # 睡眠唤醒判定 / 闹钟循环 / 定时状态机
    # ------------------------------------------------------------------

    async def check_wake_condition(
        self,
        persona_id: str,
        payload: Any = None,
        *,
        sender: Any = None,
        text: str | None = None,
        segments: list[dict[str, Any]] | None = None,
        scene: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> bool:
        """统一判定睡眠中的消息是否满足唤醒条件。

        条件：私聊、显式 @、关键词、动态 allowed_senders 特批唤醒人、
        记忆 relations 中 kind=主人（含 from_role/to_role）+ data.query_user 同一人组。
        """

        data: dict[str, Any] = {}
        if payload is not None:
            if hasattr(payload, "model_dump"):
                try:
                    data = payload.model_dump(mode="python")
                except Exception:  # noqa: BLE001
                    data = {}
            elif isinstance(payload, dict):
                data = payload
        sender_account = sender
        if data:
            sender_info = data.get("sender") if isinstance(data, dict) else None
            if isinstance(sender_info, dict):
                platform = str(sender_info.get("platform") or data.get("platform") or "qq")
                ref = str(sender_info.get("ref") or "")
                if ref:
                    sender_account = f"{platform}:{ref}"
                elif sender_info.get("account"):
                    sender_account = str(sender_info.get("account"))
            elif isinstance(sender_info, str) and sender_info:
                sender_account = sender_info
            if scene is None:
                scene = data.get("scene")
            if segments is None:
                segments = data.get("segments") or []
            if text is None:
                parts: list[str] = []
                for segment in segments or []:
                    if isinstance(segment, dict) and segment.get("type") == "text":
                        parts.append(str(segment.get("content", "")))
                text = "\n".join(parts)
        if isinstance(sender_account, dict):
            platform = str(sender_account.get("platform") or (data.get("platform") if data else "qq") or "qq")
            ref = str(sender_account.get("ref") or "")
            sender_account = f"{platform}:{ref}" if ref else str(sender_account.get("account") or "")
        sender_account = str(sender_account or "").strip()
        text_value = str(text or "")
        segments = list(segments or [])

        sleep = state if isinstance(state, dict) else self.persona.sleep_state(persona_id)
        config_triggers = self.persona.wake_triggers(persona_id) or {}
        state_triggers = sleep.get("wake_triggers") if isinstance(sleep, dict) else None
        triggers: dict[str, Any] = dict(config_triggers)
        if isinstance(state_triggers, dict):
            for key, value in state_triggers.items():
                triggers[key] = value
        senders: set[str] = set()
        for source in (
            config_triggers.get("allowed_senders"),
            config_triggers.get("senders"),
            state_triggers.get("allowed_senders") if isinstance(state_triggers, dict) else None,
            state_triggers.get("senders") if isinstance(state_triggers, dict) else None,
        ):
            if isinstance(source, (list, tuple)):
                for item in source:
                    value = str(item).strip()
                    if value:
                        senders.add(value)
        if sender_account and sender_account in senders:
            return True
        if scene == "private":
            return True

        if self.persona._coerce_bool(triggers.get("wake_on_mention", True), True):
            self_id = ""
            raw = data.get("raw") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                self_id = str(raw.get("self_id") or "")
            try:
                accounts = self.persona.accounts(persona_id)
            except Exception:  # noqa: BLE001
                accounts = {}
            candidates = {persona_id, self_id, "all"}
            if isinstance(accounts, dict):
                for value in accounts.values():
                    if isinstance(value, str) and value.strip():
                        candidates.add(value.strip())
            for segment in segments:
                if not isinstance(segment, dict) or segment.get("type") not in ("mention", "at"):
                    continue
                targets: list[str] = []
                for key in ("user", "target_user", "target"):
                    value = segment.get(key)
                    if isinstance(value, dict):
                        targets.append(str(value.get("ref") or value.get("account") or ""))
                    elif isinstance(value, str):
                        targets.append(value)
                for target in targets:
                    if not target:
                        continue
                    bare = target.split(":", 1)[-1]
                    if target in candidates or bare in candidates or target == f"qq:{persona_id}":
                        return True

        keywords = [str(item) for item in (triggers.get("keywords") or []) if str(item)] or ["醒醒", "起床", "醒来"]
        if any(keyword in text_value for keyword in keywords):
            return True

        if self.persona._coerce_bool(triggers.get("wake_on_master", True), True):
            try:
                masters = await self.resolve_master_accounts(persona_id)
            except Exception as exc:  # noqa: BLE001 - 主人解析失败不阻塞其他唤醒条件
                LOGGER.debug("解析主人账号失败: %s", exc)
                masters = set()
            if sender_account and sender_account in masters:
                return True
        return False

    async def _drain_pending(self, persona_id: str) -> int:
        pending = self.persona.pending_messages(persona_id)
        if not pending:
            return 0
        self.persona.set_pending_messages(persona_id, [])
        handled = 0
        for item in pending:
            try:
                await self.assembler.handle_message(
                    Packet(
                        type="proto.message",
                        from_module=MODULE_NAME,
                        to_module=MODULE_NAME,
                        payload=item,
                        timestamp=time.time(),
                    )
                )
                handled += 1
            except Exception:  # noqa: BLE001 - 单条暂存消息失败不阻断其余消息
                LOGGER.exception("睡眠暂存消息处理失败: %s", persona_id)
        LOGGER.info("人格 %s 醒来，合并处理 %s 条暂存消息", persona_id, handled)
        return handled

    async def _run_alarm_loop(self, persona_id: str, alarm: dict[str, Any]) -> None:
        alarm_id = str(alarm.get("alarm_id") or "")
        note = str(alarm.get("note") or "")
        text = f"[闹钟响了：{note}]"
        payload = MessagePayload(
            platform="bot",
            scene="private",
            session_id=f"self:{persona_id}",
            message_id=f"alarm-{alarm_id or 'x'}-{time.time_ns()}",
            sender={"platform": "bot", "ref": "alarm", "name": "闹钟", "kind": "event_source"},
            receiver={"platform": "bot", "ref": persona_id, "name": persona_id, "kind": "persona"},
            segments=[{"type": "text", "content": text}],
            raw={"self_id": "self", "alarm_id": alarm_id, "alarm_note": note},
        )
        packet = Packet(
            type="proto.message",
            from_module=MODULE_NAME,
            to_module=MODULE_NAME,
            payload=payload.model_dump(mode="python"),
            timestamp=time.time(),
        )
        try:
            await self.assembler.handle_message(packet)
        except Exception:  # noqa: BLE001 - 闹钟循环失败不得终止调度循环
            LOGGER.exception("闹钟唤醒主动循环失败: %s", persona_id)

    async def process_due_alarms(self, persona_id: str, now: float | None = None) -> int:
        """检查并触发到点闹钟；触发后按 alarm.auto_resleep 与该轮结果决定是否再入睡。"""

        now_ts = float(time.time() if now is None else now)
        state = self.persona.sleep_state(persona_id)
        alarms = [item for item in (state.get("alarms") or []) if isinstance(item, dict)]
        due: list[dict[str, Any]] = []
        for alarm in alarms:
            try:
                if float(alarm.get("wake_at", float("inf"))) <= now_ts:
                    due.append(alarm)
            except (TypeError, ValueError):
                continue
        if not due:
            return 0
        due_ids = {str(item.get("alarm_id")) for item in due}
        state["alarms"] = [item for item in alarms if str(item.get("alarm_id")) not in due_ids]
        self.persona.set_sleep_state(persona_id, state)
        fired = 0
        for alarm in sorted(due, key=lambda item: float(item.get("wake_at", 0.0))):
            current = self.persona.sleep_state(persona_id)
            auto = bool(alarm.get("auto_resleep", True))
            current.update(
                status="awake",
                wake_reason="alarm",
                auto_resleep=auto,
                suppress_sleep_until=None,
            )
            sleep_until = current.get("sleep_until")
            if isinstance(sleep_until, (int, float)) and now_ts >= float(sleep_until):
                current["sleep_until"] = None
            self.persona.set_sleep_state(persona_id, current)
            await self._run_alarm_loop(persona_id, alarm)
            fired += 1
            after = self.persona.sleep_state(persona_id)
            if after.get("status") == "sleep":
                # 大模型在轮内主动调用 sleep_now，保持睡眠。
                continue
            if auto and bool(after.get("auto_resleep", False)) and self._sleep_period_active(persona_id, now_ts, after):
                after.update(
                    status="sleep",
                    auto_resleep=False,
                    wake_reason=None,
                    sleep_since=now_ts,
                )
                self.persona.set_sleep_state(persona_id, after)
            elif auto and bool(after.get("auto_resleep", False)):
                # 已到醒着时段，不再自动睡回去。
                after["auto_resleep"] = False
                self.persona.set_sleep_state(persona_id, after)
            else:
                # 大模型显式 wake_now 取消再睡：醒着时段内抑制重复入睡，直到本轮睡眠窗口结束。
                window = self._sleep_window_for(persona_id, after)
                after["auto_resleep"] = False
                if self._in_sleep_window(now_ts, window):
                    after["suppress_sleep_until"] = self._sleep_window_end_ts(now_ts, window)
                self.persona.set_sleep_state(persona_id, after)
        return fired

    def _sleep_period_active(self, persona_id: str, now_ts: float, state: dict[str, Any]) -> bool:
        window = self._sleep_window_for(persona_id, state)
        if self._in_sleep_window(now_ts, window):
            return True
        sleep_until = state.get("sleep_until")
        if isinstance(sleep_until, (int, float)) and now_ts < float(sleep_until):
            return True
        return False

    async def tick_sleep(self, persona_id: str, now: float | None = None) -> str:
        now_ts = float(time.time() if now is None else now)
        state = self.persona.sleep_state(persona_id)
        window = self._sleep_window_for(persona_id, state)
        scheduler = (self.config.get("bot_core") or {}).get("scheduler") or {}
        if scheduler.get("sleep_enabled") is False:
            if state.get("status") != "awake" or state.get("auto_resleep"):
                state.update(
                    {
                        "status": "awake",
                        "sleep_window": window,
                        "sleep_until": None,
                        "auto_resleep": False,
                        "sleep_since": None,
                        "wake_reason": None,
                    }
                )
                self.persona.set_sleep_state(persona_id, state)
            return "awake"

        fired = await self.process_due_alarms(persona_id, now_ts)
        if fired:
            latest = self.persona.sleep_state(persona_id)
            return str(latest.get("status") or "awake")

        state = self.persona.sleep_state(persona_id)
        window = self._sleep_window_for(persona_id, state)
        sleep_until = state.get("sleep_until")
        if isinstance(sleep_until, (int, float)) and now_ts >= float(sleep_until):
            # 到达 sleep_until：自然醒并处理全部暂存消息；若仍在窗口内，抑制本轮窗口重复入睡。
            state.update(
                status="awake",
                sleep_window=window,
                sleep_until=None,
                auto_resleep=False,
                sleep_since=None,
                wake_reason=None,
                suppress_sleep_until=(
                    self._sleep_window_end_ts(now_ts, window)
                    if self._in_sleep_window(now_ts, window)
                    else None
                ),
            )
            self.persona.set_sleep_state(persona_id, state)
            await self._drain_pending(persona_id)
            return "awake"

        in_window = self._in_sleep_window(now_ts, window)
        until_active = isinstance(sleep_until, (int, float)) and now_ts < float(sleep_until)
        suppress = state.get("suppress_sleep_until")
        suppressed = isinstance(suppress, (int, float)) and now_ts < float(suppress)
        if isinstance(suppress, (int, float)) and now_ts >= float(suppress) and suppress is not None:
            state["suppress_sleep_until"] = None
        should_sleep = (in_window or until_active) and not suppressed
        if should_sleep:
            if state.get("status") != "sleep":
                state.update(
                    status="sleep",
                    sleep_window=window,
                    auto_resleep=False,
                    wake_reason=None,
                )
                if not state.get("sleep_since"):
                    state["sleep_since"] = now_ts
                self.persona.set_sleep_state(persona_id, state)
                return "sleep"
            if state.get("sleep_window") != window:
                state["sleep_window"] = window
                self.persona.set_sleep_state(persona_id, state)
            return "sleep"

        if state.get("status") == "sleep":
            # 到达日常醒着时段：自然醒并合并处理暂存消息。
            state.update(
                status="awake",
                sleep_window=window,
                sleep_until=None,
                auto_resleep=False,
                sleep_since=None,
                wake_reason=None,
            )
            self.persona.set_sleep_state(persona_id, state)
            await self._drain_pending(persona_id)
            return "awake"
        if state.get("status") != "awake" or state.get("sleep_window") != window:
            state.update(status="awake", sleep_window=window)
            self.persona.set_sleep_state(persona_id, state)
        return "awake"


    def start_background(self) -> None:
        scheduler = (self.config.get("bot_core") or {}).get("scheduler") or {}
        reflection_interval = float(scheduler.get("reflection_interval_sec", 86400))
        spontaneous_interval = float(scheduler.get("spontaneous_interval_sec", 1200))
        sleep_interval = float(scheduler.get("sleep_check_sec", 60))
        for persona_id in self._personas():
            self._background.append(asyncio.create_task(self._loop_reflection(persona_id, reflection_interval), name=f"reflection-{persona_id}"))
            self._background.append(asyncio.create_task(self._loop_spontaneous(persona_id, spontaneous_interval), name=f"spontaneous-{persona_id}"))
            self._background.append(asyncio.create_task(self._loop_sleep(persona_id, sleep_interval), name=f"sleep-{persona_id}"))

    async def _loop_reflection(self, persona_id: str, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.trigger_reflection(persona_id)
            except Exception:  # noqa: BLE001
                LOGGER.exception("定期反思失败: %s", persona_id)

    async def _loop_spontaneous(self, persona_id: str, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                if (self.persona.sleep_state(persona_id) or {}).get("status") == "sleep":
                    continue
                await self.trigger_spontaneous(persona_id)
            except Exception:  # noqa: BLE001
                LOGGER.exception("自发想法失败: %s", persona_id)

    async def _loop_sleep(self, persona_id: str, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.tick_sleep(persona_id)
            except Exception:  # noqa: BLE001
                LOGGER.exception("睡眠状态切换失败: %s", persona_id)

    async def _seed_personas(self) -> None:
        directory = self.root / "config" / "personas"
        if not directory.exists():
            LOGGER.warning("config/personas 不存在，跳过人格种子初始化")
            return
        for seed_path in sorted(directory.glob("*.yaml")):
            try:
                with open(seed_path, "r", encoding="utf-8") as handle:
                    seed = yaml.safe_load(handle) or {}
            except (OSError, yaml.YAMLError) as exc:
                LOGGER.error("读取人格配置失败，跳过 %s: %s", seed_path, exc)
                continue
            if not isinstance(seed, dict):
                LOGGER.error("人格配置顶层必须是映射，跳过 %s", seed_path)
                continue
            persona_id = str(seed.get("persona_id") or seed_path.stem)
            if not self.persona.is_enabled(persona_id):
                LOGGER.info("人格已禁用，跳过启动加载: %s", persona_id)
                continue
            # 旧配置可能仍内联 4 个 md；新配置只给 profile_dir，缺失文件时由 DEFAULT_SEED_FILES 补建。
            files = {name: str(seed[name]) for name in ("identity.md", "style.md", "values.md", "interests.md") if seed.get(name)}
            self.persona.ensure_persona(persona_id, files or None)
            # 兼容旧 persona_alpha.yaml 的显式 owner 字段（不再硬编码任何主人账号，dafeiyu 配置不含 owner）。
            owner = seed.get("owner")
            if isinstance(owner, str) and ":" in owner:
                try:
                    self.memory.update_relation(
                        persona_id,
                        {
                            "from_subject": owner,
                            "to_subject": f"bot:{persona_id}",
                            "kind": "主人",
                            "source": "seed",
                        },
                    )
                except Exception:  # noqa: BLE001 - 种子关系重复写入时忽略
                    LOGGER.debug("种子主人关系已存在，跳过")
            allowed = seed.get("allowed_tools")
            if isinstance(owner, str) and isinstance(allowed, list):
                self.whitelist.set(persona_id, owner, allowed, seed.get("denied_tools") or [])
            LOGGER.info("人格种子就绪: %s (%s)", persona_id, self.persona.display_name(persona_id))

    async def _on_message(self, packet: Packet) -> None:
        try:
            payload = MessagePayload.model_validate(strip_routing_metadata(packet.payload))
            persona_id = payload.receiver.ref
            await self._log_event(
                "info",
                "inbound_message",
                f"收到消息 platform={payload.platform} scene={payload.scene} message_id={payload.message_id}",
            )
            state = self.persona.sleep_state(persona_id)
            if ((self.config.get("bot_core") or {}).get("scheduler") or {}).get("sleep_enabled") is False:
                if state.get("status") == "sleep" or state.get("auto_resleep"):
                    state["status"] = "awake"
                    state["auto_resleep"] = False
                    state["sleep_until"] = None
                    self.persona.set_sleep_state(persona_id, state)
            if state.get("status") == "sleep":
                if not await self.check_wake_condition(persona_id, payload=payload, state=state):
                    pending = self.persona.pending_messages(persona_id)
                    pending.append(payload.model_dump(mode="python"))
                    self.persona.set_pending_messages(persona_id, pending)
                    LOGGER.info("人格 %s 睡眠中，消息已暂存（共 %s 条）", persona_id, len(pending))
                    return
                state["status"] = "awake"
                state["auto_resleep"] = True
                state["wake_reason"] = "message"
                state["suppress_sleep_until"] = None
                self.persona.set_sleep_state(persona_id, state)
                pending = self.persona.pending_messages(persona_id)
                pending.append(payload.model_dump(mode="python"))
                self.persona.set_pending_messages(persona_id, [])
                LOGGER.info("人格 %s 被唤醒，合并处理 %s 条暂存消息", persona_id, len(pending))
                for item in pending:
                    await self.assembler.handle_message(
                        Packet(
                            type="proto.message",
                            from_module=packet.from_module,
                            to_module=MODULE_NAME,
                            payload=item,
                            timestamp=time.time(),
                        )
                    )
                return
            await self.push_bot_status(persona_id, work_status="thinking")
            tokens = 0
            try:
                result = await self.assembler.handle_message(packet)
                tokens = int(result.get("tokens", 0)) if isinstance(result, dict) else 0
            finally:
                await self.push_bot_status(persona_id, work_status="idle", tokens_fed=tokens)
        except Exception:  # noqa: BLE001 - 单条消息失败不得终止进程
            LOGGER.exception("处理入站消息失败")

    async def _on_observation(self, packet: Packet) -> None:
        self.assembler.observation_buffer.append(packet.payload)
        if len(self.assembler.observation_buffer) > 50:
            del self.assembler.observation_buffer[:20]

    async def _log_event(self, level: str, event: str, message: str, extra: dict[str, Any] | None = None) -> None:
        tags = {"module": MODULE_NAME, "event": event, **(extra or {})}
        try:
            await self.log_emitter.write(level, message, tags)
        except Exception:  # noqa: BLE001 - 日志通道故障不影响主流程
            LOGGER.debug("日志模块写入失败: event=%s", event)

    async def start(self) -> None:
        await self._seed_personas()
        await self.client.start()
        await self._log_event("info", "module_start", "机器人核心启动")
        try:
            self.emotion_protocol = await self.client.register_protocol(
                "emotion", {"type": "object", "properties": {"persona_id": {}, "emotions": {}, "ts": {}, "work_status": {}, "work_task": {}, "tokens_fed": {}}}
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("注册情绪推送动态协议失败")
        for persona_id in self._personas():
            await self.push_bot_status(persona_id, work_status="idle")
        self.client.on_message(self._on_message)
        for protocol_type in ("desktop_pet.1", "desktop_pet.observation"):
            self.client.on_protocol(protocol_type, self._on_observation)
        self.start_background()

    async def run(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            for task in self._background:
                task.cancel()
            if self._background:
                await asyncio.gather(*self._background, return_exceptions=True)
            for persona_id in self._personas():
                await self.push_bot_status(persona_id, work_status="idle")
            await self.client.stop()
            await self.native.aclose()
            await self.llm.aclose()
            await self.embedding.aclose()

    async def push_bot_status(
        self,
        persona_id: str,
        *,
        work_status: str | None = None,
        tokens_fed: int = 0,
        work_task: str | None = None,
    ) -> None:
        if not self.emotion_protocol:
            return
        payload: dict[str, Any] = {"persona_id": persona_id, "emotions": {}, "ts": time.time()}
        if work_status:
            payload["work_status"] = work_status
            if work_task:
                payload["work_task"] = work_task
        if tokens_fed > 0:
            payload["tokens_fed"] = int(tokens_fed)
        try:
            await self.client.send_packet(
                Packet(
                    type=self.emotion_protocol,
                    from_module=MODULE_NAME,
                    to_module="desktop_pet",
                    payload=payload,
                    timestamp=time.time(),
                )
            )
        except Exception:  # noqa: BLE001 - 桌宠离线不影响主流程
            LOGGER.debug("推送工作状态失败（桌宠可能离线）")

    async def push_emotion(self, persona_id: str, emotions: dict[str, float]) -> None:
        if not self.emotion_protocol:
            return
        now = time.monotonic()
        if now - self._last_emotion_push < 1.0:
            return
        self._last_emotion_push = now
        try:
            await self.client.send_packet(
                Packet(
                    type=self.emotion_protocol,
                    from_module=MODULE_NAME,
                    to_module="desktop_pet",
                    payload={"persona_id": persona_id, "emotions": emotions, "ts": time.time()},
                    timestamp=time.time(),
                )
            )
        except Exception:  # noqa: BLE001 - 桌宠离线不影响主流程
            LOGGER.debug("推送情绪失败（桌宠可能离线）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bot_core", description="通用人格机器人核心模块")
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_stdio()
    load_env_file(project_root() / ".env")
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    try:
        config = load_config(Path(args.config) if args.config else project_root() / "config" / "system.yaml")
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.error("读取配置失败: %s", exc)
        return 2
    try:
        service = BotService(config, project_root())
        asyncio.run(service.run())
    except KeyboardInterrupt:
        LOGGER.info("机器人核心收到中断信号，已退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("机器人核心异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
