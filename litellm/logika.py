"""Logika in LiteLLM: the events `logika.json` declares, emitted through Logika's enhancers.

Logika (https://logika.host) judges these events against the ledger at the repository's root and raises what
breaks a rule: a budget let through, spend never recorded, cached tokens above the prompt's, a cached answer
served to another team. Nothing here changes what LiteLLM does; with no SDK key configured it emits through
whatever tracer provider the application installed, which by default records nothing.

`start` runs once per serving process (the proxy calls it at startup, in each worker). It builds a Logika
instance of its own rather than installing a global tracer provider, because LiteLLM's own OpenTelemetry
integration takes over whatever global SDK provider it finds: with Logika global, LiteLLM's `otel` spans would
leave for Logika instead of the user's collector, and with the user's provider global first, the enhancer would
refuse to start. So the two never meet: LiteLLM's spans go where its integration sends them, these events go to
Logika, and a Logika span is never the parent of one of LiteLLM's (nor the reverse), because the current Logika
span is held in a context variable of this module, not in OpenTelemetry's context.

The enhancer's logging bridge sits on the root logger; LiteLLM's loggers in JSON mode stop propagating there
(`_logging._initialize_loggers_with_handler`), so the bridge is attached to them as well, at WARNING, whenever
they do not propagate.

Decisions LiteLLM makes in its Rust module are recorded by Logika's Rust enhancer inside it (`logika_start` in
`litellm.rust_bridge._native`), its spans parented on the Python span that called in, so both sides share one
trace: Python passes the W3C `traceparent` of the current Logika span along with the call (`traceparent`).
"""

from __future__ import annotations

import atexit
import contextvars
import logging
import os
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, Status, StatusCode, Tracer

__all__ = [
    "Attribute",
    "Span",
    "attach_logging",
    "event",
    "failed",
    "moment",
    "present",
    "start",
    "stop",
    "traceparent",
    "tracer",
]

if TYPE_CHECKING:
    from logika_otel import Logika

LITELLM_LOGGERS = ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy")
SCOPE = "litellm"
Attribute = str | bool | int | float | None

_current: contextvars.ContextVar[Span | None] = contextvars.ContextVar("logika_current_span", default=None)
_logika: Logika | None = None
_litellm_handler: logging.Handler | None = None


def ledger_path() -> Path:
    """`LOGIKA_LEDGER`, else `logika.json` in the working directory, else the one at this checkout's root."""
    named = os.environ.get("LOGIKA_LEDGER")
    if named:
        return Path(named)
    here = Path("logika.json")
    return here if here.exists() else Path(__file__).resolve().parents[1] / "logika.json"


def start(service_version: str) -> bool:
    """Start Logika in this process when an SDK key is configured (`OTEL_EXPORTER_OTLP_HEADERS`); False without
    one. Idempotent. Raises `logika_otel.LogikaError` on a configuration Logika refuses (an unreadable ledger, a
    ledger declaring pii params without `LOGIKA_PII_KEY`)."""
    global _logika
    if _logika is not None:
        return True
    headers = _otlp_headers(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", ""))
    if "authorization" not in headers:
        return False
    import logika_otel
    from logika_otel import build, lifecycle

    ledger = ledger_path()
    instance = logika_otel.create(
        service_version=service_version,
        ledger=ledger,
        headers=headers,
        control_url=os.environ.get("LOGIKA_CONTROL_URL") or logika_otel.CONTROL_URL,
        pii_key=os.environ.get("LOGIKA_PII_KEY"),
        build_commit=build.commit(None, os.environ),
    )
    lifecycle.start_heartbeat(instance)
    lifecycle.install(instance)
    logging.getLogger().addHandler(instance.handler)
    _logika = instance
    attach_logging()
    _start_rust(service_version, ledger)
    import litellm
    from litellm.integrations.logika import LogikaLogger

    if not any(isinstance(callback, LogikaLogger) for callback in litellm.callbacks):
        litellm.logging_callback_manager.add_litellm_callback(LogikaLogger())
    return True


def stop() -> None:
    """Flush and end both Logika instances; what is emitted afterwards is dropped. `atexit` runs it too."""
    if _logika is None:
        return
    _logika.shutdown()
    from litellm.rust_bridge._native import logika_shutdown

    logika_shutdown()


def attach_logging() -> None:
    """Put the logging bridge on each of LiteLLM's loggers that does not propagate to the root logger (JSON mode),
    and back on the root logger if JSON mode cleared its handlers; called again whenever LiteLLM resets them."""
    global _litellm_handler
    if _logika is None:
        return
    root = logging.getLogger()
    if _logika.handler not in root.handlers:
        root.addHandler(_logika.handler)
    if _litellm_handler is None:
        from logika_otel.logs import LogikaLogHandler

        _litellm_handler = LogikaLogHandler(_logika.logs)
        _litellm_handler.setLevel(logging.WARNING)
    for name in LITELLM_LOGGERS:
        logger = logging.getLogger(name)
        if logger.propagate:
            if _litellm_handler in logger.handlers:
                logger.removeHandler(_litellm_handler)
        elif _litellm_handler not in logger.handlers:
            logger.addHandler(_litellm_handler)


def tracer() -> Tracer:
    """This process's Logika tracer, or the application's global one when `start` found no key (an application
    running Logika itself declares these events in its own ledger)."""
    if _logika is not None:
        return _logika.provider.get_tracer(SCOPE)
    return trace.get_tracer(SCOPE)


@contextmanager
def event(
    name: str,
    attributes: Mapping[str, Attribute],
    *,
    root: bool = False,
    refusal: Callable[[BaseException], Mapping[str, Attribute] | None] | None = None,
) -> Iterator[Span]:
    """An operation's span, current for the Logika events inside it. An exception escaping it ends it in error,
    unless `refusal` maps it to the attributes of an outcome the operation answers with on purpose (a 401, a
    budget's 429): those are set and the span ends cleanly, the exception still propagating."""
    # logika: ignore[dynamic-span-name] -- the callers name declared events with string literals
    span = tracer().start_span(name, context=_parent(root), attributes=present(attributes))
    token = _current.set(span)
    try:
        yield span
    except BaseException as error:
        outcome = refusal(error) if refusal is not None else None
        if outcome is None:
            failed(span, error)
        else:
            span.set_attributes(present(outcome))
        raise
    finally:
        _current.reset(token)
        span.end()


def moment(name: str, attributes: Mapping[str, Attribute], *, root: bool = False) -> None:
    """An event without a duration, a child of the current Logika span unless `root`."""
    # logika: ignore[dynamic-span-name] -- the callers name declared events with string literals
    tracer().start_span(name, context=_parent(root), attributes=present(attributes)).end()


def failed(span: Span, error: BaseException) -> None:
    """End `span` in error for a failure the code carries on from."""
    span.record_exception(error)
    span.set_status(Status(StatusCode.ERROR, f"{type(error).__name__}: {error}"))


def traceparent() -> str | None:
    """The W3C traceparent of the current Logika span, for the Rust module to parent its spans on."""
    span = _current.get()
    if span is None:
        return None
    context = span.get_span_context()
    if not context.is_valid:
        return None
    return f"00-{context.trace_id:032x}-{context.span_id:016x}-{int(context.trace_flags):02x}"


def _parent(root: bool) -> Context | None:
    if root:
        return Context()
    span = _current.get()
    if span is not None:
        return trace.set_span_in_context(span, Context())
    # Started by `start`: never under a span of LiteLLM's own OpenTelemetry integration. Without it, the
    # application's own context, whose spans its own Logika instance records.
    return Context() if _logika is not None else None


def present(attributes: Mapping[str, Attribute]) -> dict[str, str | bool | int | float]:
    return {name: value for name, value in attributes.items() if value is not None}


def _start_rust(service_version: str, ledger: Path) -> None:
    from litellm.rust_bridge._native import logika_shutdown, logika_start

    if logika_start(service_version, str(ledger)):
        atexit.register(logika_shutdown)


def _otlp_headers(value: str) -> dict[str, str]:
    pairs = (item.split("=", 1) for item in value.split(",") if "=" in item)
    return {urllib.parse.unquote(k).strip().lower(): urllib.parse.unquote(v).strip() for k, v in pairs}
