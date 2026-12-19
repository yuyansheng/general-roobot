"""原生工具运行时校验层：SSRF/DNS 重绑定防护与路径越权拦截。"""

from __future__ import annotations

import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse


class ToolValidationError(ValueError):
    """工具入参未通过安全校验（会作为 bad_payload 回喂大模型）。"""


class ToolInputValidator:
    BLOCKED_NETWORKS = tuple(
        ipaddress.ip_network(value)
        for value in (
            "0.0.0.0/8",
            "10.0.0.0/8",
            "100.64.0.0/10",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "172.16.0.0/12",
            "192.0.0.0/24",
            "192.0.2.0/24",
            "192.168.0.0/16",
            "198.18.0.0/15",
            "198.51.100.0/24",
            "203.0.113.0/24",
            "224.0.0.0/4",
            "240.0.0.0/4",
            "::1/128",
            "fc00::/7",
            "fe80::/10",
            "ff00::/8",
        )
    )

    @classmethod
    def _is_blocked_ip(cls, value: str) -> bool:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return True
        if address.is_loopback or address.is_private or address.is_link_local:
            return True
        if address.is_multicast or address.is_reserved or address.is_unspecified:
            return True
        return any(address in network for network in cls.BLOCKED_NETWORKS)

    @classmethod
    def validate_url(cls, url: str, allowed_domains: list[str] | None = None) -> str:
        if not isinstance(url, str) or url.strip() == "":
            raise ToolValidationError("网址不能为空")
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            raise ToolValidationError("只允许 http/https 网址，禁止 file:// 等本地协议")
        hostname = parsed.hostname
        if not hostname:
            raise ToolValidationError("网址缺少主机名")
        if allowed_domains:
            host_lower = hostname.lower()
            if not any(
                host_lower == domain.lower().lstrip(".") or host_lower.endswith("." + domain.lower().lstrip("."))
                for domain in allowed_domains
            ):
                raise ToolValidationError(f"域名不在白名单内: {hostname}")
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        except socket.gaierror as exc:
            raise ToolValidationError(f"域名解析失败: {hostname}") from exc
        if not infos:
            raise ToolValidationError(f"域名解析为空: {hostname}")
        for info in infos:
            ip = str(info[4][0])
            if cls._is_blocked_ip(ip):
                raise ToolValidationError(f"网址解析到内网/保留地址，已拒绝: {hostname} -> {ip}")
        return url

    @staticmethod
    def validate_path(file_path: str, allowed_roots: list[Path]) -> Path:
        if not isinstance(file_path, str) or file_path.strip() == "":
            raise ToolValidationError("文件路径不能为空")
        if not allowed_roots:
            raise ToolValidationError("未配置允许访问的根目录")
        try:
            resolved = Path(file_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ToolValidationError(f"文件路径不存在或无法解析: {file_path}") from exc
        for root in allowed_roots:
            try:
                resolved.relative_to(root.expanduser().resolve(strict=True))
            except (ValueError, OSError):
                continue
            return resolved
        raise ToolValidationError(f"文件路径越权，不在允许目录内: {file_path}")


__all__ = ["ToolInputValidator", "ToolValidationError"]
