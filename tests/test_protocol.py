"""Drive the production HTTP parser/handler with an HTTP client over duplex OS pipes."""

import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from usagelimits.auth import Allowlist
from usagelimits.codex import CodexSource
from usagelimits.organization import OrganizationSource
from usagelimits.protocol import Protocol, VERSION
from usagelimits.server import Handler, main


class PipeEnd:
    def __init__(self, read_fd, write_fd):
        self.reader = os.fdopen(read_fd, "rb")
        self.writer = os.fdopen(write_fd, "wb", buffering=0)

    def sendall(self, data):
        self.writer.write(data)
        self.writer.flush()

    def makefile(self, mode, buffering=-1):
        assert mode == "rb"
        return os.fdopen(os.dup(self.reader.fileno()), mode, buffering)

    def settimeout(self, timeout):
        pass

    def close(self):
        self.reader.close()
        self.writer.close()


def exchange(server, method, path, body, headers):
    req_r, req_w = os.pipe()
    res_r, res_w = os.pipe()
    client = http.client.HTTPConnection("127.0.0.1", 8765)
    client.sock = PipeEnd(res_r, req_w)
    peer = PipeEnd(req_r, res_w)

    def serve():
        try:
            Handler(peer, ("127.0.0.1", 1), server)
        finally:
            peer.close()

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    try:
        client.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for key, value in headers:
            client.putheader(key, value)
        # An auth rejection can arrive after the headers, before the client
        # finishes its body. Read and assert the actual HTTP response anyway.
        with contextlib.suppress(BrokenPipeError):
            client.endheaders(body)
        with client.getresponse() as response:
            return response.status, dict(response.getheaders()), response.read()
    finally:
        client.close()
        worker.join(timeout=2)
        assert not worker.is_alive()


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.agents = Path(folder.name) / "agents"
        self.token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(self.token.encode()).hexdigest()
        self.agents.write_text(f"reader {digest}\n")
        self.agents.chmod(0o600)
        with patch("os.environ", {}):
            api = OrganizationSource.from_env()
        self.server = Mock(agents=Allowlist(str(self.agents)),
                           protocol=Protocol(CodexSource(None), api))
        self.headers = {
            "Host": "127.0.0.1:8765",
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": VERSION,
        }

    def http(self, body=b"", *, method="POST", path="/mcp", headers=None, duplicate=()):
        fields = self.headers | {"Content-Length": str(len(body))} | (headers or {})
        return exchange(self.server, method, path, body,
                        [(k, v) for k, v in fields.items() if v is not None] + list(duplicate))

    def rpc(self, method, params=None, *, request_id=1, **options):
        msg = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            msg["id"] = request_id
        if params is not None:
            msg["params"] = params
        status, _, data = self.http(json.dumps(msg).encode(), **options)
        return status, json.loads(data) if data else None

    def test_initialize_list_and_call_every_tool_with_no_sources(self):
        status, reply = self.rpc("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1"},
        }, headers={"MCP-Protocol-Version": None})
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["protocolVersion"], VERSION)
        self.assertEqual(reply["result"]["serverInfo"]["name"], "UsageLimits")
        self.assertEqual(self.rpc("notifications/initialized", request_id=None), (202, None))
        status, listing = self.rpc("tools/list")
        self.assertEqual(status, 200)
        tools = listing["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {
            "codex_allowance_windows", "codex_banked_resets", "chatgpt_token_activity", "chatgpt_remaining_quota",
            "openai_completion_usage", "openai_spend",
        })
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["annotations"]["readOnlyHint"])
                args = {} if not tool["inputSchema"]["required"] else {
                    "start_date": "2025-01-01", "end_date": "2025-01-02"}
                status, reply = self.rpc("tools/call", {"name": tool["name"], "arguments": args})
                self.assertEqual(status, 200)
                result = reply["result"]
                value = result["structuredContent"]
                self.assertFalse(result["isError"])
                self.assertEqual(value["status"], "unavailable")
                self.assertEqual(set(value), {"status", "reason"})
                if tool["name"] == "chatgpt_remaining_quota":
                    self.assertEqual(value["reason"], "unsupported_counter")
                self.assertEqual(json.loads(result["content"][0]["text"]), value)

    def test_bearer_authentication_precedes_dispatch_on_every_mcp_method(self):
        for verb in ("POST", "GET", "DELETE"):
            for value in (None, "Bearer " + secrets.token_urlsafe(32), "Basic " + self.token):
                with self.subTest(verb=verb):
                    status, headers, data = self.http(method=verb, headers={"Authorization": value})
                    self.assertEqual(status, 401)
                    self.assertIn("Bearer", headers["WWW-Authenticate"])
                    self.assertEqual(data, b"")
        for verb in ("GET", "DELETE", "OPTIONS"):
            self.assertEqual(self.http(method=verb)[0], 405)
        self.assertEqual(self.rpc("ping"), (200, {"jsonrpc": "2.0", "id": 1, "result": {}}))
        self.assertEqual(self.http(duplicate=[("Authorization", self.headers["Authorization"])])[0],
                         401)

    def test_host_and_origin_and_empty_health_probe(self):
        for headers in [
            {"Host": "unknown.invalid:8765"}, {"Host": None}, {"Origin": "null"},
            {"Origin": "https://example.invalid"}, {"Host": "127.0.0.1"},
            {"Origin": "http://127.0.0.1:8765.example.invalid"},
        ]:
            self.assertEqual(self.http(method="GET", path="/healthz", headers=headers)[0], 403)
        self.assertEqual(self.http(duplicate=[("Host", self.headers["Host"])])[0], 403)
        self.assertEqual(self.http(duplicate=[("Origin", "http://localhost:8765")] * 2)[0], 403)
        status, headers, body = self.http(method="GET", path="/healthz", headers={
            "Authorization": None, "Host": "localhost:8765", "Origin": "http://localhost:8765"})
        self.assertEqual((status, json.loads(body)), (200, {"status": "ok"}))
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_stateless_tunnel_calls_accept_known_protocol_headers(self):
        params = {"name": "chatgpt_remaining_quota", "arguments": {}}
        for version in (None, "2025-03-26", VERSION, "2025-11-25", "2026-07-28"):
            with self.subTest(version=version):
                code, reply = self.rpc("tools/call", params, headers={"MCP-Protocol-Version": version})
                self.assertEqual(code, 200)
                self.assertEqual(reply["result"]["structuredContent"]["reason"], "unsupported_counter")
        for version in ("", "9999-01-01"):
            self.assertEqual(self.rpc("tools/call", params, headers={"MCP-Protocol-Version": version})[0], 400)
        self.assertEqual(self.rpc("tools/call", params, duplicate=[("MCP-Protocol-Version", VERSION)])[0], 400)
        self.assertEqual(self.rpc("tools/call", params, headers={"Authorization": None, "MCP-Protocol-Version": "2026-07-28"})[0], 401)

    def test_malformed_messages_are_bounded_and_sanitized(self):
        sentinel = "private-test-detail"
        for blob in [b"{", b'{"a":0,"a":1}', b'{"bad":NaN}', b"\xff", b"[" * 1200]:
            status, _, data = self.http(blob)
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(data)["error"]["code"], -32700)
        for change, expected in [
            ({"Content-Length": "20000"}, 413), ({"Transfer-Encoding": "chunked"}, 411),
            ({"Content-Type": "text/plain"}, 415), ({"Accept": "text/plain"}, 406),
        ]:
            self.assertEqual(self.http(headers=change)[0], expected)
        self.assertEqual(self.http(duplicate=[("Content-Length", "0")])[0], 411)
        self.assertEqual(self.rpc("ping", headers={"MCP-Protocol-Version": "unknown"})[0], 400)
        self.assertEqual(self.rpc("initialize", {})[1]["error"]["code"], -32602)
        self.assertEqual(self.http(path=f"/mcp?q={sentinel}")[0], 404)
        for name, args in [
            ("account/rateLimitResetCredit/consume", {}),
            ("openai_completion_usage", {"start_date": "2025-01-01", "end_date": "2025-01-02",
                                         "project_ids": [sentinel]}),
            ("openai_spend", {"organization_id": sentinel}),
            ("codex_allowance_windows", {"method": sentinel}),
            ("codex_banked_resets", {"redeem": True}),
            ("openai_spend", {"start_date": "2025-01-01", "end_date": "2025-02-02"}),
        ]:
            _, reply = self.rpc("tools/call", {"name": name, "arguments": args})
            self.assertEqual(reply["error"]["code"], -32602)
            self.assertNotIn(sentinel, json.dumps(reply))
        self.assertEqual(self.rpc("account/rateLimits/read")[1]["error"]["code"], -32601)

    def test_secret_values_and_upstream_exceptions_do_not_escape(self):
        marker = "synthetic-sensitive-provider-error"
        private_url = "/mcp?project=fake-private-scope"
        fake_codex = Mock()
        fake_codex.allowance.side_effect = ValueError(marker + self.token + private_url)
        self.server.protocol = Protocol(fake_codex, Mock())
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(captured):
            status, reply = self.rpc("tools/call", {"name": "codex_allowance_windows"})
            self.assertEqual(status, 500)
            _, _, unknown_method = self.http(method="FAKE-" + marker, path=private_url)
            _, _, unknown_path = self.http(path=private_url)
        output = captured.getvalue() + str(reply) + repr((unknown_method, unknown_path))
        for private in (marker, self.token, private_url, "fake-private-scope"):
            self.assertNotIn(private, output)

    def test_startup_fails_closed_before_opening_socket(self):
        for config in ({}, {"USAGELIMITS_AGENTS_FILE": str(self.agents) + ".missing"}):
            with patch("os.environ", config), patch("usagelimits.server.Server") as server:
                with self.assertRaisesRegex(SystemExit, "allowlist"):
                    main()
                server.assert_not_called()
