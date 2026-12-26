from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import AsyncIterator, List, Dict, Any, Optional
import asyncio
import httpx
import hashlib
import time
import json
import re

from backend.logging_config import get_logger

logger = get_logger(__name__)


# ── Pool HTTP compartilhado ───────────────────────────────────────────────────
# Antes, cada chamada a um provedor criava um httpx.AsyncClient novo: handshake
# TCP + TLS a cada turno de chat (~100-300 ms de latência extra e mais CPU).
# Um cliente único por event loop reaproveita conexões keep-alive entre turnos.
_shared_client: Optional[httpx.AsyncClient] = None
_shared_client_loop: Optional[asyncio.AbstractEventLoop] = None
_public_client: Optional[httpx.AsyncClient] = None
_public_client_loop: Optional[asyncio.AbstractEventLoop] = None


def get_http_client() -> httpx.AsyncClient:
    """Cliente httpx com pool de conexões, criado preguiçosamente no loop atual."""
    global _shared_client, _shared_client_loop
    loop = asyncio.get_running_loop()
    if _shared_client is None or _shared_client.is_closed or _shared_client_loop is not loop:
        _shared_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=20, keepalive_expiry=60.0),
            follow_redirects=False,
        )
        _shared_client_loop = loop
    return _shared_client


def get_public_http_client() -> httpx.AsyncClient:
    """Cliente httpx com IP pinning anti-SSRF para provedores privados/customizados."""
    global _public_client, _public_client_loop
    loop = asyncio.get_running_loop()
    if _public_client is None or _public_client.is_closed or _public_client_loop is not loop:
        from backend.net_safety import PublicOnlyAsyncTransport

        limits = httpx.Limits(max_connections=64, max_keepalive_connections=20, keepalive_expiry=60.0)
        _public_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
            follow_redirects=False,
            transport=PublicOnlyAsyncTransport(allow_private_env=False, limits=limits),
        )
        _public_client_loop = loop
    return _public_client


async def close_http_client() -> None:
    global _shared_client, _public_client
    for client in (_shared_client, _public_client):
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass
    _shared_client = None
    _public_client = None


@asynccontextmanager
async def _pooled_client(timeout: float = 120.0):
    """Drop-in para ``async with httpx.AsyncClient(timeout=...)`` que NÃO fecha o pool.

    O ``timeout`` é mantido na assinatura por compatibilidade; o pool usa
    read=120s (o maior valor usado), suficiente para streaming de respostas longas.
    """
    yield get_http_client()


@asynccontextmanager
async def _provider_client(timeout: float = 120.0, *, enforce_public_ip: bool = False):
    """Usa o pool com IP pinning para provedores customizados; preserva _pooled_client nos demais."""
    if enforce_public_ip:
        yield get_public_http_client()
    else:
        async with _pooled_client(timeout=timeout) as client:
            yield client


class RateLimitError(Exception):
    """
    Raised when a provider returns HTTP 429 Too Many Requests.
    Carries the Retry-After value (seconds) from the response header, if present.
    """
    status_code: int = 429

    def __init__(self, retry_after: int | None = None, provider: str | None = None):
        self.retry_after = retry_after
        self.provider = provider
        self.status_code = 429
        super().__init__(
            f"Rate limit exceeded{f' on {provider}' if provider else ''}"
            f"{f' — retry after {retry_after}s' if retry_after else ''}"
        )


def _chat_request_shape(payload: dict) -> str:
    """Describe the submitted chat payload using only counts and known parameters."""
    fields = ("model", "messages", "stream", "temperature", "max_tokens",
              "reasoning_effort", "reasoning", "effort", "think", "response_format")
    messages = payload["messages"]
    text_chars = images = 0
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            text_chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text" and isinstance(part.get("text"), str):
                        text_chars += len(part["text"])
                    elif part.get("type") == "image_url":
                        images += 1
    effort = payload.get("reasoning_effort", payload.get("effort"))
    if isinstance(payload.get("reasoning"), dict):
        effort = payload["reasoning"].get("effort")
    if type(payload.get("think")) is bool:
        effort = "on" if payload["think"] else "off"
    if effort not in ("none", "off", "on", "minimal", "low", "medium", "high", "xhigh", "max"):
        effort = "-"
    max_tokens = payload.get("max_tokens")
    temperature = payload.get("temperature")
    return (
        f"fields={','.join(field for field in fields if field in payload)} "
        f"messages={len(messages)} text_chars={text_chars} images={images} "
        f"max_tokens={max_tokens if type(max_tokens) is int else '-'} "
        f"temperature={temperature if type(temperature) in (float, int) else '-'} effort={effort}"
    )


class ProviderHTTPError(RuntimeError):
    """
    Normalized HTTP error from an LLM provider adapter.
    Inherits RuntimeError for backward compatibility while exposing structured status_code.
    """
    def __init__(self, status_code: int, message: str, provider: str | None = None, *, request_shape: str | None = None):
        self.status_code = int(status_code)
        self.provider = provider
        self.request_shape = request_shape
        super().__init__(message)


class BaseProvider(ABC):
    supports_response_format: bool = False

    def __init__(self, api_key: str, base_url: str, *, enforce_public_ip: bool = False):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.enforce_public_ip = enforce_public_ip

    @abstractmethod
    async def stream_chat(
        self,
        model: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 4096,
        reasoning_effort: Optional[str] = None,
        reasoning_control: Optional[str] = None,
    ) -> AsyncIterator[str]:
        ...


class OpenAICompatProvider(BaseProvider):
    """
    Adapter for all OpenAI-compatible providers (Groq, OpenRouter,
    Gemini OpenAI-compat, Cerebras, NVIDIA NIM, SambaNova, SiliconFlow...).
    """
    supports_response_format: bool = True

    async def stream_chat(
        self,
        model: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 4096,
        reasoning_effort: Optional[str] = None,
        reasoning_control: Optional[str] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[str]:
        headers = {
            "Content-Type": "application/json",
        }
        if self.api_key and self.api_key.strip():
            headers["Authorization"] = f"Bearer {self.api_key.strip()}"


        # OpenRouter requires these headers for free tier ranking
        if "openrouter" in self.base_url:
            headers["HTTP-Referer"] = "https://nexuslocal.app"
            headers["X-Title"] = "NexusLocal"

        from backend.providers.reflection import strip_provider_private_fields
        messages = strip_provider_private_fields(messages)

        model_lower = (model or "").lower()
        is_reasoning_capable = bool(
            reasoning_effort
            or (reasoning_control and reasoning_control not in ("none", ""))
            or any(k in model_lower for k in ("deepseek-r1", "deepseek-reasoner", "qwq", "hy4", "hunyuan", "qwen-max", "thinking", "reasoning", "reasoner"))
            or re.search(r"(?:^|[\/\-_])(o1|o3|o4|r1)(?:[\-_]|$)", model_lower)
        )
        if is_reasoning_capable and (max_tokens is None or max_tokens <= 4096):
            max_tokens = 8192

        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if response_format:
            payload["response_format"] = response_format

        if reasoning_effort and reasoning_control:
            from backend.reasoning.payload import build_effort_payload
            payload = build_effort_payload(
                control=reasoning_control,
                level=reasoning_effort,
                base_payload=payload,
            )

        async with _provider_client(timeout=120.0, enforce_public_ip=self.enforce_public_ip) as client:
            async with client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            ) as response:
                if response.status_code != 200:
                    if response.status_code == 429:
                        retry_after_raw = response.headers.get("Retry-After")
                        retry_after = int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None
                        raise RateLimitError(retry_after=retry_after, provider=self.base_url)
                    body = await response.aread()
                    detail = body.decode(errors="replace")
                    if response.status_code == 403:
                        raise ProviderHTTPError(
                            403,
                            "Provider error 403 (access_denied): a chave de API foi rejeitada "
                            "pelo provedor (inválida, expirada, sem saldo/plano ou sem permissão "
                            f"para este modelo). Confira a chave e a conta no console do provedor. "
                            f"Detalhe: {detail}",
                            provider=self.base_url,
                        )
                    raise ProviderHTTPError(
                        response.status_code,
                        f"Provider error {response.status_code}: {detail}",
                        provider=self.base_url,
                        request_shape=_chat_request_shape(payload) if response.status_code in (400, 422) else None,
                    )

                in_thinking = False
                has_yielded_answer = False
                finish_reason = None
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    try:
                        import json
                        chunk = json.loads(data)
                        choices = chunk.get("choices") or []
                        if choices:
                            choice = choices[0]
                            finish_reason = choice.get("finish_reason") or finish_reason
                            delta = choice.get("delta", {})
                        else:
                            delta = {}
                        
                        # 1. Check for OpenAI/DeepSeek standard `reasoning_content`
                        reasoning_content = delta.get("reasoning_content")
                        content = delta.get("content")

                        # 2. Parse Mistral's or other structured content if it comes as a dict or list
                        # Mistral sometimes sends list of dicts in content chunk:
                        # [{'type': 'thinking', 'thinking': [{'type': 'text', 'text': '...'}]}]
                        structured_thinking = ""
                        structured_text = ""
                        
                        if content is not None:
                            # Content can be a string, a list, or a dict depending on the model's output
                            if isinstance(content, list):
                                for item in content:
                                    if isinstance(item, dict):
                                        item_type = item.get("type")
                                        if item_type == "thinking":
                                            # It can contain a nested list of text items
                                            nested = item.get("thinking", [])
                                            if isinstance(nested, list):
                                                for n in nested:
                                                    if isinstance(n, dict) and n.get("type") == "text":
                                                        structured_thinking += n.get("text", "")
                                            elif isinstance(nested, str):
                                                structured_thinking += nested
                                        elif item_type == "text":
                                            structured_text += item.get("text", "")
                            elif isinstance(content, dict):
                                item_type = content.get("type")
                                if item_type == "thinking":
                                    nested = content.get("thinking", [])
                                    if isinstance(nested, list):
                                        for n in nested:
                                            if isinstance(n, dict) and n.get("type") == "text":
                                                structured_thinking += n.get("text", "")
                                    elif isinstance(nested, str):
                                        structured_thinking += nested
                                elif item_type == "text":
                                    structured_text += content.get("text", "")
                            elif isinstance(content, str):
                                # It could be a string representation of a JSON list/dict because of parsing issues
                                content_stripped = content.strip()
                                if (content_stripped.startswith("[") and content_stripped.endswith("]")) or (content_stripped.startswith("{") and content_stripped.endswith("}")):
                                    try:
                                        # Replace single quotes with double quotes to make it valid JSON if needed
                                        # (Mistral sometimes prints python repr in ollama/some backends, or actual JSON string)
                                        normalized_json = content_stripped.replace("'", '"')
                                        parsed_content = json.loads(normalized_json)
                                        if isinstance(parsed_content, list):
                                            for item in parsed_content:
                                                if isinstance(item, dict):
                                                    item_type = item.get("type")
                                                    if item_type == "thinking":
                                                        nested = item.get("thinking", [])
                                                        if isinstance(nested, list):
                                                            for n in nested:
                                                                if isinstance(n, dict) and n.get("type") == "text":
                                                                    structured_thinking += n.get("text", "")
                                                        elif isinstance(nested, str):
                                                            structured_thinking += nested
                                                    elif item_type == "text":
                                                        structured_text += item.get("text", "")
                                        elif isinstance(parsed_content, dict):
                                            item_type = parsed_content.get("type")
                                            if item_type == "thinking":
                                                nested = parsed_content.get("thinking", [])
                                                if isinstance(nested, list):
                                                    for n in nested:
                                                        if isinstance(n, dict) and n.get("type") == "text":
                                                            structured_thinking += n.get("text", "")
                                                elif isinstance(nested, str):
                                                    structured_thinking += nested
                                            elif item_type == "text":
                                                structured_text += parsed_content.get("text", "")
                                    except Exception:
                                        pass

                        # If we extracted structured content, override content/reasoning_content variables
                        if structured_thinking:
                            reasoning_content = (reasoning_content or "") + structured_thinking
                        if structured_text:
                            content = structured_text

                        # If both or either are present, format them
                        chunk_to_yield = ""
                        
                        if reasoning_content:
                            if not in_thinking:
                                chunk_to_yield += "<think>"
                                in_thinking = True
                            chunk_to_yield += reasoning_content
                        
                        if content:
                            if in_thinking:
                                chunk_to_yield += "</think>"
                                in_thinking = False
                            has_yielded_answer = True
                            chunk_to_yield += content
                            
                        if chunk_to_yield:
                            yield chunk_to_yield

                    except Exception:
                        continue

                # Close thinking tag if it was left open
                if in_thinking:
                    yield "</think>\n\n"
                    in_thinking = False

                if (finish_reason == "length" or not has_yielded_answer) and not has_yielded_answer:
                    yield "\n\n[Aviso: O modelo esgotou seu limite de geração durante a etapa de raciocínio. Tente reduzir o esforço de raciocínio ou reformular a pergunta.]"


class CloudflareProvider(BaseProvider):
    """
    Native Cloudflare Workers AI provider.
    Uses the REST endpoint: POST /accounts/{account_id}/ai/run/{model}
    instead of the OpenAI-compatible /v1/chat/completions endpoint.

    The base_url is expected to be:
      https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1
    We extract the account_id and build the correct /ai/run/ URL.
    """

    def _run_url(self, model: str, account_id: str | None = None) -> str:
        if not account_id:
            import re
            m = re.search(r"/accounts/([^/]+)/ai", self.base_url)
            if m:
                account_id = m.group(1)
            else:
                account_id = "unknown"
        return f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"

    async def run_image(
        self,
        model: str,
        prompt: str,
        steps: int = 4,
        account_id: str | None = None,
    ) -> bytes:
        import base64
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "prompt": prompt[:2048],
            "steps": max(1, min(int(steps), 8)),
        }
        url = self._run_url(model, account_id=account_id)

        async with _pooled_client(timeout=60.0) as client:
            response = await client.post(url, headers=headers, json=payload)
            if response.status_code == 429:
                retry_after_raw = response.headers.get("Retry-After")
                retry_after = int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None
                raise RateLimitError(retry_after=retry_after, provider="cloudflare")
            if response.status_code != 200:
                body = response.text
                try:
                    err_json = response.json()
                    errors = err_json.get("errors") or []
                    if errors and isinstance(errors, list) and "message" in errors[0]:
                        msg = errors[0]["message"]
                    else:
                        msg = body
                except Exception:
                    msg = body
                raise RuntimeError(f"Cloudflare error {response.status_code}: {msg}")

            content_type = response.headers.get("content-type", "").lower()
            if "image/" in content_type or "octet-stream" in content_type:
                return response.content

            try:
                data = response.json()
            except Exception:
                return response.content

            if isinstance(data, dict):
                result = data.get("result")
                if isinstance(result, dict) and "image" in result:
                    return base64.b64decode(result["image"])
                elif "image" in data:
                    return base64.b64decode(data["image"])
                elif isinstance(result, str):
                    return base64.b64decode(result)

            raise RuntimeError("Formato de resposta inesperado da Cloudflare Workers AI")

    async def stream_chat(
        self,
        model: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 4096,
        reasoning_effort: Optional[str] = None,
        reasoning_control: Optional[str] = None,
    ) -> AsyncIterator[str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        # Filter out 'system' messages for models that don't support them,
        # merging them into the first user message if needed.
        from backend.providers.reflection import strip_provider_private_fields
        messages = strip_provider_private_fields(messages)
        filtered = []
        system_text = ""
        for msg in messages:
            if msg["role"] == "system":
                system_text += msg["content"] + "\n"
            else:
                filtered.append(msg)
        # Prepend system content to first user message if present
        if system_text and filtered:
            filtered[0] = {
                "role": filtered[0]["role"],
                "content": system_text.strip() + "\n\n" + filtered[0]["content"],
            }
        elif system_text:
            filtered = [{"role": "user", "content": system_text.strip()}]

        payload = {
            "messages": filtered,
            "stream": True,
            "max_tokens": max_tokens,
        }

        url = self._run_url(model)

        async with _provider_client(timeout=120.0, enforce_public_ip=self.enforce_public_ip) as client:
            async with client.stream(
                "POST",
                url,
                headers=headers,
                json=payload,
            ) as response:
                if response.status_code != 200:
                    if response.status_code == 429:
                        retry_after_raw = response.headers.get("Retry-After")
                        retry_after = int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None
                        raise RateLimitError(retry_after=retry_after, provider="cloudflare")
                    body = await response.aread()
                    raise ProviderHTTPError(
                        response.status_code,
                        f"Provider error {response.status_code}: {body.decode(errors='replace')}",
                        provider="cloudflare",
                        request_shape=_chat_request_shape(payload) if response.status_code in (400, 422) else None,
                    )

                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                        # Native CF format: {"response": "token"}
                        response_text = chunk.get("response")
                        if response_text is not None and response_text != "":
                            yield str(response_text)
                        # Also handle OpenAI-compat format in case CF returns it
                        elif "choices" in chunk:
                            delta = chunk["choices"][0].get("delta", {})
                            content = delta.get("content")
                            if content is not None and content != "":
                                yield str(content)
                    except Exception:
                        continue


# Global cache directory for Gemini context caches: hash -> (cache_id, expire_time)
GEMINI_CACHE: Dict[str, tuple] = {}


class GeminiProvider(BaseProvider):
    """
    Native Gemini API Provider with Context Caching.
    If the context is large (>= 130,000 chars, approx 32k tokens), it creates
    and uses a Google Context Cache. Otherwise, it falls back to the OpenAI-compat endpoint.
    """

    async def stream_chat(
        self,
        model: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 4096,
        reasoning_effort: Optional[str] = None,
        reasoning_control: Optional[str] = None,
    ) -> AsyncIterator[str]:
        from backend.providers.reflection import strip_provider_private_fields
        from backend.reasoning.payload import build_gemini_thinking_config
        messages = strip_provider_private_fields(messages)
        thinking_cfg = build_gemini_thinking_config(reasoning_effort)
        # Estimate total character length to check if we should attempt caching
        # Context caching has a minimum token limit of 32,768 tokens (approx 130,000 characters)
        has_multimodal = any(isinstance(m.get("content"), list) for m in messages)
        total_chars = 0 if has_multimodal else sum(len(m.get("content", "")) for m in messages)

        # Prepare headers for Gemini Native API
        headers = {
            "Content-Type": "application/json"
        }
        if self.api_key.startswith("AIzaSy"):
            headers["x-goog-api-key"] = self.api_key
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"

        # We need a specific model ID format for caching, e.g. "models/gemini-1.5-flash"
        model_name = model
        if not model_name.startswith("models/"):
            model_name = f"models/{model_name}"

        # Caching is only viable if there's history to cache (more than 1 message) and total content is large
        if not has_multimodal and len(messages) > 1 and total_chars >= 130000:
            try:
                # Caching prefix includes all messages except the last user query
                prefix_messages = messages[:-1]

                # Format prefix messages to Gemini REST API format
                gemini_contents = []
                system_instruction = None

                for msg in prefix_messages:
                    role = msg["role"]
                    content = msg["content"]
                    if role == "system":
                        system_instruction = {
                            "parts": [{"text": content}]
                        }
                    else:
                        gemini_contents.append({
                            "role": "user" if role == "user" else "model",
                            "parts": [{"text": content}]
                        })

                # Create hash of prefix to identify cached contents
                prefix_str = json.dumps(prefix_messages, sort_keys=True)
                prefix_hash = hashlib.sha256(prefix_str.encode()).hexdigest()

                cache_id = None
                now = time.time()

                # Check if we already have a valid active cache
                if prefix_hash in GEMINI_CACHE:
                    cid, expire = GEMINI_CACHE[prefix_hash]
                    if expire > now + 30:  # 30s grace period
                        cache_id = cid

                if not cache_id:
                    # Create cached content
                    cache_payload = {
                        "model": model_name,
                        "contents": gemini_contents,
                        "ttl": "600s"  # 10 minutes cache TTL
                    }
                    if system_instruction:
                        cache_payload["systemInstruction"] = system_instruction

                    async with _pooled_client(timeout=30.0) as client:
                        r = await client.post(
                            "https://generativelanguage.googleapis.com/v1beta/cachedContents",
                            headers=headers,
                            json=cache_payload
                        )
                        if r.status_code == 200:
                            res_data = r.json()
                            cache_id = res_data["name"]
                            expire_str = res_data.get("expireTime", "")
                            if expire_str:
                                try:
                                    from datetime import datetime

                                    dt = datetime.strptime(expire_str.split(".")[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S")
                                    expire_epoch = dt.timestamp()
                                    GEMINI_CACHE[prefix_hash] = (cache_id, expire_epoch)
                                except Exception:
                                    GEMINI_CACHE[prefix_hash] = (cache_id, now + 600)
                            else:
                                GEMINI_CACHE[prefix_hash] = (cache_id, now + 600)
                            logger.info("✅ Gemini Context Cache criado com sucesso: %s", cache_id)

                if cache_id:
                    # Cache exists! Stream using the cache
                    last_msg = messages[-1]
                    last_gemini_content = [{
                        "role": "user" if last_msg["role"] == "user" else "model",
                        "parts": [{"text": last_msg["content"]}]
                    }]

                    gen_config = {
                        "temperature": temperature,
                        "maxOutputTokens": max_tokens
                    }
                    if thinking_cfg:
                        gen_config["thinkingConfig"] = thinking_cfg

                    payload = {
                        "contents": last_gemini_content,
                        "cachedContent": cache_id,
                        "generationConfig": gen_config
                    }

                    # Call streamGenerateContent
                    async with _provider_client(timeout=120.0, enforce_public_ip=self.enforce_public_ip) as client:
                        async with client.stream(
                            "POST",
                            f"https://generativelanguage.googleapis.com/v1beta/{model_name}:streamGenerateContent?alt=sse",
                            headers=headers,
                            json=payload
                        ) as response:
                            if response.status_code == 200:
                                async for line in response.aiter_lines():
                                    if not line.startswith("data: "):
                                        continue
                                    data = line[6:]
                                    try:
                                        chunk = json.loads(data)
                                        part = chunk["candidates"][0]["content"]["parts"][0]
                                        text = part.get("text")
                                        if text is not None and text != "":
                                            yield str(text)
                                    except Exception:
                                        continue
                                return  # Stream finished successfully!
                            else:
                                logger.error("Gemini cached stream failed (%s), falling back to OpenAICompat...", response.status_code)
            except Exception as e:
                logger.error("Error implementing Gemini Context Caching: %s. Falling back to OpenAICompat...", exc_info=e)

        # Fallback to Native Gemini API if it is an AI Studio key (starts with AIzaSy or AQ.)
        is_ai_studio_key = self.api_key.startswith("AIzaSy") or self.api_key.startswith("AQ.")
        if is_ai_studio_key:
            try:
                # Convert OpenAI messages structure to Gemini native contents
                gemini_contents = []
                system_instruction = None
                
                for msg in messages:
                    role = msg["role"]
                    content = msg["content"]
                    
                    if role == "system":
                        if isinstance(content, str):
                            system_instruction = {"parts": [{"text": content}]}
                        elif isinstance(content, list):
                            parts = []
                            for part in content:
                                if part.get("type") == "text":
                                    parts.append({"text": part["text"]})
                            system_instruction = {"parts": parts}
                    else:
                        parts = []
                        if isinstance(content, str):
                            parts.append({"text": content})
                        elif isinstance(content, list):
                            for part in content:
                                if part.get("type") == "text":
                                    parts.append({"text": part["text"]})
                                elif part.get("type") == "image_url":
                                    img_url = part["image_url"]["url"]
                                    if img_url.startswith("data:"):
                                        try:
                                            header, base64_data = img_url.split(";base64,")
                                            mime_type = header.replace("data:", "")
                                            parts.append({
                                                "inlineData": {
                                                    "mimeType": mime_type,
                                                    "data": base64_data
                                                }
                                            })
                                        except Exception as e:
                                            logger.error("[Gemini Native] Error parsing base64 image:", exc_info=e)
                        
                        gemini_contents.append({
                            "role": "user" if role == "user" else "model",
                            "parts": parts
                        })

                native_gen_config = {
                    "temperature": temperature,
                    "maxOutputTokens": max_tokens
                }
                if thinking_cfg:
                    native_gen_config["thinkingConfig"] = thinking_cfg

                payload = {
                    "contents": gemini_contents,
                    "generationConfig": native_gen_config
                }
                if system_instruction:
                    payload["systemInstruction"] = system_instruction

                # AQ. = OAuth2 access token → Authorization: Bearer header (no ?key=)
                # AIzaSy = standard API key → ?key= URL param (no auth header)
                if self.api_key.startswith("AQ."):
                    native_url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:streamGenerateContent?alt=sse"
                    native_headers = {
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self.api_key}"
                    }
                else:
                    native_url = f"https://generativelanguage.googleapis.com/v1beta/{model_name}:streamGenerateContent?alt=sse"
                    # Chave no header (x-goog-api-key) em vez da query string: não aparece em logs/URLs.
                    native_headers = {"Content-Type": "application/json", "x-goog-api-key": self.api_key}
                
                async with _provider_client(timeout=120.0, enforce_public_ip=self.enforce_public_ip) as client:
                    async with client.stream(
                        "POST",
                        native_url,
                        headers=native_headers,
                        json=payload
                    ) as response:
                        if response.status_code == 200:
                            in_thinking = False
                            async for line in response.aiter_lines():
                                if not line.startswith("data: "):
                                    continue
                                data = line[6:]
                                try:
                                    chunk = json.loads(data)
                                    parts = chunk.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                                    chunk_to_yield = ""
                                    for part in parts:
                                        is_thought = bool(part.get("thought"))
                                        part_text = part.get("text")
                                        if not part_text:
                                            continue
                                        if is_thought:
                                            if not in_thinking:
                                                chunk_to_yield += "<think>"
                                                in_thinking = True
                                            chunk_to_yield += part_text
                                        else:
                                            if in_thinking:
                                                chunk_to_yield += "</think>"
                                                in_thinking = False
                                            chunk_to_yield += part_text
                                    if chunk_to_yield:
                                        yield chunk_to_yield
                                except Exception:
                                    continue
                            if in_thinking:
                                yield "</think>"
                            return  # Stream finished successfully!
                        else:
                            if response.status_code == 429:
                                retry_after_raw = response.headers.get("Retry-After")
                                retry_after = int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None
                                raise RateLimitError(retry_after=retry_after, provider="gemini")
                            body = await response.aread()
                            logger.info("[Gemini Native] API error status=%d", response.status_code)
                            raise ProviderHTTPError(
                                response.status_code,
                                f"[Gemini Native] API error {response.status_code}: {body.decode(errors='replace')}",
                                provider="gemini",
                            )
            except (RuntimeError, RateLimitError):
                raise  # Propagate API errors upward — do NOT swallow into OpenAICompat
            except Exception as e:
                logger.error("[Gemini Native Error] %s. Falling back to OpenAICompat...", exc_info=e)

        # FALLBACK: Use standard OpenAICompatProvider logic
        openai_provider = OpenAICompatProvider(api_key=self.api_key, base_url=self.base_url)
        async for chunk in openai_provider.stream_chat(
            model, messages, temperature, max_tokens,
            reasoning_effort=reasoning_effort, reasoning_control=reasoning_control
        ):
            yield chunk
