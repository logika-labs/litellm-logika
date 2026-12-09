"""A model provider for the proxy to call: a local HTTP server answering OpenAI's chat completions format.

Each answer reports usage the way OpenAI does, prompt tokens including the cached ones; a model whose name
contains `fail` answers 500, so the router falls back and cools the deployment down.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType

PROMPT_TOKENS = 1000
CACHED_TOKENS = 800
COMPLETION_TOKENS = 50


class Upstream:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
                upstream.calls.append(body)
                model = str(body.get("model", ""))
                if "fail" in model:
                    self._send(500, {"error": {"message": "the upstream failed", "type": "server_error"}})
                    return
                self._send(
                    200,
                    {
                        "id": f"chatcmpl-{len(upstream.calls)}",
                        "object": "chat.completion",
                        "created": 1_800_000_000,
                        "model": model,
                        "choices": [
                            {"index": 0, "message": {"role": "assistant", "content": "Hello."}, "finish_reason": "stop"}
                        ],
                        "usage": {
                            "prompt_tokens": PROMPT_TOKENS,
                            "completion_tokens": COMPLETION_TOKENS,
                            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
                            "prompt_tokens_details": {"cached_tokens": CACHED_TOKENS},
                        },
                    },
                )

            def _send(self, status: int, payload: object) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> Upstream:
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, tb: TracebackType | None) -> None:
        self.close()
