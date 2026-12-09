"""The demo: drive a real proxy through the flows Logika judges, with any planted bugs, for `logika test` to judge.

    logika test "uv run python -m tests.logika.demo"                                       # the clean run
    logika test "uv run python -m tests.logika.demo --plant user_budget_skipped_for_team_keys"
    logika test "uv run python -m tests.logika.demo --plant cached_tokens_on_uncached_basis"

`logika test` gives the command a local capture and a placeholder key; the proxy this starts inherits them, so
its Logika events (Python's and the Rust module's) are captured, and Logika's server judges them against
`logika.json`. The clean run raises only `cache_stays_in_team` (LiteLLM's cache keys on the request, not the
team: BerriAI/litellm#29955); each plant adds the issue its rule catches.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from tests.logika import stack
from tests.logika.plants import PLANTS
from tests.logika.upstream import Upstream


def run(plants: list[str]) -> None:
    with (
        tempfile.TemporaryDirectory(prefix="litellm-logika-") as tmp,
        Upstream() as upstream,
        stack.postgres_server() as postgres,
        stack.database(postgres) as database,
        stack.proxy(upstream, database, Path(tmp), plants=plants) as proxy,
    ):
        keys = stack.provision(proxy)
        say = lambda what, response: print(f"{what}: {response.status_code}", file=sys.stderr)  # noqa: E731
        say("a paid call (team-a)", proxy.chat(keys["team_a"], text="What is a budget?"))
        say("the same question (team-b)", proxy.chat(keys["team_b"], text="What is a budget?"))
        say("a call to a failing deployment", proxy.chat(keys["team_a"], model="flaky", text="Fall back?"))
        say("again, while it cools down", proxy.chat(keys["team_a"], model="flaky", text="Still cooling?"))
        say("a team key of a user whose budget is spent", proxy.chat(keys["spent_user_team_key"], text="Over?"))
        with proxy.admin() as admin:
            limited = str(admin.post("/key/generate", json={"rpm_limit": 1}).json()["key"])
        say("a key limited to one request a minute", proxy.chat(limited, text="One"))
        say("its second request", proxy.chat(limited, text="Two"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plant", action="append", default=[], choices=sorted(PLANTS))
    run(parser.parse_args().plant)


if __name__ == "__main__":
    main()
