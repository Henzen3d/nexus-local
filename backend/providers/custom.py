"""Helpers for private, per-user custom OpenAI-compatible providers."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlparse

from backend.web_search.reader import is_safe_public_url

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


async def validate_custom_base_url(raw_url: str) -> str:
    """Validate and normalize a custom provider Base URL.

    Enforces HTTPS, a valid hostname, no embedded credentials, and SSRF
    protection via ``is_safe_public_url`` (blocks localhost, private/link-local
    IPs, Docker internal addresses, and cloud metadata endpoints).
    """
    normalized = (raw_url or "").strip().rstrip("/")
    if not normalized:
        raise ValueError("URL base obrigatória.")

    try:
        parsed = urlparse(normalized)
    except Exception as exc:
        raise ValueError("URL base inválida.") from exc

    if parsed.scheme.lower() != "https":
        raise ValueError("A URL base do provedor deve usar HTTPS.")
    if not parsed.hostname:
        raise ValueError("A URL base precisa informar um domínio válido.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("A URL base não pode conter usuário ou senha embutidos.")

    if not await is_safe_public_url(normalized):
        raise ValueError(
            "URL base bloqueada por segurança: apenas endereços HTTPS públicos são permitidos."
        )

    return normalized


def make_custom_provider_id(user_id: str, name: str) -> str:
    """Generate a deterministic-prefix, collision-safe provider id for a user."""
    uid_clean = _NON_ALNUM_RE.sub("", (user_id or "").lower())[:8] or "user"
    nfkd = unicodedata.normalize("NFKD", (name or "").strip().lower())
    ascii_name = nfkd.encode("ascii", "ignore").decode("ascii")
    slug = _NON_ALNUM_RE.sub("-", ascii_name).strip("-")[:32] or "provider"
    return f"custom_{uid_clean}_{slug}"
