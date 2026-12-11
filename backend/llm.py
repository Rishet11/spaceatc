"""backend/llm.py — single Groq entrypoint for all LLM narrative calls.
Returns None on missing key or any error so callers keep their fallbacks.

Each call is a ``chat <model>`` span in Sentry (backend/observability.py) with
the prompt, the reply, finish reason and token usage. Failures that are
swallowed here (so the caller can fall back) are still marked as errors on the
span, which is the only place they were visible before."""
import logging

from backend.config import settings
from backend.observability import chat_span, mark_failed, record_chat_response

logger = logging.getLogger(__name__)

_client = None


def _get_client():
    global _client
    if _client is None:
        from groq import AsyncGroq
        _client = AsyncGroq(api_key=settings.groq_api_key)
    return _client


async def groq_chat(
    prompt: str,
    *,
    system: str | None = None,
    json_mode: bool = False,
    max_tokens: int = 256,
    purpose: str | None = None,
) -> str | None:
    if not settings.groq_api_key:
        return None
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    temperature = 0.3
    if settings.groq_max_tokens > 0:
        max_tokens = settings.groq_max_tokens
    with chat_span(
        settings.groq_model, messages,
        max_tokens=max_tokens, temperature=temperature,
        json_mode=json_mode, purpose=purpose,
    ) as span:
        try:
            kwargs = {"model": settings.groq_model, "messages": messages, "max_completion_tokens": max_tokens, "temperature": temperature}
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            if settings.groq_reasoning_effort:
                kwargs["reasoning_effort"] = settings.groq_reasoning_effort
                span.set_attribute("gen_ai.request.reasoning.level", settings.groq_reasoning_effort)
            resp = await _get_client().chat.completions.create(**kwargs)
            record_chat_response(span, resp)
            text = resp.choices[0].message.content
            if not text or not text.strip():
                mark_failed(span, "empty_content")
                return None
            return text.strip()
        except Exception as e:  # noqa: BLE001
            logger.error("Groq call failed: %s", e)
            mark_failed(span, type(e).__name__)
            return None
