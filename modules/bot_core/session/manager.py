"""长会话四态机：激活三重校验、私人/公开单向场景、每轮上下文与自动降级。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from common.hub_client import HubClient

SESSION_KINDS = {"long_task", "continuous_watch", "open_collab"}
SESSION_STATUSES = {"active", "activated", "inactive", "archived"}
SCENE_TYPES = {"private", "public"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    participants_json TEXT NOT NULL,
    scene TEXT NOT NULL,
    scene_type TEXT NOT NULL,
    status TEXT NOT NULL,
    context_json TEXT NOT NULL,
    state_json TEXT NOT NULL,
    last_active REAL NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_persona_status ON sessions(persona_id, status, last_active DESC);

CREATE TABLE IF NOT EXISTS session_messages (
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    record_id TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (session_id, record_id)
);
CREATE INDEX IF NOT EXISTS idx_session_msgs_ts ON session_messages(session_id, ts ASC);
"""


class SessionError(ValueError):
    """长会话入参或状态错误。"""


def scene_type_of(scene: str) -> str:
    """从场景标识推断公开/私人：``qq:group:...`` 公开，其余（私聊/桌面）私人。"""

    if not isinstance(scene, str) or scene == "":
        raise SessionError("scene 不能为空")
    parts = scene.split(":")
    return "public" if "group" in parts else "private"


def open_database(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


class SessionManager:
    def __init__(
        self,
        db_path: Path,
        client: HubClient | None = None,
        *,
        inactive_days: int = 7,
        archive_days: int = 90,
        lookup_timeout: float = 15.0,
    ) -> None:
        if inactive_days <= 0 or archive_days <= 0:
            raise ValueError("inactive_days/archive_days 必须为正整数")
        self.db_path = Path(db_path)
        self.client = client
        self.inactive_days = inactive_days
        self.archive_days = archive_days
        self.lookup_timeout = lookup_timeout
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    # ------------------------------------------------------------------
    # 同一人组展开
    # ------------------------------------------------------------------

    async def _expand(self, account: str, cache: dict[str, list[str]]) -> list[str]:
        if account in cache:
            return cache[account]
        if self.client is None:
            cache[account] = [account]
            return cache[account]
        platform, _, ref = account.partition(":")
        if not platform or not ref:
            raise SessionError(f"账号必须形如 platform:ref: {account!r}")
        response = await self.client.call_action(
            "data", "data.query_user", {"platform": platform, "ref": ref}, timeout=self.lookup_timeout
        )
        if not isinstance(response, dict) or not response.get("ok", False):
            raise SessionError(f"查询同一人组失败: {response!r}")
        accounts = [
            str(item["account"])
            for item in response.get("linked_accounts") or []
            if isinstance(item, dict) and item.get("account")
        ]
        if account not in accounts:
            accounts.append(account)
        cache[account] = accounts
        return accounts

    # ------------------------------------------------------------------
    # 创建 / 查询
    # ------------------------------------------------------------------

    async def create(
        self,
        persona_id: str,
        speaker: str,
        kind: str,
        scene: str,
        scene_type: str,
        title: str,
    ) -> dict[str, Any]:
        if not isinstance(persona_id, str) or persona_id == "":
            raise SessionError("persona_id 不能为空")
        if not isinstance(speaker, str) or ":" not in speaker:
            raise SessionError(f"speaker 必须形如 platform:ref: {speaker!r}")
        if kind not in SESSION_KINDS:
            raise SessionError(f"kind 必须是 {SESSION_KINDS}: {kind!r}")
        if scene_type not in SCENE_TYPES:
            raise SessionError(f"scene_type 必须是 {SCENE_TYPES}: {scene_type!r}")
        if not isinstance(title, str) or title.strip() == "":
            raise SessionError("title 不能为空")
        scene_type_of(scene)
        session_id = uuid.uuid4().hex
        now = time.time()
        context = {"summary": "", "recent": []}

        def _insert() -> None:
            with self._lock, self._connect() as connection:
                connection.execute(
                    "INSERT INTO sessions(session_id, persona_id, title, kind, participants_json, scene, scene_type, "
                    "status, context_json, state_json, last_active, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        session_id,
                        persona_id,
                        title.strip(),
                        kind,
                        json.dumps([speaker], ensure_ascii=False),
                        scene,
                        scene_type,
                        "active",
                        json.dumps(context, ensure_ascii=False),
                        json.dumps({}, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                connection.commit()

        await _run(_insert)
        return {"session_id": session_id}

    def _fetch(self, session_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            raise SessionError(f"长会话不存在: {session_id}")
        return self._row_to_dict(row)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "persona_id": row["persona_id"],
            "title": row["title"],
            "kind": row["kind"],
            "participants": json.loads(row["participants_json"]),
            "scene": row["scene"],
            "scene_type": row["scene_type"],
            "status": row["status"],
            "context": json.loads(row["context_json"]),
            "state": json.loads(row["state_json"]),
            "last_active": row["last_active"],
            "ts": row["ts"],
        }

    async def view(self, session_id: str) -> dict[str, Any]:
        return {"detail": await _run(self._fetch, session_id)}

    # ------------------------------------------------------------------
    # 激活 / 退出激活
    # ------------------------------------------------------------------

    async def activate(
        self,
        session_id: str,
        speaker: str,
        scene: str,
        force_cross_scene: bool = False,
    ) -> dict[str, Any]:
        session = await _run(self._fetch, session_id)
        if session["status"] == "archived":
            raise SessionError("归档的长会话不可激活")
        current_type = scene_type_of(scene)
        if session["scene_type"] == "private" and current_type != "private" and not force_cross_scene:
            raise PermissionError("私人场景创建的长会话禁止在公开场景激活（除非显式 force_cross_scene）")

        cache: dict[str, list[str]] = {}
        speaker_accounts = set(await self._expand(speaker, cache))
        participant_accounts: set[str] = set()
        for participant in session["participants"]:
            participant_accounts.update(await self._expand(participant, cache))
        if speaker_accounts.isdisjoint(participant_accounts):
            raise PermissionError("当前说话人不是该长会话的参与人")

        # 激活唯一：同一参与人同一人格下只能有一个 activated 长会话。
        sessions = await _run(self._list_sessions, session["persona_id"])
        now = time.time()
        deactivated: list[str] = []
        for other in sessions:
            if other["session_id"] == session_id or other["status"] != "activated":
                continue
            other_accounts: set[str] = set()
            for participant in other["participants"]:
                other_accounts.update(await self._expand(participant, cache))
            if not speaker_accounts.isdisjoint(other_accounts):
                deactivated.append(other["session_id"])
                await _run(self._set_status, other["session_id"], "active", now)

        def _update() -> None:
            with self._lock, self._connect() as connection:
                connection.execute(
                    "UPDATE sessions SET status = 'activated', last_active = ? WHERE session_id = ?",
                    (now, session_id),
                )
                connection.commit()

        await _run(_update)
        return {"status": "activated", "deactivated": deactivated}

    async def deactivate(self, session_id: str) -> dict[str, Any]:
        session = await _run(self._fetch, session_id)
        if session["status"] == "archived":
            raise SessionError("归档的长会话不可操作")
        await _run(self._set_status, session_id, "active", time.time())
        return {"status": "active"}

    def _list_sessions(self, persona_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM sessions WHERE persona_id = ? ORDER BY last_active DESC", (persona_id,)
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def _set_status(self, session_id: str, status: str, now: float) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE sessions SET status = ?, last_active = ? WHERE session_id = ?",
                (status, now, session_id),
            )
            connection.commit()

    # ------------------------------------------------------------------
    # 参与人 / 消息映射 / 上下文
    # ------------------------------------------------------------------

    async def add_participant(self, session_id: str, account: str) -> dict[str, Any]:
        session = await _run(self._fetch, session_id)
        if not isinstance(account, str) or ":" not in account:
            raise SessionError(f"account 必须形如 platform:ref: {account!r}")
        participants = list(session["participants"])
        if account not in participants:
            participants.append(account)
            with self._lock, self._connect() as connection:
                connection.execute(
                    "UPDATE sessions SET participants_json = ? WHERE session_id = ?",
                    (json.dumps(participants, ensure_ascii=False), session_id),
                )
                connection.commit()
        return {"status": "ok", "participants": participants}

    async def get_messages(self, session_id: str) -> dict[str, Any]:
        await _run(self._fetch, session_id)

        def _query() -> list[str]:
            with self._lock, self._connect() as connection:
                rows = connection.execute(
                    "SELECT record_id FROM session_messages WHERE session_id = ? ORDER BY ts ASC", (session_id,)
                ).fetchall()
            return [row["record_id"] for row in rows]

        return {"record_ids": await _run(_query)}

    async def append_message(self, session_id: str, record_id: str, ts: float | None = None) -> None:
        if not isinstance(record_id, str) or record_id == "":
            raise SessionError("record_id 不能为空")

        def _insert() -> None:
            with self._lock, self._connect() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO session_messages(session_id, record_id, ts) VALUES (?,?,?)",
                    (session_id, record_id, float(ts) if ts is not None else time.time()),
                )
                connection.commit()

        await _run(_insert)

    async def update_context(self, session_id: str, context: dict[str, Any], state: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(context, dict):
            raise SessionError("context 必须是对象")
        if "summary" not in context or "recent" not in context:
            raise SessionError("context 必须包含 summary 与 recent")
        if not isinstance(context["summary"], str) or not isinstance(context["recent"], list):
            raise SessionError("context.summary 必须是字符串，recent 必须是数组")
        if state is not None and not isinstance(state, dict):
            raise SessionError("state 必须是对象")
        await _run(self._update_context_sync, session_id, context, state)
        return {"status": "ok"}

    def _update_context_sync(self, session_id: str, context: dict[str, Any], state: dict[str, Any] | None) -> None:
        session = self._fetch(session_id)
        new_state = state if state is not None else session["state"]
        now = time.time()
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE sessions SET context_json = ?, state_json = ?, last_active = ? WHERE session_id = ?",
                (json.dumps(context, ensure_ascii=False), json.dumps(new_state, ensure_ascii=False), now, session_id),
            )
            connection.commit()

    # ------------------------------------------------------------------
    # 用户视角：列表 / 导出
    # ------------------------------------------------------------------

    async def list(self, persona_id: str, speaker: str) -> dict[str, Any]:
        sessions = await _run(self._list_sessions, persona_id)
        if not sessions:
            return {"items": []}
        cache: dict[str, list[str]] = {}
        accounts = set(await self._expand(speaker, cache))
        items: list[dict[str, Any]] = []
        for session in sessions:
            session_accounts: set[str] = set()
            for participant in session["participants"]:
                session_accounts.update(await self._expand(participant, cache))
            if accounts.isdisjoint(session_accounts):
                continue
            items.append(
                {
                    "session_id": session["session_id"],
                    "title": session["title"],
                    "kind": session["kind"],
                    "status": session["status"],
                    "scene_type": session["scene_type"],
                    "participants": session["participants"],
                    "last_active": session["last_active"],
                }
            )
        return {"items": items}

    async def export(self, session_id: str) -> dict[str, Any]:
        session = await _run(self._fetch, session_id)
        records = (await self.get_messages(session_id))["record_ids"]
        context = session["context"]
        lines = [
            f"# {session['title']}",
            f"- 会话标识：{session['session_id']}",
            f"- 形态：{session['kind']}",
            f"- 状态：{session['status']}",
            f"- 参与人：{', '.join(session['participants'])}",
            "",
            "## 摘要",
            context.get("summary", ""),
            "",
            "## 最近上下文",
        ]
        for entry in context.get("recent", []):
            lines.append(f"- {json.dumps(entry, ensure_ascii=False)}")
        if records:
            lines.extend(["", "## 原始消息映射", *[f"- {record_id}" for record_id in records]])
        return {"exported": "\n".join(lines)}

    # ------------------------------------------------------------------
    # 每日零点自动降级
    # ------------------------------------------------------------------

    async def downgrade_stale(self, now: float | None = None) -> dict[str, Any]:
        return await _run(self._downgrade_sync, now)

    def _downgrade_sync(self, now: float | None) -> dict[str, Any]:
        current = time.time() if now is None else float(now)
        inactive_before = current - self.inactive_days * 86400
        archive_before = current - self.archive_days * 86400
        with self._lock, self._connect() as connection:
            cursor_active = connection.execute(
                "UPDATE sessions SET status = 'inactive' WHERE status = 'active' AND last_active < ?",
                (inactive_before,),
            )
            cursor_inactive = connection.execute(
                "UPDATE sessions SET status = 'archived' WHERE status = 'inactive' AND last_active < ?",
                (archive_before,),
            )
            connection.commit()
            return {
                "deactivated": cursor_active.rowcount,
                "archived": cursor_inactive.rowcount,
            }


async def _run(function: Any, *args: Any) -> Any:
    import asyncio

    return await asyncio.to_thread(function, *args)


__all__ = [
    "SCENE_TYPES",
    "SESSION_KINDS",
    "SESSION_STATUSES",
    "SessionError",
    "SessionManager",
    "open_database",
    "scene_type_of",
]
