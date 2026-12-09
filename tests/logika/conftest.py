"""Fixtures for the Logika tests: the proxy (`tests.logika.stack`) sending its Logika events to a local capture
receiver (Logika's conformance receiver, from the `logika_otel` checkout this fork installs), read back as spans
once the proxy has stopped and flushed."""

from __future__ import annotations

import gzip
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from logika_conformance.receiver import Receiver
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue

from tests.logika import stack


@dataclass(frozen=True)
class Captured:
    name: str
    trace_id: str
    span_id: str
    parent_id: str
    attributes: dict[str, object]
    error: bool
    enhancer: str
    """`python/…` or `rust/…`: which of the process's two Logika instances sent it."""


def _value(value: AnyValue) -> object:
    kind = value.WhichOneof("value")
    if kind == "array_value":
        return [_value(v) for v in value.array_value.values]
    return getattr(value, kind) if kind else None


def spans(receiver: Receiver) -> list[Captured]:
    found: list[Captured] = []
    for request in receiver.exports():
        if not request.path.endswith("/v1/traces") or request.status != 200:
            continue
        message = ExportTraceServiceRequest()
        body = gzip.decompress(request.body) if request.headers.get("content-encoding") == "gzip" else request.body
        message.ParseFromString(body)
        for resource in message.resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    found.append(
                        Captured(
                            name=span.name,
                            trace_id=span.trace_id.hex(),
                            span_id=span.span_id.hex(),
                            parent_id=span.parent_span_id.hex(),
                            attributes={a.key: _value(a.value) for a in span.attributes},
                            error=span.status.code == 2,
                            enhancer=request.headers.get("x-logika-enhancer", ""),
                        )
                    )
    return [span for span in found if not span.name.startswith("_")]


@pytest.fixture(scope="session")
def postgres() -> Iterator[str]:
    with stack.postgres_server() as url:
        yield url


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with Receiver() as server:
        yield server
