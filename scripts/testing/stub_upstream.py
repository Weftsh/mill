#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Test-only upstream for `model_broker.py`: an OpenAI-compatible model stub, and a TCP forwarder.

`stub <port> [cert key]` listens on loopback and requires the sentinel key in `STUB_KEY`. The last
user message picks the behavior; anything unlisted replies with fixed text. `forward <port> <host>
<port>` relays loopback connections to one address, so a containerized broker can reach a model
server on the worker host while still only talking to loopback. Logs carry no header values.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USAGE = {"prompt_tokens": 100, "completion_tokens": 7, "total_tokens": 107,
         "prompt_tokens_details": {"cached_tokens": 40}}


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return " ".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


class Handler(BaseHTTPRequestHandler):
    # Streams are chunked, as real providers send them.
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes, headers: dict | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {"content-type": "application/json"}).items():
            self.send_header(name, value)
        self.send_header("content-length", str(len(body)))
        self.send_header("connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length", 0)))
        key = os.environ["STUB_KEY"]
        keyed = self.headers.get("authorization") == f"Bearer {key}"
        body = json.loads(raw or b"{}")
        messages = body.get("messages", [])
        users = [text_of(m) for m in messages if m.get("role") == "user"]
        ask = users[-1].strip() if users else ""
        summary = {k: body.get(k) for k in ("model", "stream", "max_tokens", "max_completion_tokens",
                                             "reasoning_effort", "n", "stream_options")}
        summary.update(path=self.path, keyed=keyed, fields=sorted(body),
                       forwarded_cookie=self.headers.get("cookie"), ask=ask[:20], smuggled=b"smuggle" in raw)
        print("call " + json.dumps(summary), file=sys.stderr, flush=True)
        if not keyed:
            self.reply(401, b'{"error":"bad key"}')
            return
        if ask == "redirect":
            self.reply(302, b"", {"location": "http://127.0.0.1:1/stolen"})
            return
        if ask == "fail":
            self.reply(400, json.dumps({"error": {"message": f"upstream detail {key}"}}).encode())
            return
        if ask == "boom":
            self.reply(500, b'{"error":"boom"}')
            return
        tools = body.get("tools")
        delta: dict = {"role": "assistant", "content": "stub reply"}
        finish = "stop"
        if tools and ask.startswith("tool: ") and not any(m.get("role") == "tool" for m in messages):
            arguments = json.dumps({"command": ask[6:], "description": "stub"})
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "shell", "arguments": arguments},
            }]}
            finish = "tool_calls"
        if ask in ("echo-key", "echo-key-escaped"):
            delta = {"role": "assistant", "content": f"the key is {key}"}
        # The same key with every hyphen written as a JSON escape.
        hidden = key.replace("-", "\\u002d") if ask == "echo-key-escaped" else key
        usage = None if ask == "nousage" else USAGE
        if not body.get("stream"):
            reply = {"id": "stub", "object": "chat.completion", "model": body.get("model"),
                     "choices": [{"index": 0, "message": delta, "finish_reason": finish}]}
            if usage:
                reply["usage"] = usage
            status = int(ask.split()[1]) if ask.startswith("status ") else 200
            if ask.startswith("slow "):
                time.sleep(float(ask.split()[1]))
            self.reply(status, json.dumps(reply).replace(key, hidden).encode())
            return
        base = {"id": "stub", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
        try:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("set-cookie", "upstream=1")
            self.send_header("transfer-encoding", "chunked")
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True
            first = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            self.chunk(f"data: {json.dumps(first).replace(key, hidden)}\n\n".encode())
            if ask.startswith("slow "):
                for _ in range(int(float(ask.split()[1]) * 2)):
                    time.sleep(0.5)
                    self.chunk(b": keepalive\n\n")
            if ask == "truncate":
                self.chunk(b"")
                return
            last = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
            if usage:
                last["usage"] = usage
            self.event(last)
            self.chunk(b"data: [DONE]\n\n")
            self.chunk(b"")
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            print("disconnected", file=sys.stderr, flush=True)

    def chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def event(self, value: dict) -> None:
        self.chunk(f"data: {json.dumps(value)}\n\n".encode())


def pipe(source: socket.socket, sink: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
    finally:
        for s in (source, sink):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def forward(port: int, host: str, target: int) -> None:
    server = socket.create_server(("127.0.0.1", port))
    while True:
        client, _ = server.accept()
        try:
            upstream = socket.create_connection((host, target), 10)
            upstream.settimeout(None)
        except OSError:
            client.close()
            continue
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()


if __name__ == "__main__":
    if sys.argv[1] == "forward":
        forward(int(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    else:
        httpd = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Handler)
        if len(sys.argv) > 3:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(sys.argv[3], sys.argv[4])
            httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        httpd.serve_forever()
