"""The Logika events a real proxy emits, against a fake model provider and a real Postgres: what each records,
which instance (Python's or the Rust module's) records it, and how they join one trace. The planted bugs
(`tests.logika.plants`) show the values Logika's rules in `logika.json` judge going wrong; `tests.logika.demo`
has Logika itself judge them (`logika test`).

The clean flows run once, through one proxy (`clean`), as `tests.logika.demo` runs them; each planted bug has a
proxy of its own."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from logika_conformance.receiver import Receiver

from tests.logika import stack
from tests.logika.conftest import Captured, spans
from tests.logika.upstream import CACHED_TOKENS, PROMPT_TOKENS, Upstream


@dataclass(frozen=True)
class Run:
    spans: list[Captured]
    statuses: dict[str, int]
    upstream_calls: int


def drive(proxy: stack.Proxy) -> dict[str, int]:
    """The flows, in the demo's order; each request's status by name."""
    keys = stack.provision(proxy)
    statuses = {
        "paid": proxy.chat(keys["team_a"], text="What is a budget?").status_code,
        "cached_for_other_team": proxy.chat(keys["team_b"], text="What is a budget?").status_code,
        "fallback": proxy.chat(keys["team_a"], model="flaky", text="Fall back?").status_code,
        "while_cooling": proxy.chat(keys["team_a"], model="flaky", text="Still cooling?").status_code,
        "spent_user": proxy.chat(keys["spent_user_team_key"], text="Over?").status_code,
    }
    with proxy.admin() as admin:
        response = admin.post("/key/generate", json={"rpm_limit": 1})
        response.raise_for_status()
        limited = str(response.json()["key"])
    statuses["limited_first"] = proxy.chat(limited, text="One").status_code
    statuses["limited_second"] = proxy.chat(limited, text="Two").status_code
    return statuses


def run(postgres: str, tmp: Path, plants: list[str]) -> Run:
    with (
        Receiver() as receiver,
        Upstream() as upstream,
        stack.database(postgres) as database,
    ):
        environ = {
            "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20ls_litellm_tests",
            "LOGIKA_CONTROL_URL": receiver.url,
        }
        with stack.proxy(upstream, database, tmp, plants=plants, environ=environ) as proxy:
            statuses = drive(proxy)
        return Run(spans(receiver), statuses, len(upstream.calls))


@pytest.fixture(scope="module")
def clean(postgres: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Run]:
    yield run(postgres, tmp_path_factory.mktemp("clean"), [])


@pytest.fixture(scope="module")
def planted_12905(postgres: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Run]:
    yield run(postgres, tmp_path_factory.mktemp("p12905"), ["user_budget_skipped_for_team_keys"])


@pytest.fixture(scope="module")
def planted_40277(postgres: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Run]:
    yield run(postgres, tmp_path_factory.mktemp("p40277"), ["cached_tokens_on_uncached_basis"])


def named(found: list[Captured], name: str) -> list[Captured]:
    return [span for span in found if span.name == name]


def test_the_flows_answer_as_litellm_does(clean: Run) -> None:
    assert clean.statuses == {
        "spent_user": 422,
        "paid": 200,
        "cached_for_other_team": 200,
        "fallback": 200,
        "while_cooling": 200,
        "limited_first": 200,
        "limited_second": 429,
    }


def test_a_paid_call_is_logged_with_its_usage_cost_and_recorded_spend(clean: Run) -> None:
    paid = [
        s
        for s in named(clean.spans, "llm_call")
        if s.attributes["outcome"] == "success" and not s.attributes["cache_hit"] and s.attributes.get("key_id")
    ]
    assert paid
    recorded = {s.attributes["call_id"]: s for s in named(clean.spans, "spend_recorded")}
    for call in paid:
        assert call.attributes["prompt_tokens"] == PROMPT_TOKENS
        assert call.attributes["cached_tokens"] == CACHED_TOKENS
        assert call.attributes["response_cost"] > 0
        spent = recorded[call.attributes["call_id"]]
        assert spent.attributes["amount"] == call.attributes["response_cost"]
        assert spent.attributes["key_id"] == call.attributes["key_id"]
    allowed = [s for s in named(clean.spans, "auth") if s.attributes.get("outcome") == "allowed"]
    assert any(s.attributes.get("team_id") == "team-a" for s in allowed)
    assert not any(s.error for s in named(clean.spans, "auth"))


def test_each_budget_decision_is_recorded_by_rust_in_the_trace_of_the_python_check(clean: Run) -> None:
    checks = named(clean.spans, "budget_check")
    assert checks
    decided = {s.parent_id: s for s in named(clean.spans, "budget_check.decided")}
    for check in checks:
        assert check.enhancer.startswith("python/")
        rust = decided[check.span_id]
        assert rust.enhancer.startswith("rust/")
        assert rust.trace_id == check.trace_id
        assert rust.attributes["decision"] == check.attributes["decision"]
    auth_ids = {s.span_id for s in named(clean.spans, "auth")}
    assert any(check.parent_id in auth_ids for check in checks)


def test_a_team_key_on_a_spent_users_budget_is_refused_with_the_budgets_it_was_judged_on(clean: Run) -> None:
    (gate,) = [s for s in named(clean.spans, "budget_gate") if s.attributes.get("user_id") == "spent-user"]
    assert gate.attributes["outcome"] == "refused"
    assert gate.attributes["refused_scope"] == "user"
    assert (gate.attributes["team_key"], gate.attributes["user_budget_on_team_keys"]) == (True, True)
    assert gate.attributes["user_spend"] >= gate.attributes["user_max_budget"]
    (auth,) = [s for s in named(clean.spans, "auth") if s.attributes.get("outcome") == "refused_budget"]
    assert not auth.error


def test_planted_12905_lets_a_spent_users_team_key_through_and_the_gate_shows_it(planted_12905: Run) -> None:
    assert planted_12905.statuses["spent_user"] == 200
    (gate,) = [s for s in named(planted_12905.spans, "budget_gate") if s.attributes.get("user_id") == "spent-user"]
    # Breaks budget_gate's validate: passed, a team key held to its user's budget, the user's budget spent.
    assert gate.attributes["outcome"] == "passed"
    assert (gate.attributes["team_key"], gate.attributes["user_budget_on_team_keys"]) == (True, True)
    assert gate.attributes["user_spend"] >= gate.attributes["user_max_budget"]


def test_planted_40277_reports_more_cached_tokens_than_prompt_tokens(planted_40277: Run) -> None:
    paid = [
        s
        for s in named(planted_40277.spans, "llm_call")
        if not s.attributes["cache_hit"] and s.attributes["outcome"] == "success"
    ]
    assert paid
    # Breaks llm_call's validate: cached tokens above the prompt's.
    assert all(s.attributes["cached_tokens"] > s.attributes["prompt_tokens"] for s in paid)


def test_a_failing_deployment_falls_back_cools_down_and_is_read_as_cooling(clean: Run) -> None:
    fallbacks = named(clean.spans, "router_fallback")
    assert {(s.attributes["model_group"], s.attributes["outcome"]) for s in fallbacks} == {("flaky", "success")}
    (cooled,) = named(clean.spans, "router_cooldown")
    assert cooled.attributes["model_group"] == "flaky"
    assert cooled.attributes["cooldown_s"] == 30
    reads = [
        s
        for s in named(clean.spans, "router_cooldown_read")
        if s.attributes["deployment_id"] == cooled.attributes["deployment_id"]
    ]
    assert reads
    assert all(0 <= s.attributes["age_s"] <= s.attributes["cooldown_s"] for s in reads)


def test_a_cached_answer_is_served_to_another_team_under_the_same_key(clean: Run) -> None:
    """LiteLLM's response cache keys on the request, not on who asks (BerriAI/litellm#29955): the second team is
    served the first team's answer. Unplanted: this is how 1.113.0 behaves, and `cache_stays_in_team` says so."""
    stored = {s.attributes["cache_key"]: s for s in named(clean.spans, "cache_write")}
    (served,) = [
        s
        for s in named(clean.spans, "llm_call")
        if s.attributes["cache_hit"] and s.attributes.get("team_id") == "team-b"
    ]
    assert stored[served.attributes["cache_key"]].attributes["team_id"] == "team-a"


def test_a_key_over_its_request_limit_is_refused_with_the_limit_it_broke(clean: Run) -> None:
    limits = [
        s
        for s in named(clean.spans, "rate_limit")
        if s.attributes["descriptor"] == "api_key"
        and s.attributes["limit_type"] == "requests"
        and s.attributes["current_limit"] == 1
    ]
    assert sorted((s.attributes["code"], s.attributes["limit_remaining"]) for s in limits) == [
        ("OK", 0),
        ("OVER_LIMIT", 0),
    ]
