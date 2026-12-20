"""人格自建工具：AST 静态审查 + 注册表 + Windows Job Object 沙盒执行。"""

from __future__ import annotations

import asyncio
import ast
import json
import logging
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from .sandbox_win32 import SandboxError, SandboxLimits, SandboxMemoryError, SandboxRunner, SandboxTimeoutError

LOGGER = logging.getLogger("bot_core.selfbuilt")

FORBIDDEN_MODULES = {
    "os",
    "sys",
    "subprocess",
    "shutil",
    "socket",
    "ctypes",
    "winreg",
    "multiprocessing",
    "threading",
    "signal",
    "importlib",
    "builtins",
    "pty",
    "pathlib",
    "inspect",
    "pickle",
    "marshal",
    "tempfile",
    "glob",
    "webbrowser",
}
FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "breakpoint",
    "input",
}
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS selfbuilt_tools (
    tool_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    description TEXT NOT NULL,
    code TEXT NOT NULL,
    contract_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    work_dir TEXT NOT NULL,
    created_ts REAL NOT NULL,
    expire_at REAL,
    status TEXT NOT NULL DEFAULT 'active'
);
CREATE INDEX IF NOT EXISTS idx_selfbuilt_persona_status ON selfbuilt_tools(persona_id, status);
"""

ToolCodeGenerator = Callable[[str, str], Awaitable[dict[str, Any]]]
ArtifactSink = Callable[[list[tuple[str, bytes]]], Awaitable[list[dict[str, Any]]]]

MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


class SelfbuiltToolError(RuntimeError):
    """自建工具注册/执行错误。"""


class ASTSecurityError(SelfbuiltToolError):
    """AST 黑名单命中。"""


def scan_code(code: str) -> tuple[bool, str]:
    """AST 静态黑名单审查。返回 ``(是否通过, 拒绝原因)``。"""

    if not isinstance(code, str) or code.strip() == "":
        return False, "代码不能为空"
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"代码存在语法错误: {exc.msg} (line {exc.lineno})"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in FORBIDDEN_MODULES:
                    return False, f"禁止导入模块: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0:
                return False, "禁止相对导入"
            root = (node.module or "").split(".")[0]
            if root in FORBIDDEN_MODULES:
                return False, f"禁止导入模块: {node.module}"
        elif isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name) and function.id in FORBIDDEN_CALLS:
                return False, f"禁止调用内置函数: {function.id}"
            if isinstance(function, ast.Attribute) and function.attr.startswith("__"):
                return False, f"禁止访问双下划线属性: {function.attr}"
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False, f"禁止访问双下划线属性: {node.attr}"
        elif isinstance(node, ast.Name) and node.id.startswith("__"):
            return False, f"禁止使用双下划线名称: {node.id}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if "..\\" in value or "../" in value:
                return False, "禁止包含越界路径字面量（..）"
    return True, ""


class SelfbuiltToolManager:
    def __init__(
        self,
        db_path: Path,
        workspace_root: Path,
        *,
        runner: SandboxRunner | None = None,
        code_generator: ToolCodeGenerator | None = None,
        artifact_sink: ArtifactSink | None = None,
        default_limits: SandboxLimits | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.workspace_root = Path(workspace_root)
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.runner = runner or SandboxRunner()
        self.code_generator = code_generator
        self.artifact_sink = artifact_sink
        self.default_limits = default_limits or SandboxLimits()
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.db_path), timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _work_dir(self, persona_id: str, tool_id: str) -> Path:
        return self.workspace_root / persona_id / tool_id

    @staticmethod
    def _clear_artifacts(work_dir: Path) -> None:
        shutil.rmtree(work_dir / "artifacts", ignore_errors=True)

    async def _collect_artifacts(self, work_dir: Path) -> list[dict[str, Any]]:
        artifact_dir = work_dir / "artifacts"
        if not artifact_dir.is_dir():
            return []
        payloads: list[tuple[str, bytes]] = []
        errors: list[dict[str, Any]] = []
        for path in sorted(artifact_dir.iterdir()):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                data = await asyncio.to_thread(path.read_bytes)
            except OSError as exc:
                errors.append({"name": path.name, "ok": False, "error_message": f"{type(exc).__name__}: {exc}"})
                continue
            if len(data) > MAX_ARTIFACT_BYTES:
                errors.append({"name": path.name, "ok": False, "error_message": f"产物超过大小上限 {MAX_ARTIFACT_BYTES} 字节"})
                continue
            payloads.append((path.name, data))
        artifacts: list[dict[str, Any]] = []
        if payloads and self.artifact_sink is not None:
            try:
                artifacts = await self.artifact_sink(payloads)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("沙盒产物入库失败: %s", exc)
                artifacts = [
                    {"name": name, "ok": False, "error_message": f"{type(exc).__name__}: {exc}"}
                    for name, _ in payloads
                ]
        return [*artifacts, *errors]

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def create_tool(
        self,
        persona_id: str,
        description: str,
        expire_at: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(persona_id, str) or persona_id == "":
            raise SelfbuiltToolError("persona_id 不能为空")
        if not isinstance(description, str) or description.strip() == "":
            raise SelfbuiltToolError("description 不能为空")
        if expire_at is not None:
            if isinstance(expire_at, bool) or not isinstance(expire_at, (int, float)):
                raise SelfbuiltToolError("expire_at 必须是时间戳或 None")
            if float(expire_at) <= time.time():
                return {"status": "rejected", "reason": "expire_at 已经过期"}
        if self.code_generator is None:
            raise SelfbuiltToolError("未注入代码生成器（组装层尚未连接大模型）")
        generated = await self.code_generator(description.strip(), persona_id)
        code = generated.get("code") if isinstance(generated, dict) else None
        contract = generated.get("contract") if isinstance(generated, dict) else None
        if not isinstance(code, str) or not isinstance(contract, dict):
            raise SelfbuiltToolError("代码生成器返回结构非法")
        params_schema = contract.get("params")
        returns_schema = contract.get("returns")
        if not isinstance(params_schema, dict) or not isinstance(returns_schema, dict):
            raise SelfbuiltToolError("工具契约必须包含 params/returns 两个 JSON Schema")
        passed, reason = scan_code(code)
        if not passed:
            return {"status": "rejected", "reason": reason}

        tool_id = uuid.uuid4().hex
        work_dir = self._work_dir(persona_id, tool_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "code.py").write_text(code, encoding="utf-8")
        created = time.time()
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO selfbuilt_tools(tool_id, persona_id, description, code, contract_json, config_json, "
                "work_dir, created_ts, expire_at, status) VALUES (?,?,?,?,?,?,?,?,?, 'active')",
                (
                    tool_id,
                    persona_id,
                    description.strip(),
                    code,
                    json.dumps(contract, ensure_ascii=False),
                    json.dumps({"limits": {"memory_mb": 128, "wall_seconds": 10}}, ensure_ascii=False),
                    str(work_dir),
                    created,
                    expire_at,
                ),
            )
            connection.commit()
        return {"tool_id": tool_id, "status": "registered"}

    async def exec_code(
        self,
        persona_id: str,
        code: str,
        params: dict[str, Any] | None = None,
        limits: SandboxLimits | None = None,
    ) -> dict[str, Any]:
        passed, reason = scan_code(code)
        if not passed:
            return {
                "ok": False,
                "error_kind": "permission_denied",
                "error_message": (
                    f"AST 审查拒绝: {reason}。文件读写、格式化和转换请使用 file.* 动作"
                    "（file.read/file.format_docx/file.convert 等），exec_code 不能导入 os/pathlib/subprocess。"
                ),
            }
        temp_dir = self.workspace_root / persona_id / f"tmp-{uuid.uuid4().hex}"
        try:
            result = await self.runner.run(code, temp_dir, params or {}, limits or self.default_limits)
            artifacts = await self._collect_artifacts(temp_dir)
            response: dict[str, Any] = {"ok": True, "result": result}
            if artifacts:
                response["artifacts"] = artifacts
            return response
        except SandboxTimeoutError as exc:
            return {"ok": False, "error_kind": "execution_failed", "error_message": str(exc), "timeout": True}
        except SandboxMemoryError as exc:
            return {"ok": False, "error_kind": "execution_failed", "error_message": str(exc), "memory": True}
        except SandboxError as exc:
            return {"ok": False, "error_kind": "execution_failed", "error_message": str(exc)}
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    async def invoke_tool(
        self,
        persona_id: str,
        tool_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = self._fetch(persona_id, tool_id, status="active")
        if row is None:
            return {"ok": False, "error_kind": "bad_payload", "error_message": f"工具不存在或不属于该人格: {tool_id}"}
        if row["expire_at"] is not None and float(row["expire_at"]) <= time.time():
            await self._retire_row(row)
            return {"ok": False, "error_kind": "bad_payload", "error_message": "工具已过期注销"}
        passed, reason = scan_code(row["code"])
        if not passed:
            return {"ok": False, "error_kind": "permission_denied", "error_message": f"AST 复审拒绝: {reason}"}
        work_dir = Path(row["work_dir"])
        try:
            self._clear_artifacts(work_dir)
            result = await self.runner.run(row["code"], work_dir, params or {}, self.default_limits)
            artifacts = await self._collect_artifacts(work_dir)
            response: dict[str, Any] = {"ok": True, "result": result}
            if artifacts:
                response["artifacts"] = artifacts
            return response
        except SandboxTimeoutError as exc:
            return {"ok": False, "error_kind": "execution_failed", "error_message": str(exc), "timeout": True}
        except SandboxMemoryError as exc:
            return {"ok": False, "error_kind": "execution_failed", "error_message": str(exc), "memory": True}
        except SandboxError as exc:
            return {"ok": False, "error_kind": "execution_failed", "error_message": str(exc)}

    def list_my_tools(self, persona_id: str, status: str = "active") -> dict[str, Any]:
        if status not in ("active", "retired"):
            raise SelfbuiltToolError("status 必须是 active/retired")
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT tool_id, description, contract_json, created_ts, expire_at, status "
                "FROM selfbuilt_tools WHERE persona_id = ? AND status = ? ORDER BY created_ts DESC",
                (persona_id, status),
            ).fetchall()
        return {
            "tools": [
                {
                    "tool_id": row["tool_id"],
                    "description": row["description"],
                    "contract": json.loads(row["contract_json"]),
                    "created_ts": row["created_ts"],
                    "expire_at": row["expire_at"],
                    "status": row["status"],
                }
                for row in rows
            ]
        }

    async def retire_tool(self, persona_id: str, tool_id: str) -> dict[str, Any]:
        row = self._fetch(persona_id, tool_id, status="active")
        if row is None:
            raise SelfbuiltToolError(f"工具不存在或不属于该人格: {tool_id}")
        await self._retire_row(row)
        return {"status": "retired"}

    async def _retire_row(self, row: sqlite3.Row) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("UPDATE selfbuilt_tools SET status = 'retired' WHERE tool_id = ?", (row["tool_id"],))
            connection.commit()
        shutil.rmtree(Path(row["work_dir"]), ignore_errors=True)

    async def expire_due(self, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else float(now)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM selfbuilt_tools WHERE status = 'active' AND expire_at IS NOT NULL AND expire_at <= ?",
                (current,),
            ).fetchall()
        for row in rows:
            await self._retire_row(row)
        return {"retired": len(rows)}

    def _fetch(self, persona_id: str, tool_id: str, *, status: str) -> sqlite3.Row | None:
        with self._lock, self._connect() as connection:
            return connection.execute(
                "SELECT * FROM selfbuilt_tools WHERE tool_id = ? AND persona_id = ? AND status = ?",
                (tool_id, persona_id, status),
            ).fetchone()

    def contracts_for(self, persona_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT tool_id, description, contract_json FROM selfbuilt_tools "
                "WHERE persona_id = ? AND status = 'active' ORDER BY created_ts DESC",
                (persona_id,),
            ).fetchall()
        contracts: list[dict[str, Any]] = []
        for row in rows:
            contract = json.loads(row["contract_json"])
            contracts.append(
                {
                    "action_name": row["tool_id"],
                    "description": row["description"],
                    "params": contract.get("params", {}),
                    "returns": contract.get("returns", {}),
                    "permission": "persona_selfbuilt",
                }
            )
        return contracts


__all__ = [
    "ASTSecurityError",
    "FORBIDDEN_CALLS",
    "FORBIDDEN_MODULES",
    "SelfbuiltToolError",
    "SelfbuiltToolManager",
    "scan_code",
]
