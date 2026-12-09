"""Real LiteLLM bugs, planted back into a running proxy: the tests and the demo show Logika's rules catching them.

Each plant changes LiteLLM's code in the process that serves, the way the bug once read (the source line
itself where the bug was one line), and leaves every Logika event alone: what catches the bug is the ledger's
rules over the values the code logged, not a test written for the bug.

- `user_budget_skipped_for_team_keys` (BerriAI/litellm#12905, "User Budget Not Enforced for Virtual Keys
  Belonging to Teams"): a team key is let through on its user's exhausted budget even when
  `apply_user_budget_to_team_keys` says the user's budget applies. Caught by `budget_gate`'s validate.
- `cached_tokens_on_uncached_basis` (BerriAI/litellm#40277, "cached_tokens can exceed input_tokens"): the
  provider's prompt tokens are taken on an uncached basis while the cached tokens are added beside them, so
  the call reports more cached tokens than prompt tokens and is costed on the wrong split. Caught by
  `llm_call`'s validate.
"""

from __future__ import annotations

import inspect
import textwrap
from collections.abc import Callable, Mapping


def _replace_in_function(module: object, name: str, old: str, new: str) -> None:
    """Recompile `module.name` from its own source with one line changed, in the module's namespace."""
    function = getattr(module, name)
    source = textwrap.dedent(inspect.getsource(function))
    if source.count(old) != 1:
        raise RuntimeError(f"the plant no longer matches {module.__name__}.{name}: LiteLLM changed")  # type: ignore[attr-defined]
    namespace: dict[str, object] = {}
    code = compile(source.replace(old, new), inspect.getsourcefile(function) or "<plant>", "exec")
    exec(code, vars(module), namespace)  # noqa: S102  # the plant is the test's own code
    setattr(module, name, namespace[name])


def user_budget_skipped_for_team_keys() -> None:
    from litellm.proxy.auth import auth_checks, user_api_key_auth

    _replace_in_function(
        auth_checks,
        "common_checks",
        'if is_team_key and general_settings.get("apply_user_budget_to_team_keys") is not True:',
        "if is_team_key:",
    )
    user_api_key_auth.common_checks = auth_checks.common_checks  # type: ignore[attr-defined]


def cached_tokens_on_uncached_basis() -> None:
    from litellm.llms.openai import openai

    original = openai.convert_to_model_response_object

    def uncached_basis(*args: object, **kwargs: object) -> object:
        response = kwargs.get("response_object")
        usage = response.get("usage") if isinstance(response, dict) else None
        details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if isinstance(usage, dict) and isinstance(cached, int):
            usage["prompt_tokens"] = int(usage["prompt_tokens"]) - cached
        return original(*args, **kwargs)

    openai.convert_to_model_response_object = uncached_basis  # type: ignore[assignment]


PLANTS: Mapping[str, Callable[[], None]] = {
    "user_budget_skipped_for_team_keys": user_budget_skipped_for_team_keys,
    "cached_tokens_on_uncached_basis": cached_tokens_on_uncached_basis,
}
