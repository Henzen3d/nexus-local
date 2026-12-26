"""Checagem de ``Origin`` no handshake do WebSocket (plano 12 §6, Intelligent UI).

Navegador sempre manda ``Origin`` ao abrir um WebSocket, e o WebSocket não obedece
CORS: qualquer site aberto na mesma máquina poderia tentar falar com ``/ws/chat``
(cross-site WebSocket hijacking). O token JWT na query já impede o uso sem
credencial; esta checagem é a segunda camada, a mesma que o ``security.spec.ts``
do AnswerUI testa.

Regra:

- sem ``Origin`` (cliente que não é navegador: testes, scripts) → passa;
- ``Origin`` cujo ``host[:porta]`` é o mesmo do cabeçalho ``Host`` → passa
  (produção atrás do nginx e dev pelo proxy do Vite caem aqui);
- ``Origin`` na lista ``ALLOWED_ORIGINS`` (a mesma do CORS) → passa
  (dev com ``VITE_WS_URL`` apontando direto para o backend);
- qualquer outra coisa, inclusive ``Origin: null`` → recusado antes do ``accept``.
"""

from __future__ import annotations

import os
from typing import Iterable
from urllib.parse import urlsplit

DEFAULT_DEV_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")

_ALLOWED_ORIGIN_SCHEMES = frozenset({"http", "https"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def allowed_origins_from_env() -> list[str]:
    """``ALLOWED_ORIGINS`` do ``.env`` (separado por vírgula) ou os padrões de dev.

    Usada pelo CORS em ``backend/main.py`` e pelo WebSocket: uma lista só.
    """
    raw = os.getenv("ALLOWED_ORIGINS", "")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    return origins or list(DEFAULT_DEV_ORIGINS)


def _parse_origin(origin: str) -> tuple[str, str, int] | None:
    """Retorna ``(scheme, host, port_efetiva)`` para origens http(s); None caso contrário."""
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in _ALLOWED_ORIGIN_SCHEMES or not host:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
    return scheme, host, effective_port


def _parse_host_header(host_header: str) -> tuple[str, int | None] | None:
    """Parseia ``Host`` em ``(host, port_ou_None)`` preservando ``:80``/``:443`` explícitos."""
    raw = (host_header or "").strip().lower()
    if not raw:
        return None
    try:
        parts = urlsplit(f"//{raw}")
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return host, port


def _matches_host(origin_parts: tuple[str, str, int], host_header: str) -> bool:
    parsed_host = _parse_host_header(host_header)
    if parsed_host is None:
        return False
    origin_scheme, origin_host, origin_port = origin_parts
    host_name, host_port = parsed_host
    if origin_host != host_name:
        return False
    if host_port is not None:
        # Quando Host informa porta explícita (ex.: :443 ou :80), exige esquema compatível.
        return origin_port == host_port and (
            (host_port == 443 and origin_scheme == "https")
            or (host_port == 80 and origin_scheme == "http")
            or host_port not in (80, 443)
        )
    # Sem porta explícita no Host: aceita http/https somente na porta padrão do próprio esquema.
    return origin_port == _DEFAULT_PORTS[origin_scheme]


def is_origin_allowed(
    origin: str | None,
    host: str | None,
    allowed_origins: Iterable[str] | None = None,
    *,
    strict_origins: bool | None = None,
) -> bool:
    """Decide se o ``Origin`` do handshake pode abrir o WebSocket."""
    if origin is None or not origin.strip():
        return True
    origin_parts = _parse_origin(origin)
    if origin_parts is None:  # "null", ftp://, ws://, lixo, esquema sem host
        return False

    allowed = (
        list(allowed_origins)
        if allowed_origins is not None
        else allowed_origins_from_env()
    )
    if strict_origins is None:
        strict_origins = os.getenv("NEXUS_WS_STRICT_ORIGINS", "false").lower() in ("1", "true", "yes")

    if not (strict_origins and allowed) and host and _matches_host(origin_parts, host):
        return True

    origin_lower = origin.strip().rstrip("/").lower()
    for candidate in allowed:
        if candidate.strip().rstrip("/").lower() == origin_lower:
            return True
    return False
