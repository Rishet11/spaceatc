"""
backend/observability.py - Sentry Agent Tracing for SpaceATC.

Everything here is a no-op until SENTRY_DSN is set. With it set, every pipeline
run shows up in Sentry as an agent trace:

    invoke_agent spaceatc-negotiation           (one per run / HITL resume)
      execute_tool fetch_tle                    (CelesTrak or bundled cache)
      execute_tool screen_conjunctions          (SGP4 coarse scan + refine)
      invoke_agent operator-<name>              (one per operator bid)
        execute_tool compute_minimum_delta_v    (Clohessy-Wiltshire solver)
      chat <model>                              (Groq rationale, tokens)
      execute_tool content_review               (deterministic gate)
      execute_tool execute_maneuver             (after human approval)

    invoke_agent orbitmind-reflex               (onboard reflex, per band)
      execute_tool retrieve_plays
      chat <model>
      execute_tool content_review

The run before the human-in-the-loop interrupt and the run after it are two
separate traces. They share gen_ai.conversation.id (the LangGraph thread id), so
Sentry groups them into one conversation.

Groq has no Sentry auto-integration, and the LangGraph integration only wraps
invoke/ainvoke (this app streams with astream), so the spans are written by
hand following https://docs.sentry.io/platforms/python/agent-tracing/manual-instrumentation/
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from typing import Any, Iterator

import sentry_sdk
from sentry_sdk.consts import OP, SPANDATA

logger = logging.getLogger(__name__)

PROVIDER = "groq"
_MAX_ATTR_CHARS = 8000


def init_sentry(transport: Any = None) -> bool:
    """Initialise Sentry if SENTRY_DSN is configured. Returns True when enabled.

    ``transport`` is only for tests (capture envelopes without a network).
    """
    from backend.config import settings

    if not settings.sentry_dsn:
        logger.info("SENTRY_DSN not set; agent tracing disabled.")
        return False

    record_io = settings.sentry_record_ai_io
    from sentry_sdk.integrations.logging import LoggingIntegration

    kwargs: dict[str, Any] = dict(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        data_collection={"gen_ai": {"inputs": record_io, "outputs": record_io}},
        # Warnings and errors only: the Groq fallback paths log at ERROR, so a
        # swallowed model failure lands next to the trace it happened in.
        integrations=[LoggingIntegration(level=logging.WARNING)],
    )
    if transport is not None:
        kwargs["transport"] = transport
    sentry_sdk.init(**kwargs)
    logger.info(
        "Sentry agent tracing enabled (env=%s, sample_rate=%s, record_ai_io=%s)",
        settings.sentry_environment, settings.sentry_traces_sample_rate, record_io,
    )
    return True


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _gen_ai_collection(kind: str) -> bool:
    """kind is 'inputs' or 'outputs'. False when Sentry is not initialised."""
    try:
        return bool(sentry_sdk.get_client().options["data_collection"]["gen_ai"][kind])
    except Exception:  # noqa: BLE001 - not initialised / older option layout
        return False


def _to_attr(value: Any) -> Any:
    """Span attributes must be primitives; everything else goes in as JSON."""
    if isinstance(value, (bool, int, float)):
        return value
    if not isinstance(value, str):
        value = json.dumps(value, default=str)
    if len(value) > _MAX_ATTR_CHARS:
        value = value[:_MAX_ATTR_CHARS] + "...[truncated]"
    return value


def _mark_error(span: Any, exc: BaseException | str) -> None:
    span.status = "error"
    span.set_attribute("error.type", exc if isinstance(exc, str) else type(exc).__name__)


# ---------------------------------------------------------------------------
# span context managers
# ---------------------------------------------------------------------------
@contextmanager
def agent_span(
    agent_name: str,
    *,
    conversation_id: str | None = None,
    model: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """``invoke_agent <agent_name>``: wraps one full agent run."""
    if conversation_id:
        sentry_sdk.get_current_scope().set_conversation_id(conversation_id)
    attrs: dict[str, Any] = {
        "sentry.op": OP.GEN_AI_INVOKE_AGENT,
        SPANDATA.GEN_AI_OPERATION_NAME: "invoke_agent",
        SPANDATA.GEN_AI_AGENT_NAME: agent_name,
        SPANDATA.GEN_AI_PROVIDER_NAME: PROVIDER,
    }
    if model:
        attrs[SPANDATA.GEN_AI_REQUEST_MODEL] = model
    for k, v in (attributes or {}).items():
        attrs[k] = _to_attr(v)
    with sentry_sdk.start_span(name=f"invoke_agent {agent_name}", attributes=attrs) as span:
        try:
            yield span
        except BaseException as e:
            _mark_error(span, e)
            raise


@contextmanager
def tool_span(
    tool_name: str,
    *,
    description: str | None = None,
    arguments: Any = None,
) -> Iterator[Any]:
    """``execute_tool <tool_name>``. Call ``span.set_attribute(...)`` or
    ``set_tool_result(span, result)`` inside the block."""
    attrs: dict[str, Any] = {
        "sentry.op": OP.GEN_AI_EXECUTE_TOOL,
        SPANDATA.GEN_AI_OPERATION_NAME: "execute_tool",
        SPANDATA.GEN_AI_TOOL_NAME: tool_name,
        "gen_ai.tool.type": "function",
    }
    if description:
        attrs[SPANDATA.GEN_AI_TOOL_DESCRIPTION] = description
    if arguments is not None and _gen_ai_collection("inputs"):
        attrs[SPANDATA.GEN_AI_TOOL_INPUT] = _to_attr(arguments)
        attrs[SPANDATA.GEN_AI_TOOL_CALL_ARGUMENTS] = _to_attr(arguments)
    with sentry_sdk.start_span(name=f"execute_tool {tool_name}", attributes=attrs) as span:
        try:
            yield span
        except BaseException as e:
            _mark_error(span, e)
            raise


def set_tool_result(span: Any, result: Any) -> None:
    if _gen_ai_collection("outputs"):
        span.set_attribute(SPANDATA.GEN_AI_TOOL_OUTPUT, _to_attr(result))
        span.set_attribute(SPANDATA.GEN_AI_TOOL_CALL_RESULT, _to_attr(result))


def mark_failed(span: Any, reason: str) -> None:
    """A step that failed without raising (caught error, empty output, fallback
    used) still shows as an error span, with ``reason`` as error.type."""
    _mark_error(span, reason)


@contextmanager
def chat_span(
    model: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    json_mode: bool = False,
    purpose: str | None = None,
) -> Iterator[Any]:
    """``chat <model>``: one model request. Use ``record_chat_response`` on success."""
    attrs: dict[str, Any] = {
        "sentry.op": OP.GEN_AI_CHAT,
        SPANDATA.GEN_AI_OPERATION_NAME: "chat",
        SPANDATA.GEN_AI_PROVIDER_NAME: PROVIDER,
        SPANDATA.GEN_AI_REQUEST_MODEL: model,
        "gen_ai.output.type": "json" if json_mode else "text",
    }
    if max_tokens is not None:
        attrs[SPANDATA.GEN_AI_REQUEST_MAX_TOKENS] = max_tokens
    if temperature is not None:
        attrs[SPANDATA.GEN_AI_REQUEST_TEMPERATURE] = temperature
    if purpose:
        attrs["spaceatc.llm.purpose"] = purpose
    if _gen_ai_collection("inputs"):
        system = [{"type": "text", "content": m["content"]} for m in messages if m["role"] == "system"]
        others = [m for m in messages if m["role"] != "system"]
        if system:
            attrs[SPANDATA.GEN_AI_SYSTEM_INSTRUCTIONS] = _to_attr(system)
        if others:
            attrs[SPANDATA.GEN_AI_REQUEST_MESSAGES] = _to_attr(others)
    with sentry_sdk.start_span(name=f"chat {model}", attributes=attrs) as span:
        try:
            yield span
        except BaseException as e:
            _mark_error(span, e)
            raise


def _get(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def record_chat_response(span: Any, resp: Any) -> None:
    """Copy model, finish reasons, output and token usage off a Groq
    (OpenAI-shaped) ChatCompletion onto the chat span."""
    model = _get(resp, "model")
    if model:
        span.set_attribute(SPANDATA.GEN_AI_RESPONSE_MODEL, model)
    rid = _get(resp, "id")
    if rid:
        span.set_attribute(SPANDATA.GEN_AI_RESPONSE_ID, rid)

    choices = _get(resp, "choices") or []
    finish = [str(_get(c, "finish_reason")) for c in choices if _get(c, "finish_reason")]
    if finish:
        span.set_attribute(SPANDATA.GEN_AI_RESPONSE_FINISH_REASONS, _to_attr(finish))
        if "length" in finish:
            # The model ran out of max_tokens. Not an exception, but the
            # output is cut off, so flag it where it is easy to filter on.
            span.set_attribute("spaceatc.llm.truncated", True)

    if _gen_ai_collection("outputs"):
        texts = []
        for c in choices:
            msg = _get(c, "message")
            content = _get(msg, "content")
            texts.append({"role": "assistant", "content": content or ""})
        if texts:
            span.set_attribute(SPANDATA.GEN_AI_RESPONSE_TEXT, _to_attr(texts))

    usage = _get(resp, "usage")
    if usage is not None:
        inp = _get(usage, "prompt_tokens")
        out = _get(usage, "completion_tokens")
        total = _get(usage, "total_tokens")
        if inp is not None:
            span.set_attribute(SPANDATA.GEN_AI_USAGE_INPUT_TOKENS, int(inp))
        if out is not None:
            span.set_attribute(SPANDATA.GEN_AI_USAGE_OUTPUT_TOKENS, int(out))
        if total is None and inp is not None and out is not None:
            total = int(inp) + int(out)
        if total is not None:
            span.set_attribute(SPANDATA.GEN_AI_USAGE_TOTAL_TOKENS, int(total))
        details = _get(usage, "completion_tokens_details")
        reasoning = _get(details, "reasoning_tokens")
        if reasoning:
            span.set_attribute(SPANDATA.GEN_AI_USAGE_REASONING_OUTPUT_TOKENS, int(reasoning))
        cached = _get(_get(usage, "prompt_tokens_details"), "cached_tokens")
        if cached:
            span.set_attribute(SPANDATA.GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS, int(cached))
        # Groq also reports server-side timing; handy for the latency story.
        for key in ("queue_time", "prompt_time", "completion_time", "total_time"):
            val = _get(usage, key)
            if isinstance(val, (int, float)):
                span.set_attribute(f"groq.usage.{key}", float(val))
