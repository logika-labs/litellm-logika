"""The proxy, with plants (`tests.logika.plants`) applied first: `python -m tests.logika.serve [--plant NAME]... --
<litellm's own arguments>`. The proxy runs in this process (one worker), so a plant is in the code it serves."""

from __future__ import annotations

import sys

from tests.logika.plants import PLANTS


def main(argv: list[str]) -> None:
    plants: list[str] = []
    while argv and argv[0] == "--plant":
        plants.append(argv[1])
        argv = argv[2:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    for name in plants:
        PLANTS[name]()
    from litellm.proxy.proxy_cli import run_server

    sys.argv = ["litellm", *argv]
    run_server()


if __name__ == "__main__":
    main(sys.argv[1:])
