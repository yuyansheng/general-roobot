"""dsh-pet 本机 HTTP 桥接。

- 运行时端口/token 自动发现：优先读取 dsh-pet 落盘的 ``runtime.json``
  （同时兼容 fork 独立模式的 ``standalone-runtime.json``），找不到时再回退
  环境变量与配置项，不硬编码端口与 token。
- 控制面路径统一为 ``/dsh-pet-7340/*``，鉴权同时携带
  ``X-DSH-Pet-Token``、``Authorization: Bearer`` 与 cookie（兼容 fork 独立模式
  与文档中的 Bearer 口径）。
- 对 fork 与文档存在差异的接口做兼容适配（surface/lock/wait/菜单等），
  适配说明通过 :mod:`.compat` 记录。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote

import httpx

from .compat import record_compat

LOGGER = logging.getLogger("desktop_pet.dshpet")
ROUTE_PREFIX = "/dsh-pet-7340"
_SENTINEL = object()


class DshPetError(RuntimeError):
    """dsh-pet 桥接错误基类。"""


class DshPetUnavailable(DshPetError):
    """dsh-pet 未启动 / 端口不可达 / 请求超时。"""


class DshPetApiError(DshPetError):
    """dsh-pet 返回了业务失败（ok=false 或 HTTP 错误）。"""

    def __init__(self, message: str, *, reason: str = "", status: int | None = None, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status
        self.data = dict(data or {})


@dataclass
class DshPetEndpoint:
    """一个可尝试的 dsh-pet 控制面端点。"""

    base_url: str
    token: str = ""
    source: str = ""
    pet_id: str = ""
    pid: int = 0


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml

        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 发现路径时读取配置失败不影响回退
        return {}


def _resolve_config_tokens(config: str | Path | None) -> dict[str, Any]:
    """允许直接传入配置字典、配置文件路径，或 None（自动读取 config/desktop_pet.yaml）。"""

    if isinstance(config, Mapping):
        return dict(config)
    path = Path(config) if config else project_root() / "config" / "desktop_pet.yaml"
    return _load_yaml(path)


def _as_path(value: Any, root: Path) -> Path | None:
    if not value:
        return None
    try:
        path = Path(str(value)).expanduser()
    except (OSError, ValueError):
        return None
    if not path.is_absolute():
        path = root / path
    return path


def _normalize_base_url(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    base = raw.strip().rstrip("/")
    if base.endswith(ROUTE_PREFIX):
        base = base[: -len(ROUTE_PREFIX)].rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    return base


def _endpoint_from_runtime_file(path: Path, *, fallback_token: str = "", source: str = "") -> DshPetEndpoint | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    data = raw
    for nested_key in ("server", "runtime", "endpoint"):
        if isinstance(data.get(nested_key), dict) and not data.get("port") and not data.get("url"):
            data = data[nested_key]  # type: ignore[assignment]
            break
    token = data.get("token") or data.get("authToken") or data.get("auth_token") or ""
    token = str(token or fallback_token or "")
    base = _normalize_base_url(data.get("url") or data.get("baseUrl") or data.get("base_url"))
    if base is None:
        port_raw = data.get("port")
        if port_raw is None:
            return None
        try:
            port = int(port_raw)
        except (TypeError, ValueError):
            return None
        if not (1 <= port <= 65535):
            return None
        host = str(data.get("host") or "127.0.0.1").strip()
        if host in ("0.0.0.0", "::", "[::]"):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        base = f"http://{host}:{port}"
    pet_id = str(data.get("petId") or data.get("pet_id") or data.get("channel_ref") or "")
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    return DshPetEndpoint(base_url=base, token=token, source=source or str(path), pet_id=pet_id, pid=pid)


def discover_endpoints(
    config: Mapping[str, Any] | str | Path | None = None,
    root: str | Path | None = None,
) -> list[DshPetEndpoint]:
    """按优先级发现 dsh-pet 端点。

    顺序：显式配置的 runtime 文件 → 环境变量指定的 runtime 文件 → 配置目录 /
    默认 fork 目录 / ``$DSH_HOME/dsh-pet`` 下的 runtime 文件 → 环境变量回退 →
    配置文件 ``dsh_pet_url`` 回退。返回值按 base_url+token 去重。
    """

    root_path = Path(root) if root else project_root()
    cfg = _resolve_config_tokens(config)

    env_token = str(os.environ.get("DSH_PET_TOKEN") or "").strip()
    cfg_token = str(cfg.get("dsh_pet_token") or cfg.get("token") or "").strip()
    fallback_token = env_token or cfg_token

    files: list[Path] = []
    seen_files: set[str] = set()

    def add_file(path: Path | None) -> None:
        if path is None:
            return
        key = str(path)
        if key not in seen_files:
            seen_files.add(key)
            files.append(path)

    def add_dir(directory: Path | None) -> None:
        if directory is None:
            return
        for relative in (
            "runtime.json",
            "standalone-runtime.json",
            "data/runtime.json",
            "data/standalone-runtime.json",
            "dsh-pet/runtime.json",
            "dsh-pet/standalone-runtime.json",
        ):
            add_file(directory / relative)

    for key in ("dsh_pet_runtime_file", "runtime_file", "runtime_json_path", "runtime_json"):
        add_file(_as_path(cfg.get(key), root_path))
    for env_key in ("DSH_PET_RUNTIME_FILE", "DSH_PET_RUNTIME_JSON"):
        add_file(_as_path(os.environ.get(env_key), root_path))

    add_dir(_as_path(cfg.get("dsh_pet_dir"), root_path))
    add_dir(_as_path(cfg.get("dsh_pet_home"), root_path))
    add_dir(_as_path(cfg.get("dsh_pet_data_dir"), root_path))
    dsh_home_cfg = _as_path(cfg.get("dsh_home"), root_path)
    if dsh_home_cfg is not None:
        add_dir(dsh_home_cfg / "dsh-pet")
    add_dir(root_path / "runtime_data" / "third_party" / "dsh-pet-fork" / "dsh-pet")
    add_dir(root_path / "runtime_data" / "third_party" / "dsh-pet")
    add_dir(root_path / "runtime_data" / "desktop_pet")
    add_dir(_as_path(os.environ.get("DSH_PET_DIR"), root_path))

    dsh_home = os.environ.get("DSH_HOME")
    home_dir = Path(dsh_home).expanduser() if dsh_home else (Path.home() / ".dsh")
    add_dir(home_dir / "dsh-pet")

    endpoints: list[DshPetEndpoint] = []
    seen_endpoints: set[tuple[str, str]] = set()

    def add_endpoint(endpoint: DshPetEndpoint | None) -> None:
        if endpoint is None:
            return
        key = (endpoint.base_url, endpoint.token)
        if key in seen_endpoints:
            return
        seen_endpoints.add(key)
        endpoints.append(endpoint)

    for path in files:
        endpoint = _endpoint_from_runtime_file(path, fallback_token=fallback_token, source=str(path))
        if endpoint is not None:
            endpoint.pet_id = str(cfg.get("dsh_pet_id") or cfg.get("channel_ref") or "") or endpoint.pet_id
            add_endpoint(endpoint)

    # 环境变量回退：DSH_PET_URL / DSH_PET_BASE_URL / DSH_PET_PORT
    env_url = _normalize_base_url(os.environ.get("DSH_PET_URL") or os.environ.get("DSH_PET_BASE_URL"))
    if env_url is None and os.environ.get("DSH_PET_PORT"):
        try:
            port = int(str(os.environ["DSH_PET_PORT"]))
            host = str(os.environ.get("DSH_PET_HOST") or "127.0.0.1")
            env_url = f"http://{host}:{port}"
        except ValueError:
            env_url = None
    if env_url:
        add_endpoint(
            DshPetEndpoint(
                base_url=env_url,
                token=env_token or cfg_token,
                source="env",
                pet_id=str(cfg.get("dsh_pet_id") or cfg.get("channel_ref") or ""),
            )
        )

    # 配置回退：dsh_pet_url / dsh_pet_base_url / dsh_pet_port
    cfg_url = _normalize_base_url(
        cfg.get("dsh_pet_url") or cfg.get("dsh_pet_base_url") or cfg.get("dsh_pet_endpoint")
    )
    if cfg_url is None and cfg.get("dsh_pet_port"):
        try:
            port = int(cfg["dsh_pet_port"])
            host = str(cfg.get("dsh_pet_host") or "127.0.0.1")
            cfg_url = f"http://{host}:{port}"
        except (TypeError, ValueError):
            cfg_url = None
    if cfg_url:
        add_endpoint(
            DshPetEndpoint(
                base_url=cfg_url,
                token=cfg_token,
                source="config",
                pet_id=str(cfg.get("dsh_pet_id") or cfg.get("channel_ref") or ""),
            )
        )

    return endpoints


class DshPetBridge:
    """``/dsh-pet-7340/*`` 本机异步 HTTP 客户端。"""

    def __init__(
        self,
        base_url: str,
        token: str = "",
        pet_id: str = "main",
        surface: str = "desktop",
        *,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        base = _normalize_base_url(base_url)
        if not base:
            raise ValueError("dsh-pet base_url 不能为空")
        self.base_url = base
        self.api_base = base + ROUTE_PREFIX
        self.token = str(token or "")
        self.pet_id = str(pet_id or "main")
        self.surface = str(surface or "desktop")
        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-DSH-Pet-Token"] = self.token
            headers["Authorization"] = f"Bearer {self.token}"
            headers["Cookie"] = f"dsh_pet_token={self.token}"
        self._client = client or httpx.AsyncClient(timeout=float(timeout), headers=headers)
        self._owns_client = client is None
        self._lock = asyncio.Lock()

    @classmethod
    def from_endpoint(cls, endpoint: DshPetEndpoint, *, pet_id: str | None = None, surface: str = "desktop", timeout: float = 10.0) -> "DshPetBridge":
        return cls(
            endpoint.base_url,
            endpoint.token,
            pet_id or endpoint.pet_id or "main",
            surface,
            timeout=timeout,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # 基础 HTTP
    # ------------------------------------------------------------------

    async def _json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = _SENTINEL,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.api_base}{path}"
        kwargs: dict[str, Any] = {}
        if params:
            kwargs["params"] = {key: value for key, value in params.items() if value is not None}
        if body is not _SENTINEL:
            kwargs["json"] = body
        if timeout is not None:
            kwargs["timeout"] = float(timeout)
        try:
            response = await self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise DshPetUnavailable(f"dsh-pet 不可达（{method} {url}）: {type(exc).__name__}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - 自定义 client/传输异常也按不可达处理
            raise DshPetUnavailable(f"dsh-pet 请求失败（{method} {url}）: {type(exc).__name__}: {exc}") from exc
        status = int(response.status_code)
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            snippet = (response.text or "").strip()[:300]
            data = {"ok": False, "reason": f"http-{status}", "message": snippet}
        return status, data

    @staticmethod
    def _failure_fields(data: Mapping[str, Any]) -> tuple[str, str]:
        reason = str(data.get("reason") or data.get("error") or data.get("error_message") or "")
        message = str(data.get("message") or data.get("error_message") or data.get("error") or "")
        return reason, message

    def _raise_api_error(self, action: str, data: Mapping[str, Any], status: int) -> None:
        reason, message = self._failure_fields(data)
        detail = f"reason={reason}" if reason else f"http={status}"
        if message and message != reason:
            detail += f", message={message}"
        raise DshPetApiError(f"dsh-pet {action} 调用失败（{detail}）", reason=reason, status=status, data=dict(data))

    def _expect_ok(self, action: str, status: int, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("ok") is True:
            return data
        if status < 400 and "ok" not in data and not data.get("error") and not data.get("error_message"):
            # 旧版本/简化 mock 可能不返回 ok 字段，只有数据字段。
            return data
        self._raise_api_error(action, data, status)
        raise AssertionError("unreachable")  # pragma: no cover

    def _params(
        self,
        pet_id: str | None = None,
        lock_id: str | None = None,
        surface: str | None = None,
        extra: Mapping[str, Any] | None = None,
        *,
        include_surface: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        pet = str(pet_id or self.pet_id or "")
        if pet:
            params["pet"] = pet
        if include_surface:
            params["surface"] = str(surface or self.surface or "desktop")
        if lock_id:
            params["lock"] = str(lock_id)
        if extra:
            params.update({key: value for key, value in extra.items() if value is not None})
        return params

    # ------------------------------------------------------------------
    # 探活与状态
    # ------------------------------------------------------------------

    async def probe(self, timeout: float = 1.0) -> bool:
        """本机服务是否可达（任何 <500 的 HTTP 响应都算在线，避免 mock 缺 /state 被误判离线）。"""

        try:
            status, _ = await self._json("GET", "/state", timeout=timeout)
            return status < 500
        except DshPetError:
            return False
        except Exception:  # noqa: BLE001
            return False

    async def state(self) -> dict[str, Any]:
        status, data = await self._json("GET", "/state")
        return self._expect_ok("/state", status, data)

    async def config(self) -> dict[str, Any]:
        status, data = await self._json("GET", "/config")
        return self._expect_ok("/config", status, data)

    async def shutdown(self, timeout: float = 5.0) -> bool:
        """请求 dsh-pet 独立模式根路径 ``POST /shutdown`` 优雅退出。

        仅应由 ``DesktopPetService`` 在关闭「本模块自己拉起的子进程」时调用，
        不要对用户手动启动的 dsh-pet 进程调用。
        """

        try:
            response = await self._client.post(f"{self.base_url}/shutdown", timeout=float(timeout))
            return int(response.status_code) < 400
        except Exception:  # noqa: BLE001 - 关闭阶段失败由调用方走 terminate/kill 兜底
            return False

    # ------------------------------------------------------------------
    # 动作端点
    # ------------------------------------------------------------------

    async def _post_action(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        pet_id: str | None = None,
        lock_id: str | None = None,
        surface: str | None = None,
        wake: bool = True,
        extra_params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        pet = str(pet_id or self.pet_id)
        status = 0
        data: dict[str, Any] = {}
        for attempt in range(2):
            status, data = await self._json(
                "POST",
                path,
                params=self._params(pet, lock_id, surface, extra_params),
                body=body if body is not None else _SENTINEL,
                timeout=timeout,
            )
            if wake and str(data.get("reason") or "") == "sleeping" and attempt == 0 and not lock_id:
                await self.wake(pet_id=pet)
                continue
            break
        return self._expect_ok(path, status, data)

    async def broadcast(
        self,
        text: str,
        *,
        image: str | None = None,
        url: str | None = None,
        duration_ms: int | float | None = None,
        anim: bool = True,
        pet_id: str | None = None,
        lock_id: str | None = None,
        speak: bool = False,
        wake: bool = True,
    ) -> dict[str, Any]:
        if image and url:
            raise ValueError("image 与 url 不能同时提供")
        pet = str(pet_id or self.pet_id)
        body: dict[str, Any] = {"text": str(text), "anim": bool(anim), "petId": pet}
        if duration_ms is not None:
            duration_value = float(duration_ms) if isinstance(duration_ms, float) and not duration_ms.is_integer() else int(duration_ms)
            # fork/新版接口字段名是 duration；文档旧口径写 durationMs，两个都带以兼容两种实现（多余字段会被忽略）。
            body["duration"] = duration_value
            body["durationMs"] = duration_value
        if image:
            body["image"] = str(image)
        if url:
            body["url"] = str(url)
        if speak:
            body["speak"] = True
        return await self._post_action(
            "/broadcast", body, pet_id=pet_id, lock_id=lock_id, wake=wake
        )

    async def clear_bubble(self, pet_id: str | None = None, lock_id: str | None = None) -> dict[str, Any]:
        return await self._post_action("/bubble/clear", {}, pet_id=pet_id, lock_id=lock_id, wake=False)

    async def anim(
        self,
        name: str | None = None,
        *,
        url: str | None = None,
        facing: str | None = None,
        pet_id: str | None = None,
        lock_id: str | None = None,
        wake: bool = True,
    ) -> dict[str, Any]:
        if bool(name) == bool(url):
            raise ValueError("anim 必须且只能提供 name 或 url 之一")
        if facing not in (None, "", "left", "right"):
            raise ValueError("facing 只能是 left 或 right")
        pet = str(pet_id or self.pet_id)
        body: dict[str, Any] = {"petId": pet}
        if name:
            body["name"] = str(name)
        if url:
            body["url"] = str(url)
        if facing:
            body["facing"] = facing
        data = await self._post_action(
            "/anim", body, pet_id=pet_id, lock_id=lock_id, wake=wake
        )
        playback_id = str(data.get("playbackId") or data.get("playback_id") or data.get("id") or "")
        return {"ok": True, "playbackId": playback_id, "playback_id": playback_id, "raw": data}

    async def position(
        self,
        x: float,
        y: float,
        mode: str = "line",
        duration_ms: int | float = 1500,
        *,
        pet_id: str | None = None,
        lock_id: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("line", "spring", "instant"):
            raise ValueError("mode 只能是 line / spring / instant")
        pet = str(pet_id or self.pet_id)
        body: dict[str, Any] = {"x": float(x), "y": float(y), "mode": mode, "petId": pet}
        if mode == "line":
            # fork 接口对 line 模式要求 duration（毫秒）；非 line 模式忽略该字段。
            body["duration"] = int(duration_ms)
        return await self._post_action("/position", body, pet_id=pet_id, lock_id=lock_id, wake=False)

    async def throw(
        self,
        angle: float,
        power: float,
        *,
        pet_id: str | None = None,
        lock_id: str | None = None,
    ) -> dict[str, Any]:
        pet = str(pet_id or self.pet_id)
        return await self._post_action(
            "/throw",
            {"angle": float(angle), "power": float(power), "petId": pet},
            pet_id=pet_id,
            lock_id=lock_id,
            wake=False,
        )

    async def sleep(self, pet_id: str | None = None, lock_id: str | None = None) -> dict[str, Any]:
        return await self._post_action("/sleep", {}, pet_id=pet_id, lock_id=lock_id, wake=False)

    async def wake(self, pet_id: str | None = None, lock_id: str | None = None) -> dict[str, Any]:
        return await self._post_action("/wake", {}, pet_id=pet_id, lock_id=lock_id, wake=False)

    async def lock(
        self,
        ttl_ms: int = 15000,
        owner: str = "bot_choreography",
        *,
        pet_id: str | None = None,
        surface: str | None = None,
    ) -> str:
        """申请演出独占锁，返回 lockId。fork 请求体为 {lockId?, ttl}，旧版为 {owner, ttlMs}，同时携带兼容。"""

        pet = str(pet_id or self.pet_id)
        ttl = int(max(1000, min(int(ttl_ms), 1800000)))
        body = {"ttl": ttl, "ttlMs": ttl, "owner": owner, "petId": pet}
        status = 0
        data: dict[str, Any] = {}
        for attempt in range(4):
            status, data = await self._json("POST", "/lock", params=self._params(pet, None, surface), body=body)
            lock_id = data.get("lockId") or data.get("lock_id") or data.get("id")
            if data.get("ok") is True and isinstance(lock_id, str) and lock_id:
                return lock_id
            reason = str(data.get("reason") or "")
            if reason == "locked" and attempt < 3:
                expires_at = data.get("expiresAt")
                wait = 0.3
                if isinstance(expires_at, (int, float)):
                    wait = max(0.05, min(1.0, float(expires_at) / 1000.0 - time.time() + 0.05))
                await asyncio.sleep(wait)
                continue
            break
        self._raise_api_error("/lock", data, status)
        raise AssertionError("unreachable")  # pragma: no cover

    async def release(self, lock_id: str | None = None, *, force: bool = False, pet_id: str | None = None) -> dict[str, Any]:
        if force:
            body: dict[str, Any] = {"force": True}
        else:
            if not lock_id:
                raise ValueError("release 需要 lock_id，或显式 force=True")
            body = {"lockId": str(lock_id)}
        pet = str(pet_id or self.pet_id)
        status, data = await self._json("POST", "/lock/release", params=self._params(pet, None, None, include_surface=False), body=body)
        if status == 204:
            return {"ok": True}
        return self._expect_ok("/lock/release", status, data)

    async def force_release(self, pet_id: str | None = None) -> dict[str, Any]:
        return await self.release(None, force=True, pet_id=pet_id)

    async def playback(
        self,
        playback_id: str,
        *,
        wait_statuses: Sequence[str] = ("ended", "cancelled"),
        timeout_ms: int = 15000,
        pet_id: str | None = None,
    ) -> dict[str, Any]:
        """等待播放回执。

        新版 dsh-pet 使用 ``?wait=...&timeout=毫秒``（单次最长 10000ms），这里循环等待到
        ``timeout_ms``；若返回 bad-request/404 则回退旧版 ``?wait=...&timeoutMs=...``。
        """

        encoded = quote(str(playback_id), safe="")
        statuses = ",".join(str(item) for item in wait_statuses if str(item))
        total_ms = max(0, int(timeout_ms))
        deadline = time.monotonic() + total_ms / 1000.0
        legacy = False
        last: dict[str, Any] = {}
        while True:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if legacy:
                params: dict[str, Any] = {
                    "wait": "ended,cancelled",
                    "timeoutMs": total_ms,
                }
                request_timeout = max(2.0, total_ms / 1000.0 + 5.0)
                poll_ms = remaining_ms
            else:
                poll_ms = min(remaining_ms, 10000)
                # fork 用 wait+timeout(毫秒,单次<=10000)；文档旧口径用 wait+timeoutMs。
                # 同时携带，服务端会忽略自己不认识的查询参数；若仍被拒绝再走旧版回退。
                params = {"wait": statuses, "timeout": poll_ms, "timeoutMs": total_ms}
                request_timeout = max(2.0, poll_ms / 1000.0 + 5.0)
            status, data = await self._json(
                "GET", f"/playback/{encoded}", params=params, timeout=request_timeout
            )
            if isinstance(data.get("playback"), dict):
                merged = dict(data)
                merged.update(data["playback"])
                data = merged
            if data.get("ok") is False:
                reason = str(data.get("reason") or "")
                if not legacy and (reason == "bad-request" or status in (404, 405)):
                    legacy = True
                    record_compat(
                        "playback_wait_params",
                        "dsh-pet 播放回执等待参数兼容：新版使用 wait+timeout(毫秒,单次<=10000) 循环等待，旧版回退 wait+timeoutMs。",
                    )
                    continue
                self._raise_api_error("/playback", data, status)
            last = data
            state = str(data.get("status") or "").lower()
            if data.get("matched") is True or state in ("ended", "failed", "cancelled"):
                return data
            if not state:
                return data
            if time.monotonic() >= deadline:
                return data
            if poll_ms <= 0:
                await asyncio.sleep(0.05)
            else:
                # 服务端若忽略长轮询立刻返回 playing，避免忙等。
                await asyncio.sleep(0.1)

    async def pose(self, pet_id: str | None = None) -> dict[str, Any]:
        pet = str(pet_id or self.pet_id)
        status, data = await self._json("GET", "/pose", params={"pet": pet})
        return self._expect_ok("/pose", status, data)

    async def environment(
        self,
        *,
        show_bubble: bool = False,
        fresh: bool = False,
        pet_id: str | None = None,
    ) -> dict[str, Any]:
        pet = str(pet_id or self.pet_id)
        params: dict[str, Any] = {}
        if show_bubble:
            params["pet"] = pet
            params["surface"] = self.surface
        if fresh:
            params["fresh"] = "1"
        status, data = await self._json("POST", "/environment", params=params, body={})
        if data.get("ok") is False and str(data.get("reason") or "") == "sleeping" and show_bubble:
            await self.wake(pet_id=pet)
            status, data = await self._json("POST", "/environment", params=params, body={})
        return self._expect_ok("/environment", status, data)

    # 兼容旧调用：environment() 旧版本无参数直接查询
    # （上面的 keyword-only 默认参数已经允许 environment() 无参调用）

    async def work_status(self, status: str, *, task: str | None = None) -> dict[str, Any]:
        raw = str(status or "").strip().lower()
        mapping = {
            "thinking": "thinking",
            "executing": "working",
            "working": "working",
            "result": "result",
            "waiting": "waiting",
            "done": "success",
            "success": "success",
            "error": "error",
        }
        if raw in ("", "idle", "none", "clear"):
            code, data = await self._json("DELETE", "/work-status")
            if code in (200, 202, 204) or data.get("ok") is True:
                return {"ok": True, "state": None}
            return self._expect_ok("/work-status", code, data)
        mapped = mapping.get(raw)
        if mapped is None:
            record_compat(
                "work_status_mapping",
                f"bot.1 传入的 work_status={status!r} 不在 dsh-pet 档位中，已忽略；支持 idle/thinking/executing/waiting/done/error。",
            )
            return {"ok": True, "ignored": True}
        body: dict[str, Any] = {"state": mapped, "status": raw}
        if task is not None:
            body["task"] = str(task)[:40]
        status_code, data = await self._json("POST", "/work-status", body=body)
        if status_code == 204:
            return {"ok": True, "state": mapped}
        if data.get("ok") is True or (status_code < 400 and "ok" not in data):
            return {**data, "ok": True, "state": mapped}
        return self._expect_ok("/work-status", status_code, data)

    # ------------------------------------------------------------------
    # 右键菜单 API（fork owner+labels 形态 + 旧版逐项形态）
    # ------------------------------------------------------------------

    async def register_menu_owner(self, owner: str, labels: Iterable[str], *, target: str = "both") -> tuple[int, dict[str, Any]]:
        body = {"owner": str(owner), "labels": [str(label) for label in labels], "target": target}
        return await self._json("POST", "/menu/item", body=body)

    async def clear_menu_owner(self, owner: str) -> tuple[int, dict[str, Any]]:
        return await self._json("DELETE", "/menu/item", params={"owner": str(owner)})

    async def poll_menu_events(self, owner: str, *, wait_ms: int = 10000, after: int = 0) -> tuple[int, dict[str, Any]]:
        wait = int(max(0, min(int(wait_ms), 10000)))
        params = {
            "owner": str(owner),
            "wait": wait,
            "waitMs": int(wait_ms),
            "after": int(after),
        }
        return await self._json(
            "GET", "/menu/events", params=params, timeout=max(5.0, wait / 1000.0 + 5.0)
        )

    async def register_menu_item_legacy(self, item: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self._json("POST", "/menu/item", body=dict(item))

    async def delete_menu_item_legacy(self, item_id: str) -> tuple[int, dict[str, Any]]:
        return await self._json("DELETE", "/menu/item", params={"id": str(item_id), "item_id": str(item_id)})

    # ------------------------------------------------------------------
    # 保留的内部辅助能力（不再对外注册为 11 个标准动作）
    # ------------------------------------------------------------------

    async def list_notes(self) -> dict[str, Any]:
        status, data = await self._json("GET", "/notes", params=self._params())
        return self._expect_ok("/notes", status, data)

    async def add_note(self, title: str, body: str = "", category: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {"title": title, "body": body}
        if category:
            payload["category"] = category
        status, data = await self._json("POST", "/notes", params=self._params(), body=payload)
        return self._expect_ok("/notes", status, data)

    async def delete_note(self, note_id: str) -> dict[str, Any]:
        status, data = await self._json("DELETE", f"/notes/{quote(str(note_id), safe='')}", params=self._params())
        if status == 204:
            return {"ok": True}
        return self._expect_ok("/notes", status, data)

    async def list_todos(self) -> dict[str, Any]:
        status, data = await self._json("GET", "/todos", params=self._params())
        return self._expect_ok("/todos", status, data)

    async def add_todo(self, text: str, due_at: float | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if due_at is not None:
            payload["dueAt"] = due_at
        status, data = await self._json("POST", "/todos", params=self._params(), body=payload)
        return self._expect_ok("/todos", status, data)

    async def set_todo_done(self, todo_id: str, done: bool) -> dict[str, Any]:
        status, data = await self._json(
            "PATCH", f"/todos/{quote(str(todo_id), safe='')}", params=self._params(), body={"done": bool(done)}
        )
        return self._expect_ok("/todos", status, data)

    async def delete_todo(self, todo_id: str) -> dict[str, Any]:
        status, data = await self._json("DELETE", f"/todos/{quote(str(todo_id), safe='')}", params=self._params())
        if status == 204:
            return {"ok": True}
        return self._expect_ok("/todos", status, data)

    async def set_display(self, display: str) -> dict[str, Any]:
        status, data = await self._json("POST", "/pet-display", body={"id": self.pet_id, "display": display})
        if data.get("ok") is True or "main" in data:
            return {"ok": True, "display": display, **data}
        return self._expect_ok("/pet-display", status, data)

    async def settings_summary(self) -> dict[str, Any]:
        config = await self.config()
        main = config.get("main") if isinstance(config, dict) else None
        if not isinstance(main, dict):
            return {"ok": False, "error_message": "配置缺少 main"}
        pets = []
        for pet in main.get("pets") or []:
            if not isinstance(pet, dict):
                continue
            pets.append(
                {
                    "id": pet.get("id"),
                    "name": pet.get("name"),
                    "size": pet.get("size"),
                    "display": pet.get("display"),
                    "position": pet.get("position"),
                    "whisperEnabled": pet.get("whisperEnabled"),
                    "fixedEnabled": pet.get("fixedEnabled"),
                }
            )
        return {
            "ok": True,
            "pets": pets,
            "settings": {
                "clickSoundEnabled": main.get("clickSoundEnabled"),
                "trayEnabled": main.get("trayEnabled"),
                "voiceEnabled": main.get("voiceEnabled"),
                "voiceName": main.get("voiceName"),
                "voiceVolume": main.get("voiceVolume"),
                "physics": main.get("physics"),
                "font": main.get("font"),
            },
        }

    async def play_animation(self, name: str) -> dict[str, Any]:
        """内部辅助：旧版动作封装（锁 → 点播 → 等回执 → 释放），不对外注册。"""

        lock_id: str | None = None
        try:
            lock_id = await self.lock(15000, "bot_choreography")
            result = await self.anim(name, lock_id=lock_id, wake=True)
            playback_id = str(result.get("playbackId") or "")
            if playback_id:
                receipt = await self.playback(playback_id, timeout_ms=15000)
                result["status"] = receipt.get("status") or "ended"
        finally:
            if lock_id:
                try:
                    await self.release(lock_id)
                except DshPetError:
                    pass
        return result

    async def broadcast_image(self, text: str, url: str) -> dict[str, Any]:
        return await self.broadcast(text or "🖼️", url=url)

    async def broadcast_voice(self, text: str) -> dict[str, Any]:
        return await self.broadcast(text, speak=True)


__all__ = [
    "DshPetApiError",
    "DshPetBridge",
    "DshPetEndpoint",
    "DshPetError",
    "DshPetUnavailable",
    "ROUTE_PREFIX",
    "discover_endpoints",
    "project_root",
]
