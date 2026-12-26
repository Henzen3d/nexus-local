"""Rate limiter em memória (janela deslizante) para endpoints sensíveis.

Projetado para o cenário do NexusLocal: processo único (uvicorn sem workers),
poucos usuários, exposto publicamente via Cloudflare Tunnel. Não precisa de
Redis — um dicionário protegido por lock de asyncio basta e evita dependências.

Uso típico::

    limiter = SlidingWindowLimiter(max_hits=10, window_seconds=15 * 60)
    retry_after = await limiter.hit(f"login:{ip}")
    if retry_after:
        raise HTTPException(429, headers={"Retry-After": str(retry_after)})
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import time
from collections import deque

_DEFAULT_TRUSTED_PROXY_CIDRS = "127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("TRUSTED_PROXY_CIDRS", _DEFAULT_TRUSTED_PROXY_CIDRS)
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        cidr = part.strip()
        if not cidr:
            continue
        try:
            nets.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return nets


def _is_trusted_proxy(peer_host: str | None) -> bool:
    if not peer_host:
        return False
    if peer_host == "testclient":
        return True
    try:
        ip = ipaddress.ip_address(peer_host.strip().strip("[]"))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in _trusted_proxy_networks())


class SlidingWindowLimiter:
    def __init__(self, max_hits: int, window_seconds: float, max_keys: int = 10_000):
        self.max_hits = int(max_hits)
        self.window = float(window_seconds)
        self.max_keys = int(max_keys)
        self._hits: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits.get(key)
        if q is None:
            q = deque()
            self._hits[key] = q
        cutoff = now - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    async def hit(self, key: str) -> int:
        """Registra uma tentativa. Retorna 0 se permitido ou os segundos até liberar."""
        now = time.monotonic()
        async with self._lock:
            q = self._prune(key, now)
            if len(q) >= self.max_hits:
                return max(1, int(q[0] + self.window - now) + 1)
            q.append(now)
            # Evita crescimento ilimitado do dicionário sob scan de IPs.
            if len(self._hits) > self.max_keys:
                for stale in [k for k, dq in self._hits.items() if not dq or dq[-1] <= now - self.window]:
                    self._hits.pop(stale, None)
                if len(self._hits) > self.max_keys:
                    self._hits.clear()
            return 0

    async def reset(self, key: str) -> None:
        async with self._lock:
            self._hits.pop(key, None)


def client_ip(request) -> str:
    """IP do cliente considerando proxy Nginx/Cloudflare apenas se o peer for confiável.

    Evita spoof de ``CF-Connecting-IP`` / ``X-Forwarded-For`` caso o backend
    seja alcançado por um peer fora de ``TRUSTED_PROXY_CIDRS``.
    """
    peer = request.client.host if request.client else None
    if not _is_trusted_proxy(peer):
        return peer or "unknown"
    headers = request.headers
    cf = headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    real = headers.get("x-real-ip")
    if real:
        return real.strip()
    return peer or "unknown"
