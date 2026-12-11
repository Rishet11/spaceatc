"""
scripts/trace_demo.py - run one full SpaceATC agent run and send it to Sentry.

What it does, in-process (no server needed):
  1. POST /api/demo/inject   -> negotiation agent runs up to the HITL interrupt
  2. POST /api/hitl/{id}/approve -> agent resumes and executes the burn
  3. one OrbitMind reflex decision per threat band (4 model calls max)

Usage (from the repo root):
  SENTRY_DSN=... GROQ_API_KEY=... python scripts/trace_demo.py
      Real traces in Sentry. Prints the conversation id to search for.

  python scripts/trace_demo.py --dry-run [--fake-llm]
      No Sentry account needed: spans are captured locally and printed as a
      tree. --fake-llm swaps Groq for a canned reply so it also runs with no
      GROQ_API_KEY.

  Add --veto to reject the burn instead of approving it.
"""

import argparse
import asyncio
import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(ROOT)


def _parse():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="capture spans locally and print them")
    ap.add_argument("--fake-llm", action="store_true", help="canned Groq replies (no API key needed)")
    ap.add_argument("--veto", action="store_true", help="veto the burn instead of approving it")
    ap.add_argument("--skip-reflex", action="store_true", help="only run the negotiation agent")
    return ap.parse_args()


class _Capture:
    """Minimal Sentry transport that keeps spans in memory (--dry-run)."""

    def __init__(self):
        from sentry_sdk.transport import Transport

        class T(Transport):
            def __init__(inner):
                super().__init__()

            def capture_envelope(inner, envelope):
                for item in envelope.items:
                    if item.headers.get("type") == "span":
                        self.spans.extend(json.loads(item.payload.get_bytes())["items"])

        self.spans = []
        self.transport = T()


class _FakeGroq:
    def __init__(self):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        prompt = kwargs["messages"][-1]["content"]
        if kwargs.get("response_format"):
            critical = "status=CRITICAL" in prompt
            body = {
                "reasoning": (
                    ["Executing Evasion: target inside the keep-out sphere.",
                     "Verdict: evasive burn on +Y clears the object."]
                    if critical else
                    ["Range is outside the evasion threshold; keep tracking.",
                     "Verdict: no burn warranted at this range."]
                ),
                "dodge_command": (
                    {"axis": "Y", "delta_v_cm_s": 12, "duration_ms": 400, "reason": "close approach"}
                    if critical else None
                ),
            }
            content = json.dumps(body)
        else:
            content = "Demo_A takes the burn because it has no prior maneuvers on record."
        usage = SimpleNamespace(
            prompt_tokens=len(prompt) // 4, completion_tokens=len(content) // 4,
            total_tokens=len(prompt) // 4 + len(content) // 4,
            completion_tokens_details=None, prompt_tokens_details=None,
        )
        return SimpleNamespace(
            id="fake", model=kwargs["model"], usage=usage,
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))],
        )


def _print_tree(spans):
    by_parent = {}
    ids = {s["span_id"] for s in spans}
    for s in spans:
        parent = s.get("parent_span_id")
        by_parent.setdefault(parent if parent in ids else None, []).append(s)

    def attrs(s):
        return {k: v["value"] for k, v in s.get("attributes", {}).items()}

    def line(s):
        a = attrs(s)
        ms = (s["end_timestamp"] - s["start_timestamp"]) * 1000
        bits = [f"{s['name']}", f"{ms:.0f} ms"]
        if s.get("status") == "error":
            bits.append(f"ERROR({a.get('error.type')})")
        for k in ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
                  "gen_ai.response.finish_reasons", "spaceatc.reflex.fallback_reason",
                  "spaceatc.rationale.source"):
            if k in a:
                bits.append(f"{k.split('.')[-1]}={a[k]}")
        return "  ".join(bits)

    def walk(s, depth):
        print("  " * depth + line(s))
        for child in sorted(by_parent.get(s["span_id"], []), key=lambda c: c["start_timestamp"]):
            walk(child, depth + 1)

    for root in sorted(by_parent.get(None, []), key=lambda c: c["start_timestamp"]):
        print(f"\ntrace {root['trace_id']}")
        walk(root, 1)


async def _run(args):
    import sentry_sdk
    from backend.api import reflex_playbook, routes
    from backend.db.store import init_db

    await init_db()

    with sentry_sdk.isolation_scope():
        sentry_sdk.new_trace()
        injected = await routes.demo_inject()
    print("demo inject:", injected)
    if injected.get("status") != "injected":
        return None

    event_id = injected["event_id"]
    session_id = routes.latest_session_id
    with sentry_sdk.isolation_scope():
        sentry_sdk.new_trace()
        if args.veto:
            await routes.hitl_veto(event_id)
        else:
            await routes.hitl_approve(event_id)
    print("hitl:", "veto" if args.veto else "approve")

    if not args.skip_reflex:
        reflex_playbook.reset_decision_cache()
        for detected, dist in ((False, 0.0), (True, 3.0), (True, 1.8), (True, 0.9)):
            status, level = reflex_playbook.classify_threat(detected, dist)
            with sentry_sdk.isolation_scope():
                sentry_sdk.new_trace()
                await reflex_playbook.reflex_decision(
                    status, level, detected, dist, [0.0, 0.0, dist], [1, 0, 0, 0],
                )
            print("reflex:", status)
    return session_id


def main():
    args = _parse()

    from backend.config import settings
    capture = None
    if args.dry_run:
        import tempfile
        capture = _Capture()
        settings.sqlite_path = os.path.join(tempfile.mkdtemp(), "dry-run.db")
        # backend.main calls init_sentry() at import; keep it disabled there so
        # the capturing transport below is the client that sticks.
        settings.sentry_dsn = ""
        import backend.main  # noqa: F401
        from backend.observability import init_sentry
        settings.sentry_dsn = "https://public@dry-run.invalid/0"
        init_sentry(transport=capture.transport)
    else:
        if not settings.sentry_dsn:
            sys.exit("SENTRY_DSN is not set. Export it, or use --dry-run.")
        import backend.main  # noqa: F401  (initialises Sentry from SENTRY_DSN)

    if args.fake_llm:
        import backend.llm as llm
        settings.groq_api_key = settings.groq_api_key or "fake"
        llm._client = _FakeGroq()
    elif not settings.groq_api_key:
        print("note: GROQ_API_KEY not set, so there will be no chat spans (deterministic fallbacks only).")

    session_id = asyncio.run(_run(args))

    import sentry_sdk
    sentry_sdk.flush()
    if capture:
        _print_tree(capture.spans)
        print(f"\n{len(capture.spans)} spans captured (dry run, nothing sent).")
    if session_id:
        print(f"\nconversation id (gen_ai.conversation.id): {session_id}")
        if not capture:
            print("In Sentry: Explore > Traces, filter gen_ai.conversation.id:" + session_id)


if __name__ == "__main__":
    main()
