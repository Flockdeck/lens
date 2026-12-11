"""The attempts a model-backed enricher makes for one session: the retries, the token count and
the mapping of the model's answer to an EnrichmentResult, shared by every provider."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import ValidationError

from lens.enrich.base import EnrichmentError, EnrichmentResult, RiskNote, StuckPoint
from lens.enrich.prompt import PROMPT_VERSION, LLMEnrichment, build_user_message, supplied_seqs
from lens.recording.models import Analysis

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reply:
    """One answer from a model, in the terms the attempts need."""

    text: str
    input_tokens: int
    output_tokens: int
    # The answer was cut off at the output limit.
    truncated: bool = False
    # The model declined to answer.
    refused: bool = False
    # The provider's own name for why the answer ended, for the log.
    stop_reason: str | None = None


# Asks the model about a user message with an output limit, raising EnrichmentError when the
# provider fails.
Ask = Callable[[str, int], Awaitable[Reply]]


async def enrich_with_attempts(
    ask: Ask,
    analysis: Analysis,
    *,
    model: str,
    max_tokens: int,
    max_attempts: int,
    limit_name: str,
) -> EnrichmentResult:
    """Ask about `analysis` until the model gives a valid answer, at most `max_attempts` times.
    An answer cut off at `max_tokens` is asked again once with twice the room; `limit_name` is
    what the provider calls that limit. A failure carries the tokens spent so far."""
    user_message = build_user_message(analysis)
    input_tokens = 0
    output_tokens = 0
    grew = False
    parsed: LLMEnrichment | None = None

    def fail(message: str) -> EnrichmentError:
        return EnrichmentError(
            message, retryable=False, input_tokens=input_tokens, output_tokens=output_tokens
        )

    for attempt in range(1, max_attempts + 1):
        try:
            reply = await ask(user_message, max_tokens)
        except EnrichmentError as exc:
            # Carry what earlier attempts already spent.
            exc.input_tokens, exc.output_tokens = input_tokens, output_tokens
            raise
        input_tokens += reply.input_tokens
        output_tokens += reply.output_tokens

        if reply.refused:
            raise fail("model refused to enrich the session")
        if reply.truncated:
            # The same request would be cut off again: retry once with more room, then stop.
            if grew:
                raise fail(f"output truncated at {limit_name}={max_tokens}")
            grew = True
            max_tokens *= 2
            log.warning("output hit %s, retrying with %s=%d", limit_name, limit_name, max_tokens)
            continue

        try:
            parsed = LLMEnrichment.model_validate_json(reply.text)
            break
        except ValidationError as exc:
            # Log counts and the stop reason only: error details can echo model output.
            log.warning(
                "malformed enrichment output attempt=%d/%d errors=%d stop_reason=%s",
                attempt,
                max_attempts,
                exc.error_count(),
                reply.stop_reason,
            )

    if parsed is None:
        raise fail(f"model returned no valid output in {max_attempts} attempts")
    return _result(parsed, supplied_seqs(analysis), input_tokens, output_tokens, model)


def _result(
    parsed: LLMEnrichment, allowed_seqs: set[int], input_tokens: int, output_tokens: int, model: str
) -> EnrichmentResult:
    """The result of a valid answer. The model may only refer to seqs it was given; anything
    else is dropped or nulled."""
    return EnrichmentResult(
        summary=parsed.summary,
        category=parsed.category,
        outcome=parsed.outcome,
        frustration=parsed.frustration,
        stuck_points=[
            StuckPoint(
                description=s.description,
                approx_seq=s.approx_seq if s.approx_seq in allowed_seqs else None,
            )
            for s in parsed.stuck_points
        ],
        prompt_feedback=parsed.prompt_feedback,
        model_fit=parsed.model_fit,
        model_fit_reason=parsed.model_fit_reason,
        risk_notes=[
            RiskNote(seq=r.seq, explanation=r.explanation)
            for r in parsed.risk_notes
            if r.seq in allowed_seqs
        ],
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model=model,
        prompt_version=PROMPT_VERSION,
    )
