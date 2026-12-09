"""The Logika events LiteLLM's callbacks see: each finished LLM call with its usage, cost and cache facts, and each
router fallback. `litellm.logika.start` registers it; see that module for where the events go."""

from __future__ import annotations

from collections.abc import Mapping

from litellm import logika
from litellm.integrations.custom_logger import CustomLogger


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def call_attributes(kwargs: Mapping[str, object], outcome: str) -> dict[str, logika.Attribute]:
    """`llm_call`'s params from a callback's kwargs: the usage LiteLLM reported beside the cost it computed from
    it, so a rule can hold one to the other."""
    payload = _mapping(kwargs.get("standard_logging_object"))
    metadata = _mapping(payload.get("metadata"))
    usage = _mapping(metadata.get("usage_object"))
    prompt_details = _mapping(usage.get("prompt_tokens_details"))
    breakdown = _mapping(payload.get("cost_breakdown"))
    error = _mapping(payload.get("error_information"))
    cache_hit = payload.get("cache_hit")
    if cache_hit is None:
        cache_hit = kwargs.get("cache_hit")
    return {
        "call_id": _str(kwargs.get("litellm_call_id")) or _str(payload.get("litellm_call_id")) or "",
        "call_type": _str(payload.get("call_type")) or _str(kwargs.get("call_type")),
        "model": _str(payload.get("model")) or _str(kwargs.get("model")) or "",
        "model_group": _str(payload.get("model_group")),
        "deployment_id": _str(payload.get("model_id")),
        "provider": _str(payload.get("custom_llm_provider")),
        "outcome": outcome,
        "error_status": _str(str(error.get("error_code"))) if error.get("error_code") not in (None, "") else None,
        "prompt_tokens": _int(usage.get("prompt_tokens")),
        "completion_tokens": _int(usage.get("completion_tokens")),
        "cached_tokens": _int(prompt_details.get("cached_tokens")),
        "cache_creation_tokens": _int(usage.get("cache_creation_input_tokens")),
        "response_cost": _float(payload.get("response_cost")),
        "input_cost": _float(breakdown.get("input_cost")),
        "cache_read_cost": _float(breakdown.get("cache_read_cost")),
        "cache_hit": cache_hit is True,
        "cache_key": _str(payload.get("cache_key")) if cache_hit is True else None,
        "key_id": _str(metadata.get("user_api_key_hash")),
        "team_id": _str(metadata.get("user_api_key_team_id")),
        "user_id": _str(metadata.get("user_api_key_user_id")),
    }


class LogikaLogger(CustomLogger):
    """Emits `llm_call` once per finished call and `router_fallback` once per fallback; never raises into
    LiteLLM's logging (a failure here is logged by LiteLLM's callback runner, which Logika's bridge ships)."""

    def log_success_event(self, kwargs, response_obj, start_time, end_time) -> None:  # noqa: ANN001  # CustomLogger's signature
        logika.moment("llm_call", call_attributes(kwargs, "success"), root=True)

    def log_failure_event(self, kwargs, response_obj, start_time, end_time) -> None:  # noqa: ANN001  # CustomLogger's signature
        logika.moment("llm_call", call_attributes(kwargs, "failure"), root=True)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time) -> None:  # noqa: ANN001  # CustomLogger's signature
        logika.moment("llm_call", call_attributes(kwargs, "success"), root=True)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time) -> None:  # noqa: ANN001  # CustomLogger's signature
        logika.moment("llm_call", call_attributes(kwargs, "failure"), root=True)

    async def log_success_fallback_event(
        self, original_model_group: str, kwargs: dict, original_exception: Exception
    ) -> None:  # CustomLogger's signature
        self._fallback(original_model_group, kwargs, original_exception, "success")

    async def log_failure_fallback_event(
        self, original_model_group: str, kwargs: dict, original_exception: Exception
    ) -> None:  # CustomLogger's signature
        self._fallback(original_model_group, kwargs, original_exception, "failure")

    def _fallback(self, group: str, kwargs: Mapping[str, object], error: Exception, outcome: str) -> None:
        status = getattr(error, "status_code", None)
        logika.moment(
            "router_fallback",
            {
                "call_id": _str(kwargs.get("litellm_call_id")),
                "model_group": group,
                "fallback_model": _str(kwargs.get("model")),
                "error_type": type(error).__name__,
                "error_status": _int(status),
                "outcome": outcome,
            },
            root=True,
        )
