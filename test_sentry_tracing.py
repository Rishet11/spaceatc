"""
test_sentry_tracing.py - the agent trace that Sentry receives for one full
demo run: pre-HITL pipeline, human approval, post-HITL resume.

Runs offline. A fake Groq client returns canned completions with token usage,
and a capturing transport stands in for Sentry, so the test checks the exact
spans that would be sent: names, ops, token counts, tool calls, error status
and the shared conversation id.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport


class CapturingTransport(Transport):
    def __init__(self):
        super().__init__()
        self.spans = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers.get("type") == "span":
                body = json.loads(item.payload.get_bytes())
                self.spans.extend(body["items"])


def _attrs(span):
    return {k: v["value"] for k, v in span.get("attributes", {}).items()}


def _completion(content, *, prompt_tokens, completion_tokens, finish="stop", reasoning=None):
    details = SimpleNamespace(reasoning_tokens=reasoning) if reasoning is not None else None
    return SimpleNamespace(
        id="chatcmpl-test",
        model="openai/gpt-oss-120b",
        choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            completion_tokens_details=details,
            prompt_tokens_details=None,
            queue_time=0.01, prompt_time=0.02, completion_time=0.3, total_time=0.33,
        ),
    )


class FakeGroq:
    """Replies with whatever ``next_reply`` holds and records each request."""

    def __init__(self):
        self.requests = []
        self.next_reply = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        reply = self.next_reply
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def traced(tmp_path, monkeypatch):
    """Sentry on with a capturing transport, Groq faked, DB and TLE fetch local."""
    from backend.config import settings
    import backend.llm as llm
    import backend.agents.graph as graph
    import backend.agents.nodes.tle_ingestion as tle_ingestion
    import backend.agents.nodes.maneuver_executor as executor
    from backend.observability import init_sentry
    # backend.main calls init_sentry() at import. Import it while the DSN is
    # still empty so it can't replace the capturing client set up below.
    import backend.main  # noqa: F401

    monkeypatch.setattr(settings, "sentry_dsn", "https://public@example.invalid/1")
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "trace.db"))
    monkeypatch.setattr(graph, "_compiled_graph", None)
    monkeypatch.setattr(graph, "_checkpointer_cm", None)

    async def offline_fetch(url, return_source=False):
        return ([], "local_cache") if return_source else []

    monkeypatch.setattr(tle_ingestion, "fetch_and_parse", offline_fetch)

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(executor, "asyncio", SimpleNamespace(sleep=no_sleep))

    fake = FakeGroq()
    monkeypatch.setattr(llm, "_client", fake)

    transport = CapturingTransport()
    assert init_sentry(transport=transport) is True
    yield transport, fake
    sentry_sdk.flush()
    sentry_sdk.init()  # back to a disabled client for the other test files


def _run_demo(fake):
    """POST /api/demo/inject then POST /api/hitl/{id}/approve, without HTTP."""
    from backend.api import routes
    from backend.db.store import init_db

    async def go():
        await init_db()
        fake.next_reply = _completion(
            "Demo_A takes the burn because it has no prior maneuvers on record, "
            "so its operational cost is the lowest.",
            prompt_tokens=96, completion_tokens=180, reasoning=150,
        )
        # Each HTTP request gets its own trace in the running app (the FastAPI
        # integration starts one per request). Calling the handlers directly,
        # we mark that boundary ourselves.
        with sentry_sdk.isolation_scope():
            sentry_sdk.new_trace()
            injected = await routes.demo_inject()
        assert injected["status"] == "injected", injected
        with sentry_sdk.isolation_scope():
            sentry_sdk.new_trace()
            await routes.hitl_approve(injected["event_id"])
        return injected

    return asyncio.run(go())


def test_full_demo_run_produces_one_agent_conversation(traced):
    transport, fake = traced
    _run_demo(fake)
    sentry_sdk.flush()

    spans = transport.spans
    by_name = {}
    for s in spans:
        by_name.setdefault(s["name"], []).append(s)

    # Two runs of the negotiation agent: before the HITL interrupt and after.
    runs = by_name["invoke_agent spaceatc-negotiation"]
    assert len(runs) == 2
    stages = sorted(_attrs(r)["spaceatc.pipeline.stage"] for r in runs)
    assert stages == ["post_hitl", "pre_hitl"]
    # ...in two traces, stitched together by the conversation id.
    assert len({r["trace_id"] for r in runs}) == 2
    conv = {_attrs(r)["gen_ai.conversation.id"] for r in runs}
    assert len(conv) == 1

    for r in runs:
        a = _attrs(r)
        assert a["sentry.op"] == "gen_ai.invoke_agent"
        assert a["gen_ai.agent.name"] == "spaceatc-negotiation"

    # Tool calls the agent made.
    for tool in ("fetch_tle", "screen_conjunctions", "compute_minimum_delta_v",
                 "content_review", "execute_maneuver"):
        assert f"execute_tool {tool}" in by_name, sorted(by_name)
    cw = by_name["execute_tool compute_minimum_delta_v"]
    assert len(cw) == 2  # one per operator
    cw_result = json.loads(_attrs(cw[0])["gen_ai.tool.call.result"])
    assert cw_result["delta_v_ms"] > 0

    # Each operator is its own agent, parent of its solver call.
    operators = [s for s in spans if s["name"].startswith("invoke_agent operator-")]
    assert {s["name"] for s in operators} == {"invoke_agent operator-Demo_A", "invoke_agent operator-Demo_B"}
    op_ids = {s["span_id"] for s in operators}
    assert all(s["parent_span_id"] in op_ids for s in cw)

    screen = _attrs(by_name["execute_tool screen_conjunctions"][0])
    assert screen["spaceatc.conjunctions.new"] == 1

    # The model call, with tokens.
    chat = by_name["chat openai/gpt-oss-120b"]
    assert len(chat) == 1
    c = _attrs(chat[0])
    assert c["sentry.op"] == "gen_ai.chat"
    assert c["gen_ai.provider.name"] == "groq"
    assert c["gen_ai.usage.input_tokens"] == 96
    assert c["gen_ai.usage.output_tokens"] == 180
    assert c["gen_ai.usage.total_tokens"] == 276
    assert c["gen_ai.usage.reasoning.output_tokens"] == 150
    assert c["gen_ai.request.max_tokens"] == 256
    assert json.loads(c["gen_ai.response.finish_reasons"]) == ["stop"]
    assert "Demo_A" in c["gen_ai.response.text"]
    assert c["spaceatc.llm.purpose"] == "negotiation_rationale"
    assert chat[0]["status"] == "ok"
    # Everything gen_ai in the run carries the conversation id.
    assert c["gen_ai.conversation.id"] in conv

    review = _attrs(by_name["execute_tool content_review"][0])
    assert review["spaceatc.rationale.source"] == "llm"


def test_truncated_model_reply_is_visible_in_the_trace(traced):
    """finish_reason=length with no content: before tracing this was a silent
    fallback to deterministic text. Now the chat span is red and flagged."""
    transport, fake = traced
    from backend.llm import groq_chat

    fake.next_reply = _completion(None, prompt_tokens=300, completion_tokens=256,
                                  finish="length", reasoning=256)
    out = asyncio.run(groq_chat("explain", json_mode=True, purpose="reflex_narrative"))
    assert out is None
    sentry_sdk.flush()

    chat = [s for s in transport.spans if s["name"].startswith("chat ")]
    assert len(chat) == 1
    a = _attrs(chat[0])
    assert chat[0]["status"] == "error"
    assert a["error.type"] == "empty_content"
    assert a["spaceatc.llm.truncated"] is True
    assert a["gen_ai.usage.reasoning.output_tokens"] == 256


def test_groq_exception_marks_chat_span_failed(traced):
    transport, fake = traced
    from backend.llm import groq_chat

    fake.next_reply = TimeoutError("upstream timeout")
    assert asyncio.run(groq_chat("explain")) is None
    sentry_sdk.flush()
    chat = [s for s in transport.spans if s["name"].startswith("chat ")]
    assert chat[0]["status"] == "error"
    assert _attrs(chat[0])["error.type"] == "TimeoutError"


def test_reflex_fallback_reason_is_on_the_agent_span(traced):
    transport, fake = traced
    from backend.api import reflex_playbook

    reflex_playbook._DECISION_CACHE.clear()
    fake.next_reply = _completion('{"reasoning": ["cut off', prompt_tokens=310,
                                  completion_tokens=256, finish="length")
    log, _cmd, review = asyncio.run(reflex_playbook.reflex_decision(
        "CRITICAL", "HIGH", True, 4.2, [0.1, 0.2, 4.2], [1, 0, 0, 0],
    ))
    assert log  # deterministic fallback still served
    sentry_sdk.flush()

    agent = [s for s in transport.spans if s["name"] == "invoke_agent orbitmind-reflex"]
    assert len(agent) == 1
    a = _attrs(agent[0])
    assert a["spaceatc.reflex.used_fallback"] is True
    assert a["spaceatc.reflex.fallback_reason"] == "llm_invalid_json"
    assert agent[0]["status"] == "error"
    chat = [s for s in transport.spans if s["name"].startswith("chat ")]
    assert chat[0]["parent_span_id"] == agent[0]["span_id"]
    assert _attrs(chat[0])["spaceatc.llm.truncated"] is True
    reflex_playbook._DECISION_CACHE.clear()


def test_tracing_is_off_without_dsn(monkeypatch):
    from backend.config import settings
    from backend.observability import init_sentry

    monkeypatch.setattr(settings, "sentry_dsn", "")
    assert init_sentry() is False
