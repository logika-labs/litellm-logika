# LiteLLM, instrumented with Logika

This is LiteLLM 1.113.0 with the flows that fail silently instrumented for [Logika](https://logika.host), which
judges what a running proxy logs against the rules in [`logika.json`](logika.json) and raises what breaks one.
It is a demonstration, never synced with upstream, not a maintained distribution. It is not affiliated with or
endorsed by BerriAI; "LiteLLM" names the upstream project it is a fork of.

What changed from upstream:

- **No LiteLLM Enterprise code.** `litellm/enterprise/` (under its own licence) and the `litellm-enterprise`
  dependency are gone; every import of it takes the path an install without the package always took. Everything
  else stays under LiteLLM's MIT licence ([LICENSE](LICENSE)).
- **Logika events** from Python (`litellm/logika.py`, through Logika's Python enhancer `logika_otel`) and from the
  Rust module (`litellm/rust/crates/python-bridge/src/logika.rs`, through Logika's Rust enhancer, `logika-otel` on
  crates.io). The Python enhancer is not published yet: see [Building](#building).
- **A ledger**, `logika.json`, written by `logika init` and filled with the events and rules below.
- **Tests and a demo** in `tests/logika/`.

## Building

Logika's Python enhancer (`logika_otel`) is not published yet, so `pyproject.toml` takes it from a local copy of
its source: `[tool.uv.sources]` names `../../logika/otel/python`, a path relative to this repository. Put the
enhancer's source there, or point that line at wherever it is. Once it is published, deleting the line installs
`logika-otel` from PyPI. The Rust enhancer comes from crates.io.

`logika.json` names no Logika project: `logika login` (or `logika init`) in this repository signs in, picks or
creates one, and writes its id there. The Logika CLI installs with `curl -fsSL https://logika.host/install.sh | sh`.

## Turning it on

Nothing changes until an SDK key is configured. With one, each proxy worker starts Logika at startup:

```sh
export OTEL_EXPORTER_OTLP_HEADERS="authorization=Bearer%20ls_…"   # the project's SDK key
litellm --config config.yaml
```

`LOGIKA_LEDGER` points at another ledger (default: `logika.json` in the working directory, else this checkout's).
`LOGIKA_PII_KEY` is needed only if the ledger declares `pii` params (this one does not).

## What is logged, and the rules over it

| Event | Where | What it carries | Rule |
|---|---|---|---|
| `auth` | `user_api_key_auth` | route; outcome (`allowed`, `refused_key`, `refused_budget`, `refused_rate_limit`, `refused_access`, `refused_request`), status; on `allowed`, the key's and team's spend and budget as their rows held them | allowed only within each budget (or throttled on purpose) |
| `budget_gate` | `common_checks`, after every budget check ran | each scope's spend and budget (user, team, end user), whether the key is a team key and whether `apply_user_budget_to_team_keys` holds it to its user's budget; passed or refused, and by which scope | passed only within each budget that applies, **whether or not that scope's check ran** |
| `budget_check` | `native_budget_decision`, every budget gate | the gate's kind, the spend and budget it compared; the decision | `pass` only under budget, `refuse` only at or over it |
| `budget_check.decided` | **Rust**, `budget_check_decision` | the decision and amounts as the Rust module saw them, a child of `budget_check` in the same trace | same; `budget_check` must have it (its `paths`) |
| `llm_call` | `LogikaLogger` (a `CustomLogger`) | call id, model, deployment, provider, outcome; prompt, completion and cached tokens; cost and its input and cache-read parts; cache hit and cache key; key, team, user | cached tokens never above prompt tokens; cost never negative; cache-read cost never above the whole |
| `cache_write` | `LLMCachingHandler.async_set_cache` | the key an answer is stored under, and the key, team and user it was stored for | — (read by `cache_stays_in_team`) |
| `spend_recorded` | after the Rust spend-log writer wrote the row (`SpendLogHost.after_write`), or the Python batch path (`DBSpendUpdateWriter.update_database`) | call id, amount written, the cost it came from, key, team, user, ledger or batch path | a key's paid call is followed by its spend within 2 minutes (`spend_follows_call`); the amount is the call's cost (`spend_matches_cost`) |
| `router_fallback` | `LogikaLogger` | the model group, the fallback's model, the error, success or failure | — (an error share Logika compares across releases) |
| `router_cooldown` | `router_cooldown_event_callback` | the deployment, the error status, the cooldown's length | a cooldown has a length |
| `router_cooldown_read` | the Rust router's cooldown read, answered in Python (`RustCore._answer_cache`) | each deployment read as cooling down, how long ago it began and how long it lasts | a cooldown read as active never outlives its length (a cooldown that never lifts) |
| `rate_limit` | the native limiter's pre-call (`mirror_rate_limit_response`) | each limit judged: what it keys on, its type, its size, what it left, the verdict; for a refused request, the limit it broke as the 429's headers state it | a request let through never overdraws its window |
| invariant `cache_stays_in_team` | over `cache_write` and `llm_call` | — | a cached answer is served only to the team it was stored for |

## Coexistence

- **LiteLLM's own OpenTelemetry integration** (`callbacks: ["otel"]`) takes over any global SDK tracer provider
  it finds. So Logika never installs one: it runs an instance of its own, and its events never parent on
  LiteLLM's spans or the reverse (the current Logika span is held apart from OpenTelemetry's context). LiteLLM's
  spans still go wherever its integration sends them; Logika gets only these events, its heartbeat and its log
  records. An application that embeds the LiteLLM SDK and runs Logika itself gets the events through its own
  global provider instead, and declares them in its own ledger.
- **LiteLLM's loggers** stop propagating to the root logger in JSON mode (`JSON_LOGS`), where Logika's logging
  bridge sits; the bridge is attached to them directly then, at WARNING, so their warnings and errors still reach
  Logika (`logika.attach_logging`, called again whenever LiteLLM resets its handlers).

## The Rust module

LiteLLM 1.113.0 decides much of the proxy's accounting in its in-process Rust module (PyO3). What reaches Python
and what does not:

| Flow | Decided in | What Python sees | Here |
|---|---|---|---|
| Budget gate | Rust (`callbacks-budgets::decide`), with spend read in Python | the decision it returns | `budget_check` in Python; `budget_check.decided` recorded **in Rust** by Logika's Rust enhancer, parented on the Python span through a W3C `traceparent` passed with the call, so both land in one trace |
| Spend recording | Rust spend-log writer (`spend-log-writer`, a batch flusher) when the spend-logs ledger is on | the row handed to it | `spend_recorded` when the row is handed over; whether the flusher's write reached Postgres is invisible (it reports only through `tracing` records, which arrive as LiteLLM log records) |
| Cost | Rust rate math (`cost`), orchestrated in Python | the cost and its breakdown | `llm_call` |
| Response cache | Python for chat and Responses | hit and key | `llm_call` |
| Cooldowns | Rust (`router-core::health`) | a `CooldownSet` event, and every cooldown read through the Python store | `router_cooldown`, `router_cooldown_read`; when Rust decides **not** to cool a deployment down, and its count of allowed failures, are invisible |
| Rate limits | Rust (`callbacks-parallel-request-limiter`) | the response's statuses per limit | `rate_limit` |
| Key auth | Rust (`gateway-auth-core`), driven from Python | refusals as exceptions; the resolved key | `auth` |

What would expose the rest upstream: a span (or event) per decision in `router-core::health` (cooldown
considered, failures counted against `allowed_fails`, decision) and in the spend-log writer (batch written, rows,
failure), each taking the caller's trace context as `budget_check_decision` now does; or, more generally, the
Rust `tracing` spans carrying a `traceparent` from Python and a `tracing-opentelemetry` layer on Logika's
provider.

## Tests and the demo

The tests start the real proxy (one worker) against a fake model provider and a fresh Postgres database
(`LOGIKA_DEMO_POSTGRES`, an admin URL; else a throwaway `postgres:17-alpine` container), with Logika sending to a
local capture receiver, and check what each flow logs:

```sh
uv sync --extra proxy --extra extra_proxy                                  # builds the Rust module, with Logika's
PATH=$PWD/.venv/bin:$PATH prisma generate --schema litellm/proxy/schema.prisma
PATH=$PWD/.venv/bin:$PATH uv run pytest tests/logika
```

Each proxy start takes LiteLLM a few minutes (its Prisma toolchain check and 269 migrations on a fresh database);
the tests start three: one for the clean flows, one per planted bug.

The demo has Logika itself judge a run, twice planted with real LiteLLM bugs (`tests/logika/plants.py`):

```sh
export PATH=$PWD/.venv/bin:$PATH LOGIKA_DEMO_POSTGRES=postgresql://…/postgres    # optional
logika test "uv run python -m tests.logika.demo"                                            # clean
logika test "uv run python -m tests.logika.demo --plant user_budget_skipped_for_team_keys"  # #12905
logika test "uv run python -m tests.logika.demo --plant cached_tokens_on_uncached_basis"    # #40277
```

- [#12905](https://github.com/BerriAI/litellm/issues/12905), *User Budget Not Enforced for Virtual Keys Belonging
  to Teams*: planted, a spent user's team key is let through although `apply_user_budget_to_team_keys` is on;
  `budget_gate`'s rule fires, though no check for the user's budget ever ran.
- [#40277](https://github.com/BerriAI/litellm/issues/40277), *cached_tokens can exceed input_tokens*: planted,
  the provider's prompt tokens are taken on an uncached basis; `llm_call`'s rule fires.
- The clean run raises `cache_stays_in_team`: LiteLLM 1.113.0's response cache keys on the request alone, so a
  second team asking the same question is served the first team's answer
  ([#29955](https://github.com/BerriAI/litellm/issues/29955)).
