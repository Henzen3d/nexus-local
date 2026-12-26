"""Proteção anti-SSRF com IP pinning contra DNS rebinding (TOCTOU).

Resolve o DNS uma única vez antes de abrir o socket TCP, rejeita qualquer
resposta contendo IPs privados/loopback/link-local/reservados e conecta
diretamente no IP público validado — preservando ``Host`` e SNI TLS no
``httpcore`` / ``httpx``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import typing

import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend


class SSRFBlockedError(httpcore.ConnectError):
    """Levantada quando um destino HTTP(S) resolve para IP não-público ou host proibido."""


def is_private_ip(addr: str) -> bool:
    """True para IPs privados, loopback, link-local, multicast, reservados ou IPv4-mapped privados."""
    try:
        ip = ipaddress.ip_address((addr or "").strip().strip("[]"))
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def resolve_public_ip(host: str, port: int, *, allow_private_env: bool = False) -> str:
    """Resolve ``host`` e garante que todos os endereços retornados são públicos."""
    clean_host = (host or "").strip().strip("[]").lower()
    if not clean_host:
        raise SSRFBlockedError("Host vazio bloqueado por política anti-SSRF.")
    if clean_host == "localhost" or clean_host.endswith((".local", ".internal", ".localhost")):
        raise SSRFBlockedError(f"Host local/interno bloqueado por política anti-SSRF: {clean_host}")

    if allow_private_env and os.getenv("WEB_SEARCH_ALLOW_PRIVATE_HTTP", "false").lower() in ("1", "true", "yes"):
        return clean_host

    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: socket.getaddrinfo(clean_host, port or 443, proto=socket.IPPROTO_TCP),
            ),
            timeout=3.0,
        )
    except Exception as exc:
        raise SSRFBlockedError(f"Falha ao resolver DNS público para {clean_host}.") from exc

    addrs: list[str] = []
    seen: set[str] = set()
    for info in infos:
        ip_str = info[4][0]
        if ip_str not in seen:
            seen.add(ip_str)
            addrs.append(ip_str)

    if not addrs:
        raise SSRFBlockedError(f"Nenhum endereço IP retornado para {clean_host}.")
    if any(is_private_ip(a) for a in addrs):
        raise SSRFBlockedError(f"Destino privado/reservado bloqueado por política anti-SSRF: {clean_host}")

    return addrs[0]


class PublicOnlyNetworkBackend(AnyIOBackend):
    """Backend ``httpcore`` que fixa o IP público validado em ``connect_tcp``."""

    def __init__(self, *, allow_private_env: bool = False) -> None:
        super().__init__()
        self._allow_private_env = allow_private_env

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned_ip = await resolve_public_ip(
            host,
            port,
            allow_private_env=self._allow_private_env,
        )
        return await super().connect_tcp(
            pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class PublicOnlyAsyncTransport(httpx.AsyncHTTPTransport):
    """Transporte ``httpx`` assíncrono com bloqueio SSRF e IP pinning por conexão."""

    def __init__(self, *, allow_private_env: bool = False, **kwargs: typing.Any) -> None:
        super().__init__(**kwargs)
        self._pool._network_backend = PublicOnlyNetworkBackend(
            allow_private_env=allow_private_env
        )
