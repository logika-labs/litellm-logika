"""Logika beside what LiteLLM and its users already run: a global OpenTelemetry SDK provider (the user's own, which
LiteLLM's `otel` integration takes over) and LiteLLM's JSON logging, whose loggers stop propagating to the root.

Logika is started in this process (`litellm.logika.start`), as the proxy starts it, sending to a capture receiver;
each test runs in a child process of its own, since a global provider can be set once per process."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

from logika_conformance.receiver import Receiver

from tests.logika.conftest import spans
from tests.logika.stack import ROOT


def run(code: str, receiver: Receiver, **environ: str) -> str:
    env = {
        **os.environ,
        "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20ls_litellm_tests",
        "LOGIKA_CONTROL_URL": receiver.url,
        "LOGIKA_LEDGER": str(ROOT / "logika.json"),
        **environ,
    }
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return done.stdout


def test_the_users_own_provider_keeps_its_spans_and_logika_gets_only_its_events(receiver: Receiver) -> None:
    out = run(
        """
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        users = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(users))
        trace.set_tracer_provider(provider)

        from litellm import logika
        assert logika.start("test")
        assert trace.get_tracer_provider() is provider

        with trace.get_tracer("app").start_as_current_span("users_request"):
            logika.moment("router_cooldown", {"deployment_id": "d1", "error_status": "500", "cooldown_s": 5.0})
        logika.stop()
        print(sorted(span.name for span in users.get_finished_spans()))
        """,
        receiver,
    )
    assert out.strip() == "['users_request']"
    (cooled,) = [s for s in spans(receiver) if s.name == "router_cooldown"]
    assert cooled.parent_id == ""
    assert not any(s.name == "users_request" for s in spans(receiver))


def test_litellms_json_loggers_still_reach_logika(receiver: Receiver) -> None:
    run(
        """
        import logging
        from litellm import logika
        from litellm._logging import _initialize_loggers_with_handler, verbose_proxy_logger

        assert logika.start("test")
        _initialize_loggers_with_handler(logging.StreamHandler())
        assert verbose_proxy_logger.propagate is False
        verbose_proxy_logger.error("the spend writer gave up on a batch")
        logika.stop()
        """,
        receiver,
    )
    records = [r for request in receiver.exports() for r in request.logs()]
    assert [r.body.string_value for r in records if "spend writer" in r.body.string_value] == [
        "the spend writer gave up on a batch"
    ]
