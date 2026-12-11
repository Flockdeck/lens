"""Enricher backed by a LOCAL Ollama server. Nothing leaves the machine.

The base URL must point at this machine (loopback, or host.docker.internal from a container);
anything else is refused when the enricher is built, so a mistyped setting cannot send a
digest to another host. The HTTP client ignores proxy environment variables and does not
follow redirects for the same reason.
"""

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from lens.config import Settings
from lens.enrich.attempts import Reply, enrich_with_attempts
from lens.enrich.base import EnrichmentError, EnrichmentResult
from lens.enrich.prompt import SYSTEM_PROMPT, output_schema
from lens.recording.models import Analysis

log = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = 4096
DEFAULT_NUM_CTX = 16384
LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "host.docker.internal"})


def require_local_url(url: str) -> str:
    """Return `url` without a trailing slash, or raise ValueError if it is not local."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname is None:
        raise ValueError("OLLAMA_URL must be an http(s) URL")
    try:
        parsed.port  # noqa: B018  (raises ValueError for http://localhost:abc or :99999)
    except ValueError:
        raise ValueError("OLLAMA_URL has an invalid port") from None
    if parsed.hostname.lower() not in LOCAL_HOSTS:
        raise ValueError(
            "OLLAMA_URL must point at this machine (127.0.0.1, ::1, localhost or "
            "host.docker.internal); lens never sends recordings to another host"
        )
    return url.rstrip("/")


class OllamaEnricher:
    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 120.0,
        max_output_attempts: int = 3,
        max_tokens: int = MAX_OUTPUT_TOKENS,
        num_ctx: int = DEFAULT_NUM_CTX,
    ) -> None:
        self._base_url = require_local_url(base_url)
        self._model = model
        self._max_attempts = max_output_attempts
        self._max_tokens = max_tokens
        self._num_ctx = num_ctx
        # trust_env=False: never route through a proxy named in the environment.
        self._client = client or httpx.AsyncClient(
            timeout=timeout_seconds, trust_env=False, follow_redirects=False
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "OllamaEnricher":
        return cls(
            settings.ollama_url,
            settings.ollama_model,
            timeout_seconds=settings.ollama_timeout_seconds,
            num_ctx=settings.ollama_num_ctx,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def enrich(self, analysis: Analysis) -> EnrichmentResult:
        return await enrich_with_attempts(
            self._ask,
            analysis,
            model=self._model,
            max_tokens=self._max_tokens,
            max_attempts=self._max_attempts,
            limit_name="num_predict",
        )

    async def _ask(self, user_message: str, max_tokens: int) -> Reply:
        body = await self._call(user_message, max_tokens)
        prompt_tokens = int(body.get("prompt_eval_count") or 0)
        if prompt_tokens >= self._num_ctx:
            # Ollama answers 200 and drops the start of a prompt that does not fit.
            log.warning(
                "prompt filled the context window (%d tokens); raise OLLAMA_NUM_CTX",
                self._num_ctx,
            )
        return Reply(
            text=(body.get("message") or {}).get("content") or "",
            input_tokens=prompt_tokens,
            output_tokens=int(body.get("eval_count") or 0),
            truncated=body.get("done_reason") == "length",
            stop_reason=body.get("done_reason"),
        )

    async def _call(self, user_message: str, max_tokens: int) -> dict[str, Any]:
        payload = {
            "model": self._model,
            "stream": False,
            "format": output_schema(),
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            "options": {"temperature": 0, "num_predict": max_tokens, "num_ctx": self._num_ctx},
        }
        try:
            response = await self._client.post(f"{self._base_url}/api/chat", json=payload)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            # Ollama not running yet, or still loading the model: worth retrying later.
            raise EnrichmentError(
                f"{type(exc).__name__} talking to Ollama", retryable=True
            ) from None
        if response.status_code == 404:
            raise EnrichmentError(
                f"Ollama has no model {self._model!r}; run `ollama pull {self._model}`",
                retryable=False,
            )
        if response.status_code >= 400:
            retryable = response.status_code >= 500 or response.status_code in (408, 429)
            raise EnrichmentError(
                f"Ollama error status={response.status_code}", retryable=retryable
            )
        try:
            body = response.json()
        except ValueError:
            raise EnrichmentError("Ollama returned a non-JSON response", retryable=False) from None
        if not isinstance(body, dict):
            raise EnrichmentError("Ollama returned an unexpected response", retryable=False)
        return body
