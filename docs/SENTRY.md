# Sentry agent tracing

SpaceATC sends one span tree per negotiation to Sentry's AI Agents view.
Tracing is off unless `SENTRY_DSN` is set. All of it lives in
`backend/observability.py`; the nodes only open spans around work they
already did.

## Span tree

Pre-HITL trace (one HTTP request, `POST /api/demo/inject`):

```
invoke_agent spaceatc-negotiation        stage=pre_hitl, conversation id = session id
  execute_tool fetch_tle                 source, satellite count
  execute_tool screen_conjunctions       pairs screened, miss distance, Pc
  invoke_agent operator-<A>
    execute_tool compute_minimum_delta_v solver iterations, delta-v
  invoke_agent operator-<B>
    execute_tool compute_minimum_delta_v
  chat <model>                           purpose=negotiation_rationale, tokens, finish reason
  execute_tool content_review            passed, rationale source (llm or fallback)
```

Post-HITL trace (the approve or veto request):

```
invoke_agent spaceatc-negotiation        stage=post_hitl, hitl decision
  execute_tool execute_maneuver          operator, delta-v, burn direction
```

The two traces share `gen_ai.conversation.id`, so one filter in
Explore > Traces shows the whole negotiation including the human decision.

OrbitMind reflex calls get their own `invoke_agent orbitmind-reflex` span with
a `chat` child, `validate_dodge_command` and `content_review`. When the LLM
answer is unusable the agent span records `spaceatc.reflex.used_fallback` and
`spaceatc.reflex.fallback_reason` (`llm_no_output`, `llm_invalid_json`,
`llm_empty_reasoning`, `content_review_rejected`, or an exception name).
A fallback caused by a bad reply is retried after 30 seconds
(`FALLBACK_RETRY_S` in `backend/api/reflex_playbook.py`); the agent span then
carries `spaceatc.reflex.is_retry: true`. A no-key fallback is kept.

## Attributes on chat spans

`gen_ai.request.model`, `gen_ai.request.max_tokens`, `gen_ai.request.temperature`,
`gen_ai.response.finish_reasons`, `gen_ai.usage.input_tokens`,
`gen_ai.usage.output_tokens`, `gen_ai.usage.total_tokens`,
`gen_ai.usage.reasoning.output_tokens`, Groq timing
(`groq.usage.queue_time` and friends), and `spaceatc.llm.truncated` when the
reply stopped on the token limit. Prompts and replies are recorded only while
`SENTRY_RECORD_AI_IO=true`.

## Config

| Variable | Default | Meaning |
|---|---|---|
| `SENTRY_DSN` | empty | Turns tracing on |
| `SENTRY_ENVIRONMENT` | `development` | Environment tag |
| `SENTRY_TRACES_SAMPLE_RATE` | `1.0` | Fraction of requests traced |
| `SENTRY_RECORD_AI_IO` | `true` | Send prompts and replies |
| `GROQ_MAX_TOKENS` | unset | Overrides every call's completion budget |
| `GROQ_REASONING_EFFORT` | unset | `low`, `medium` or `high` for reasoning models |

Never commit a real DSN. On the Hugging Face Space, add it as a secret.

## Running

```bash
python scripts/trace_demo.py --dry-run --fake-llm   # local span tree, sends nothing
python scripts/trace_demo.py                        # real run, needs SENTRY_DSN + GROQ_API_KEY
python scripts/trace_demo.py --veto                 # veto instead of approve
pytest test_sentry_tracing.py
```
