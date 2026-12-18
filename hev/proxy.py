"""Recording reverse proxy for the Anthropic Messages API.

Harnesses are pointed at http://127.0.0.1:<port>; every request is forwarded
unchanged to the upstream API and the response is streamed straight back.
While streaming, the proxy parses usage from the SSE events (or the JSON
body) and appends one record per call to a JSONL file.

Credentials: request headers are forwarded but never written anywhere.
Request bodies are stored (they contain prompts, not keys) only for the
first call of a run, to measure initial prompt overhead.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "accept-encoding",
}


def _request_stats(body: dict) -> dict:
    """Size breakdown of a Messages request. Chars, not tokens."""
    tools = body.get("tools") or []
    system = body.get("system")
    messages = body.get("messages") or []
    tool_result_chars = 0
    # Tool results appended since the previous assistant turn.
    if messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), list):
        for block in messages[-1]["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_result_chars += len(json.dumps(block.get("content", "")))
    return {
        "model": body.get("model"),
        "stream": bool(body.get("stream")),
        "n_messages": len(messages),
        "n_tools": len(tools),
        "tools_chars": len(json.dumps(tools)) if tools else 0,
        "system_chars": len(json.dumps(system)) if system else 0,
        "messages_chars": len(json.dumps(messages)),
        "new_tool_result_chars": tool_result_chars,
        "thinking": body.get("thinking"),
        "effort": (body.get("output_config") or {}).get("effort"),
        "max_tokens": body.get("max_tokens"),
    }


class _UsageParser:
    """Accumulates usage from an SSE stream or a JSON body."""

    def __init__(self, streaming: bool):
        self.streaming = streaming
        self.buf = b""
        self.raw = b""
        self.usage: dict = {}
        self.model = None
        self.stop_reason = None
        self.content_blocks: dict[str, int] = {}
        self.error = None

    def feed(self, chunk: bytes) -> None:
        if not self.streaming:
            self.raw += chunk
            return
        self.buf += chunk
        while b"\n\n" in self.buf:
            event, self.buf = self.buf.split(b"\n\n", 1)
            for line in event.split(b"\n"):
                if line.startswith(b"data:"):
                    try:
                        self._on_event(json.loads(line[5:].strip()))
                    except ValueError:
                        pass

    def _merge_usage(self, u: dict | None) -> None:
        if not u:
            return
        for k, v in u.items():
            if v is not None:
                self.usage[k] = v  # message_delta values are cumulative

    def _on_event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "message_start":
            msg = ev.get("message", {})
            self.model = msg.get("model")
            self._merge_usage(msg.get("usage"))
        elif t == "message_delta":
            self._merge_usage(ev.get("usage"))
            self.stop_reason = (ev.get("delta") or {}).get("stop_reason") or self.stop_reason
        elif t == "content_block_start":
            bt = (ev.get("content_block") or {}).get("type", "unknown")
            self.content_blocks[bt] = self.content_blocks.get(bt, 0) + 1
        elif t == "error":
            self.error = ev.get("error")

    def finish(self) -> None:
        if self.streaming:
            return
        try:
            body = json.loads(self.raw or b"{}")
        except ValueError:
            return
        if body.get("type") == "error":
            self.error = body.get("error")
            return
        self.model = body.get("model")
        self.stop_reason = body.get("stop_reason")
        self._merge_usage(body.get("usage"))
        for block in body.get("content") or []:
            bt = block.get("type", "unknown")
            self.content_blocks[bt] = self.content_blocks.get(bt, 0) + 1


class RecordingProxy:
    def __init__(self, log_path: Path, upstream: str = "https://api.anthropic.com",
                 first_request_path: Path | None = None):
        self.log_path = log_path
        self.upstream = urlsplit(upstream)
        self.first_request_path = first_request_path
        self._lock = threading.Lock()
        self._seq = 0
        self._label = None  # set by the runner, e.g. "turn-2"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def set_label(self, label: str | None) -> None:
        self._label = label

    # Optional callable returning a JSON-able dict, served at GET /__hev/status for harness
    # extensions (Pi, OpenCode) to show the session's cost so far.
    status_fn = None

    def start(self) -> "RecordingProxy":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _write(self, record: dict) -> None:
        with self._lock:
            with self.log_path.open("a") as f:
                f.write(json.dumps(record) + "\n")

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _handler(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"  # close-delimited responses; no chunking needed

            def log_message(self, *args):  # silence default stderr logging
                pass

            def _read_body(self) -> bytes:
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    out = b""
                    while True:
                        size = int(self.rfile.readline().strip(), 16)
                        if size == 0:
                            self.rfile.readline()
                            return out
                        out += self.rfile.read(size)
                        self.rfile.readline()
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                if self.path == "/__hev/status":  # local only; never forwarded upstream
                    body = json.dumps(proxy.status_fn() if proxy.status_fn else {}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._forward(b"")

            def do_POST(self):
                self._forward(self._read_body())

            def _forward(self, body: bytes):
                seq = proxy._next_seq()
                t0 = time.time()
                path = self.path
                req_json = None
                if body:
                    try:
                        req_json = json.loads(body)
                    except ValueError:
                        pass
                is_messages = path.split("?")[0].rstrip("/").endswith("/v1/messages")
                if is_messages and req_json and proxy.first_request_path and not proxy.first_request_path.exists():
                    proxy.first_request_path.write_text(json.dumps(req_json, indent=1))

                headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
                headers["Accept-Encoding"] = "identity"
                up = proxy.upstream
                conn_cls = http.client.HTTPSConnection if up.scheme == "https" else http.client.HTTPConnection
                conn = conn_cls(up.hostname, up.port, timeout=900)
                record = {
                    "seq": seq, "label": proxy._label, "ts": t0, "method": self.command,
                    "path": path.split("?")[0], "kind": "messages" if is_messages else "other",
                }
                if is_messages and req_json:
                    record["request"] = _request_stats(req_json)
                try:
                    conn.request(self.command, path, body=body or None, headers=headers)
                    resp = conn.getresponse()
                    ctype = resp.getheader("Content-Type", "")
                    parser = _UsageParser(streaming="text/event-stream" in ctype)
                    self.send_response(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        if k.lower() not in HOP_BY_HOP and k.lower() != "content-encoding":
                            self.send_header(k, v)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    first_byte = None
                    while True:
                        chunk = resp.read1(65536)
                        if not chunk:
                            break
                        first_byte = first_byte or time.time()
                        parser.feed(chunk)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    parser.finish()
                    record.update({
                        "status": resp.status,
                        "request_id": resp.getheader("request-id"),
                        "response_model": parser.model,
                        "usage": parser.usage or None,
                        "stop_reason": parser.stop_reason,
                        "content_blocks": parser.content_blocks,
                        "error": parser.error,
                        "ttfb_s": round(first_byte - t0, 3) if first_byte else None,
                    })
                except Exception as e:  # network failure: report to client, keep record
                    record.update({"status": None, "error": {"type": type(e).__name__, "message": str(e)}})
                    try:
                        self.send_error(502, "proxy upstream error")
                    except Exception:
                        pass
                finally:
                    conn.close()
                    record["duration_s"] = round(time.time() - t0, 3)
                    proxy._write(record)

        return Handler
