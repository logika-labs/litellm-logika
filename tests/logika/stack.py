"""A LiteLLM proxy to drive: the fake model provider, a fresh Postgres database, and the proxy itself (through
`tests.logika.serve`, with any plants), on free ports; the tests and the demo both use it.

Postgres: `LOGIKA_DEMO_POSTGRES` names a server to make databases on (an admin URL, e.g.
`postgresql://postgres:postgres@127.0.0.1:5432/postgres`); without it, a `postgres:17-alpine` container is
started for the run and removed after.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import psycopg
import yaml

from tests.logika.upstream import Upstream

ROOT = Path(__file__).resolve().parents[2]
MASTER_KEY = "sk-logika-demo-master"
STARTUP_S = 600.0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def postgres_server() -> Iterator[str]:
    """An admin URL of a Postgres server to make databases on."""
    named = os.environ.get("LOGIKA_DEMO_POSTGRES")
    if named:
        yield named
        return
    port = free_port()
    name = f"litellm-logika-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_PASSWORD=postgres",
            "-p",
            f"127.0.0.1:{port}:5432",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "postgres:17-alpine",
        ],
        check=True,
        capture_output=True,
    )
    url = f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres"
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                psycopg.connect(url, connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@contextmanager
def database(admin_url: str) -> Iterator[str]:
    name = f"litellm_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    base = admin_url.rsplit("/", 1)[0]
    try:
        yield f"{base}/{name}"
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def config(upstream: Upstream) -> dict[str, object]:
    """Two model groups: `gpt-4o` answers; `flaky` fails and falls back to `gpt-4o`, cooling its deployment
    down. The response cache is on, in memory, keyed as LiteLLM keys it."""
    return {
        "model_list": [
            {
                "model_name": "gpt-4o",
                "litellm_params": {"model": "openai/gpt-4o", "api_base": upstream.url, "api_key": "x"},
            },
            {
                "model_name": "flaky",
                "litellm_params": {"model": "openai/fail-1", "api_base": upstream.url, "api_key": "x"},
            },
        ],
        "router_settings": {
            "fallbacks": [{"flaky": ["gpt-4o"]}],
            "num_retries": 0,
            "allowed_fails": 0,
            "cooldown_time": 30,
        },
        "litellm_settings": {"cache": True, "cache_params": {"type": "local"}},
        "general_settings": {"master_key": MASTER_KEY, "apply_user_budget_to_team_keys": True},
    }


@dataclass
class Proxy:
    url: str
    process: subprocess.Popen[bytes]
    log: Path

    def admin(self) -> httpx.Client:
        return httpx.Client(base_url=self.url, headers={"authorization": f"Bearer {MASTER_KEY}"}, timeout=60)

    def post(self, path: str, body: Mapping[str, object], key: str = MASTER_KEY) -> httpx.Response:
        return httpx.post(f"{self.url}{path}", json=body, headers={"authorization": f"Bearer {key}"}, timeout=60)

    def chat(self, key: str, model: str = "gpt-4o", text: str = "Hello?", **extra: object) -> httpx.Response:
        return self.post(
            "/chat/completions", {"model": model, "messages": [{"role": "user", "content": text}], **extra}, key
        )


@contextmanager
def proxy(
    upstream: Upstream,
    database_url: str,
    workdir: Path,
    *,
    plants: Sequence[str] = (),
    environ: Mapping[str, str] | None = None,
) -> Iterator[Proxy]:
    """The proxy on a free port until the block ends, then stopped with SIGTERM as a deploy stops it."""
    config_path = workdir / "config.yaml"
    config_path.write_text(yaml.safe_dump(config(upstream)))
    port = free_port()
    log = workdir / "proxy.log"
    env = {
        **os.environ,
        **(environ or {}),
        "DATABASE_URL": database_url,
        "LITELLM_MASTER_KEY": MASTER_KEY,
        "LOGIKA_LEDGER": str(ROOT / "logika.json"),
        "DISABLE_SCHEMA_UPDATE": "false",
    }
    arguments = [a for name in plants for a in ("--plant", name)]
    with log.open("wb") as out:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.logika.serve",
                *arguments,
                "--",
                "--config",
                str(config_path),
                "--port",
                str(port),
                "--num_workers",
                "1",
            ],
            cwd=ROOT,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + STARTUP_S
        while True:
            if process.poll() is not None:
                raise RuntimeError(f"the proxy exited with {process.returncode}:\n{log.read_text()[-4000:]}")
            try:
                if httpx.get(f"{url}/health/readiness", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"the proxy did not start in {STARTUP_S:.0f}s:\n{log.read_text()[-4000:]}")
            time.sleep(0.5)
        yield Proxy(url, process, log)
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()


def provision(proxy: Proxy) -> dict[str, str]:
    """The accounts the scenarios use: two teams; a user whose budget is spent (max 0); a team key of that user's;
    and a key of each team. Returns the keys by name."""
    with proxy.admin() as admin:
        for team in ("team-a", "team-b"):
            admin.post("/team/new", json={"team_id": team, "team_alias": team}).raise_for_status()
        admin.post("/user/new", json={"user_id": "spent-user", "max_budget": 0.0}).raise_for_status()
        keys: dict[str, str] = {}
        for name, body in (
            ("spent_user_team_key", {"user_id": "spent-user", "team_id": "team-a"}),
            ("team_a", {"team_id": "team-a"}),
            ("team_b", {"team_id": "team-b"}),
        ):
            response = admin.post("/key/generate", json=body)
            response.raise_for_status()
            keys[name] = str(response.json()["key"])
    return keys


def dump(value: object) -> str:
    return json.dumps(value, indent=2, default=str)
