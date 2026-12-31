#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Test-only OpenAI-compatible model stub standing in for the worker credential broker.

It is not a model and not the broker: it lets `docker_sandbox.py` drive OpenCode's real agent
loop without any credential. Behavior is chosen by the last user message: `tool: <command>`
calls the shell tool once, `slow <seconds>` delays the reply, `fail` answers 400, anything else
replies with fixed text. It logs only paths and whether a bearer token was presented.
"""

from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return " ".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        bearer = self.headers.get("authorization", "").startswith("Bearer job-token-")
        messages = body.get("messages", [])
        tools = [t["function"]["name"] for t in body.get("tools", [])]
        users = [text_of(m) for m in messages if m.get("role") == "user"]
        ask = users[-1].strip() if users else ""
        print(f"call path={self.path} job_token={bearer} tools={len(tools)}", file=sys.stderr, flush=True)
        if tools and ask == "fail":
            self.send_response(400)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"stub failure","type":"invalid_request_error"}}')
            return
        if tools and ask.startswith("slow "):
            time.sleep(float(ask.split()[1]))
        delta: dict = {"role": "assistant", "content": "stub reply"}
        finish = "stop"
        if tools and ask.startswith("tool: ") and not any(m.get("role") == "tool" for m in messages):
            arguments = json.dumps({"command": ask[6:], "description": "stub"})
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "shell", "arguments": arguments},
            }]}
            finish = "tool_calls"
        base = {"id": "stub", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
        try:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for chunk in (
                {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                 "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}},
            ):
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
