"""Loopback-facing MCP HTTP endpoint. Log only bounded protocol diagnostics."""

import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .auth import Allowlist
from .codex import CodexSource
from .organization import OrganizationSource
from .protocol import VERSION, Protocol, error

PORT = 8765
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
MAX_BODY = 16 * 1024
# Transport compatibility for this stateless, read-only JSON-RPC subset.
# Keep the legacy initialize negotiation unchanged; do not advertise discovery.
CALL_VERSIONS = {"2025-03-26", VERSION, "2025-11-25", "2026-07-28"}
COMMAND_ID = re.compile(r"cmd_[0-9a-f]{8}(?:_[0-9a-f]{4}){3}_[0-9a-f]{12}\Z")


def unique_members(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate member")
    return obj


def reject_constant(_: str) -> None:
    raise ValueError("invalid JSON constant")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 8

    def log_message(self, *args):
        pass

    def handle_expect_100(self):
        self.reply(417)
        return False

    def send_error(self, code, message=None, explain=None):
        # The base implementation includes untrusted method/path/parser details.
        self.reply(code)

    def reply(self, status, body=None, **headers):
        data = b"" if body is None else json.dumps(body, allow_nan=False).encode("ascii")
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if data:
            self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def single_header(self, name: str) -> str:
        values = self.headers.get_all(name, [])
        return values[0] if len(values) == 1 else ""

    def route(self):
        host = self.single_header("Host").lower()
        if host not in HOSTS:
            return self.reply(403)
        origins = self.headers.get_all("Origin", [])
        if origins and origins != [f"http://{host}"]:
            return self.reply(403)
        if self.path == "/healthz" and self.command == "GET":
            return self.reply(200, {"status": "ok"})
        if not self.server.agents.accepts(self.single_header("Authorization")):
            return self.reply(401, **{"WWW-Authenticate": 'Bearer realm="UsageLimits"'})
        if self.path != "/mcp":
            return self.reply(404)
        if self.command != "POST":
            return self.reply(405, Allow="POST")
        self.post_message()

    do_GET = do_DELETE = do_POST = do_HEAD = do_OPTIONS = do_PUT = do_PATCH = route

    def post_message(self):
        media = self.single_header("Content-Type").split(";", 1)[0].strip().lower()
        if media != "application/json" or "Content-Encoding" in self.headers:
            return self.reply(415)
        accepted = {
            item.split(";", 1)[0].strip().lower()
            for item in ",".join(self.headers.get_all("Accept", [])).split(",")
        }
        if not {"application/json", "text/event-stream"} <= accepted:
            return self.reply(406)
        length = self.single_header("Content-Length")
        if "Transfer-Encoding" in self.headers or not length.isascii() or not length.isdigit():
            return self.reply(411)
        if len(length) > 6 or int(length) > MAX_BODY:
            return self.reply(413)
        raw = self.rfile.read(int(length))
        try:
            if len(raw) != int(length):
                raise ValueError()
            message = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_members,
                                 parse_constant=reject_constant)
        except (ValueError, RecursionError):
            return self.reply(400, error(None, -32700, "Invalid JSON"))

        is_init = isinstance(message, dict) and message.get("method") == "initialize"
        versions = self.headers.get_all("MCP-Protocol-Version", [])
        version_ok = not versions or (len(versions) == 1 and versions[0] in CALL_VERSIONS)
        if isinstance(message, dict) and message.get("method") == "tools/call":
            request_id = self.single_header("X-Request-Id")
            diagnostic = {"event": "mcp_tool_call_transport",
                          "version": ("absent" if not versions else versions[0]
                                      if len(versions) == 1 and version_ok else "rejected"),
                          "session_header_present": "Mcp-Session-Id" in self.headers}
            if COMMAND_ID.fullmatch(request_id):
                diagnostic["command_id"] = request_id
            print(json.dumps(diagnostic), file=sys.stderr, flush=True)
        if not is_init and not version_ok:
            return self.reply(400, error(None, -32600, "Unsupported MCP protocol version"))
        try:
            response = self.server.protocol.dispatch(message)
        except Exception:
            # Last boundary for adapter failures. Exception text may contain upstream data.
            return self.reply(500, error(None, -32603, "Internal error"))
        if response is None:
            return self.reply(202)
        status = 400 if response.get("error", {}).get("code") == -32600 else 200
        self.reply(status, response)


class Server(ThreadingHTTPServer):
    """Bound concurrent requests, including clients still sending their headers."""

    def __init__(self, address, agents: Allowlist, protocol: Protocol):
        self.agents = agents
        self.protocol = protocol
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        pass

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    bind = os.environ.get("USAGELIMITS_BIND", "127.0.0.1")
    if bind not in {"127.0.0.1", "0.0.0.0"}:
        raise SystemExit("Invalid service bind address")
    try:
        agents = Allowlist(os.environ.get("USAGELIMITS_AGENTS_FILE", ""))
    except ValueError:
        raise SystemExit("A valid private agent allowlist is required") from None
    codex = CodexSource(os.environ.get("USAGELIMITS_CODEX_SOCKET") or None)
    api = OrganizationSource.from_env()
    try:
        with Server((bind, PORT), agents, Protocol(codex, api)) as server:
            server.serve_forever()
    except OSError:
        raise SystemExit("Service socket unavailable") from None
