//! Logika's Rust enhancer inside the Python module: the decisions LiteLLM makes in Rust, recorded as Logika
//! events (`logika.json` at the repository's root) under the Python span that asked for them.
//!
//! `litellm.logika.start` calls `logika_start` once per process, after its own instance: this one is a second
//! Logika instance in the same process (its own `service.instance.id` and heartbeat), sending its spans straight
//! to Logika. A span here has no Rust parent: the caller passes the W3C `traceparent` of its current Logika span,
//! and the span joins that trace as its child. Without a started instance every call here does nothing.

use std::collections::HashMap;
use std::sync::Mutex;

use opentelemetry::propagation::TextMapPropagator as _;
use opentelemetry::trace::{Span as _, Tracer as _, TracerProvider as _};
use opentelemetry::{Context, KeyValue};
use opentelemetry_sdk::propagation::TraceContextPropagator;
use pyo3::prelude::*;

static LOGIKA: Mutex<Option<logika_otel::Logika>> = Mutex::new(None);

/// Start the Rust enhancer with the ledger the Python one read; the SDK key and the control URL come from the
/// environment as for any Logika process (`OTEL_EXPORTER_OTLP_HEADERS`, `LOGIKA_CONTROL_URL`). True once it runs.
#[pyfunction]
pub(crate) fn logika_start(service_version: String, ledger: String) -> PyResult<bool> {
    let mut held = LOGIKA
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if held.is_some() {
        return Ok(true);
    }
    let logika = logika_otel::init(logika_otel::Config::new(service_version).ledger(ledger))
        .map_err(|error| pyo3::exceptions::PyRuntimeError::new_err(error.0))?;
    *held = Some(logika);
    Ok(true)
}

/// Flush and end the Rust instance; the Python side registers it at exit.
#[pyfunction]
pub(crate) fn logika_shutdown(py: Python<'_>) {
    let taken = LOGIKA
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .take();
    py.detach(move || drop(taken));
}

/// A moment (a span started and ended at once) named `name`, the child of the span `traceparent` names.
pub(crate) fn moment(name: &'static str, traceparent: Option<&str>, attributes: Vec<KeyValue>) {
    let held = LOGIKA
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let Some(logika) = held.as_ref() else {
        return;
    };
    let parent = traceparent.map_or_else(Context::new, |value| {
        let carrier = HashMap::from([("traceparent".to_owned(), value.to_owned())]);
        TraceContextPropagator::new().extract(&carrier)
    });
    let tracer = logika.tracer_provider().tracer("litellm-rust");
    let builder = tracer.span_builder(name); // logika: ignore[dynamic-span-name] -- callers name declared events with literals
    let mut span = builder
        .with_attributes(attributes)
        .start_with_context(&tracer, &parent);
    span.end();
}

/// A number from a check's JSON, as Logika's `float` params carry it.
pub(crate) fn number(value: Option<&serde_json::Value>) -> Option<f64> {
    value.and_then(serde_json::Value::as_f64)
}
