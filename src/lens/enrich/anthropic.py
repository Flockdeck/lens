"""Enricher backed by the Anthropic Messages API with schema-constrained JSON output.

Opt-in and remote: it is used only when ENRICHER=anthropic and ANTHROPIC_API_KEY are set. The
default (mock) and the local Ollama enricher send nothing anywhere."""

import logging
from typing import Any

import anthropic

from lens.config import Settings
from lens.enrich.attempts import Reply, enrich_with_attempts
from lens.enrich.base import EnrichmentError, EnrichmentResult
from lens.enrich.prompt import SYSTEM_PROMPT, output_schema
from lens.recording.models import Analysis

log = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = 4096


class AnthropicEnricher:
    def __init__(
        self,
        client: Any,
        model: str,
        *,
        max_output_attempts: int = 3,
        max_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> None:
        # `client` is an anthropic.AsyncAnthropic (or a test fake with the same
        # `messages.create` coroutine).
        self._client = client
        self._model = model
        self._max_attempts = max_output_attempts
        self._max_tokens = max_tokens

    @classmethod
    def from_settings(cls, settings: Settings) -> "AnthropicEnricher":
        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else ""
        if not key.strip():
            raise ValueError("ANTHROPIC_API_KEY is required when ENRICHER=anthropic")
        # The one place anything leaves this machine, and only when ENRICHER=anthropic is chosen
        # on purpose: the bounded digest (prompts, final messages, trimmed failures, metrics),
        # never the raw recording. The log line says so once, and carries no content.
        log.warning(
            "ENRICHER=anthropic: session digests are sent to the Anthropic API",
            extra={"model": settings.anthropic_model},
        )
        workspace = (settings.anthropic_workspace_id or "").strip()
        headers = {"anthropic-workspace-id": workspace} if workspace else None
        client = anthropic.AsyncAnthropic(api_key=key, default_headers=headers)
        return cls(client, settings.anthropic_model)

    async def aclose(self) -> None:
        close = getattr(self._client, "close", None)  # a test fake may have none
        if close is not None:
            await close()

    async def enrich(self, analysis: Analysis) -> EnrichmentResult:
        return await enrich_with_attempts(
            self._ask,
            analysis,
            model=self._model,
            max_tokens=self._max_tokens,
            max_attempts=self._max_attempts,
            limit_name="max_tokens",
        )

    async def _ask(self, user_message: str, max_tokens: int) -> Reply:
        message = await self._call(user_message, max_tokens)
        return Reply(
            text="".join(b.text for b in message.content if b.type == "text"),
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
            truncated=message.stop_reason == "max_tokens",
            refused=message.stop_reason == "refusal",
            stop_reason=message.stop_reason,
        )

    async def _call(self, user_message: str, max_tokens: int) -> Any:
        try:
            return await self._client.messages.create(
                model=self._model,
                max_tokens=max_tokens,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_message}],
                output_config={"format": {"type": "json_schema", "schema": output_schema()}},
            )
        except (anthropic.RateLimitError, anthropic.APIConnectionError) as exc:
            # APITimeoutError is an APIConnectionError.
            raise EnrichmentError(f"{type(exc).__name__} from Anthropic", retryable=True) from exc
        except anthropic.APIStatusError as exc:
            retryable = exc.status_code >= 500 or exc.status_code in (408, 409, 529)
            raise EnrichmentError(
                f"Anthropic API error status={exc.status_code}{_reason(exc)}", retryable=retryable
            ) from exc


def _reason(exc: anthropic.APIStatusError) -> str:
    """The API's own account of a rejection, such as ` (invalid_request_error: ...)`.

    It describes the request's shape, not its content, and is clipped to stay short.
    """
    error = exc.body.get("error") if isinstance(exc.body, dict) else None
    if not isinstance(error, dict):
        return ""
    kind, message = error.get("type"), error.get("message")
    if not isinstance(message, str):
        return ""
    return f" ({kind if isinstance(kind, str) else 'error'}: {message[:200]})"
