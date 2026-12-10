import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from usagelimits import codex, host_helper


QUOTA = {
    "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 77}},
    "rateLimitsByLimitId": {
        "codex": {
            "limitId": "codex", "limitName": "synthetic-private",
            "primary": {"usedPercent": 0, "windowDurationMins": 120, "resetsAt": 1800000000},
            "secondary": {"usedPercent": 100},
            "credits": {"balance": "synthetic-private"},
        },
        "meter-private": {"primary": {"usedPercent": 99}},
    },
    "rateLimitResetCredits": {"credits": [{"id": "synthetic-private"}]},
}
ACTIVITY = {
    "summary": {"lifetimeTokens": 120, "peakDailyTokens": None, "private": "synthetic-private"},
    "dailyUsageBuckets": [{"startDate": "2024-02-29", "tokens": 1, "private": "synthetic-private"}],
    "private": "synthetic-private",
}


class MemorySocket:
    def __init__(self, data):
        self.buffer = bytearray(data)
        self.sent = bytearray()
        self.path = None
        self.shutdown_mode = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def connect(self, path):
        self.path = path

    def shutdown(self, mode):
        self.shutdown_mode = mode

    def settimeout(self, timeout):
        assert timeout > 0

    def sendall(self, data):
        self.sent.extend(data)

    def recv(self, size):
        chunk = self.buffer[:size]
        del self.buffer[:size]
        return bytes(chunk)


class CodexProjectionTests(unittest.TestCase):
    def test_selects_codex_meter_without_leaking_opaque_data(self):
        self.assertEqual(codex.project_read("allowance", QUOTA), {
            "status": "available",
            "windows": [
                {"name": "primary", "used_percent": 0, "remaining_percent": 100,
                 "window_minutes": 120, "resets_at": 1800000000},
                {"name": "secondary", "used_percent": 100, "remaining_percent": 0,
                 "window_minutes": None, "resets_at": None},
            ],
        })

    def test_legacy_and_empty_windows(self):
        result = codex.project_read("allowance", {"rateLimits": {"primary": {"usedPercent": 1.5}}})
        self.assertEqual(result["windows"][0]["remaining_percent"], 98.5)
        for response in [
            {"rateLimits": {"limitId": "other", "primary": {"usedPercent": 10}}},
            {"rateLimitsByLimitId": {"other": {}}, "rateLimits": {"primary": {"usedPercent": 10}}},
            {"rateLimits": {"primary": None, "secondary": None}},
        ]:
            with self.subTest(response=response), self.assertRaisesRegex(codex.ReadFailure, "^no_data$"):
                codex.project_read("allowance", response)

    def test_rejects_malformed_window_without_guessing(self):
        for fields in [
            {"usedPercent": True}, {"usedPercent": "5"}, {"usedPercent": -1}, {"usedPercent": 101},
            {"usedPercent": float("nan")}, {"usedPercent": 5, "windowDurationMins": -1},
            {"usedPercent": 5, "resetsAt": "tomorrow"},
        ]:
            with self.subTest(fields=fields), self.assertRaises(codex.ReadFailure):
                codex.project_read("allowance", {"rateLimits": {"primary": fields}})

    def test_activity_preserves_periods_and_null_summary_values(self):
        self.assertEqual(codex.project_read("activity", ACTIVITY), {
            "status": "available", "scope": "chatgpt_account",
            "summary": {"lifetime_tokens": 120, "peak_daily_tokens": None, "longest_running_turn_seconds": None,
                        "current_streak_days": None, "longest_streak_days": None},
            "daily_usage": [{"start_date": "2024-02-29", "tokens": 1}],
        })
        only_summary = codex.project_read("activity", {"summary": {"lifetimeTokens": 0}})
        self.assertIsNone(only_summary["daily_usage"])
        self.assertEqual(only_summary["summary"]["lifetime_tokens"], 0)
        only_daily = codex.project_read("activity", {"dailyUsageBuckets": ACTIVITY["dailyUsageBuckets"]})
        self.assertIsNone(only_daily["summary"]["lifetime_tokens"])
        with self.assertRaisesRegex(codex.ReadFailure, "^no_data$"):
            codex.project_read("activity", {"summary": {"lifetimeTokens": None}, "dailyUsageBuckets": []})

    def test_activity_rejects_bad_types_and_noncanonical_or_impossible_dates(self):
        for raw in [
            {"summary": {"lifetimeTokens": 2**53}}, {"summary": {"lifetimeTokens": True}}, {"summary": {"peakDailyTokens": 1.5}},
            {"dailyUsageBuckets": [{"startDate": "2024-02-30", "tokens": 0}]},
            {"dailyUsageBuckets": [{"startDate": "2024-W01-1", "tokens": 0}]},
            {"dailyUsageBuckets": [{"startDate": "2024-01-01", "tokens": -3}]},
            {"dailyUsageBuckets": ["synthetic-private"]},
        ]:
            with self.subTest(raw=raw), self.assertRaisesRegex(codex.ReadFailure, "^invalid_response$"):
                codex.project_read("activity", raw)


class CodexHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.executable = self.directory / "fake-codex"

    def write_child(self, body):
        self.executable.write_text(f"#!{sys.executable}\n" + body)
        self.executable.chmod(0o700)

    def make_fixture(self, method, final):
        self.write_child(
            "import json, sys\n"
            "assert sys.argv[1:] == ['app-server', '--listen', 'stdio://']\n"
            "first = json.loads(input())\n"
            "assert first['method'] == 'initialize' and first['id'] == 0\n"
            "assert set(first['params']) == {'clientInfo'}\n"
            "print(json.dumps({'id': 0, 'result': {'private': 'synthetic-private'}}), flush=True)\n"
            "assert json.loads(input()) == {'method': 'initialized', 'params': {}}\n"
            f"assert json.loads(input()) == {{'id': 1, 'method': {method!r}}}\n"
            "print(json.dumps({'method': 'ignored', 'params': {'private': 'synthetic-private'}}))\n"
            f"print({json.dumps(final)!r}, flush=True)\n"
            "assert sys.stdin.read() == ''\n"
        )

    def test_fake_child_on_all_projections_and_socket_projection(self):
        for name, method, raw in [
            ("allowance", "account/rateLimits/read", QUOTA), ("activity", "account/usage/read", ACTIVITY),
            ("banked_resets", "account/rateLimits/read", {"rateLimitResetCredits": {"availableCount": 1,
             "credits": [{"id": "synthetic-private", "status": "available", "grantedAt": 100, "expiresAt": 200}]}}),
        ]:
            with self.subTest(name=name):
                self.make_fixture(method, {"id": 1, "result": raw})
                stream = MemorySocket(codex.COMMANDS[name])
                host_helper.handle_connection(stream, self.executable, self.directory)
                self.assertEqual(json.loads(stream.sent), codex.project_read(name, raw))
                self.assertNotIn(b"synthetic-private", stream.sent)
                peer = MemorySocket(stream.sent)
                with patch.object(codex.socket, "socket", return_value=peer):
                    result = getattr(codex.CodexSource("/fixture/usage.sock"), name)()
                self.assertEqual(result, codex.project_read(name, raw))
                self.assertEqual(peer.sent, codex.COMMANDS[name])
                self.assertEqual(peer.shutdown_mode, socket.SHUT_WR)
                self.assertEqual(peer.path, "/fixture/usage.sock")

    def test_errors_and_server_requests_are_redacted(self):
        for final, reason in [
            ({"id": 1, "error": {"code": -32601, "message": "synthetic-private"}}, "unsupported_method"),
            ({"id": 1, "error": {"code": -32000, "message": "synthetic-private"}}, "provider_error"),
            ({"id": 1, "method": "synthetic-private", "params": {}}, "interaction_required"),
            ({"id": True, "result": QUOTA}, "invalid_response"),
        ]:
            with self.subTest(reason=reason):
                self.make_fixture("account/rateLimits/read", final)
                self.assertEqual(host_helper.query_codex(self.executable, "allowance", self.directory),
                                 {"status": "unavailable", "reason": reason})

    def test_invalid_commands_never_start_children(self):
        with patch.object(host_helper, "query_codex") as query:
            for command in [b"", b"account/read\n", b"allowance", b"activity\nxyz", b"activity\0",
                            b"redeem\n", b"banked_resets\nredeem\n", b"account/rateLimitResetCredit/consume\n"]:
                stream = MemorySocket(command)
                host_helper.handle_connection(stream, self.executable, self.directory)
                self.assertEqual(json.loads(stream.sent), {"status": "unavailable", "reason": "invalid_request"})
            query.assert_not_called()

    def test_missing_executable_and_deadline(self):
        self.assertEqual(host_helper.query_codex(self.executable, "activity", self.directory)["reason"],
                         "provider_unavailable")
        self.write_child("import time\ntime.sleep(10)\n")
        with patch.object(host_helper, "READ_SECONDS", 0.1):
            self.assertEqual(host_helper.query_codex(self.executable, "activity", self.directory)["reason"], "timeout")

    def test_untrusted_helper_responses_are_projected_again(self):
        wire = {"status": "available", "available_count": 2, "details_status": "complete",
                "resets": [{"granted_at": 100, "expires_at": 120, "id": "synthetic-private"}],
                "accountId": "synthetic-private"}
        with patch.object(codex.socket, "socket", return_value=MemorySocket(json.dumps(wire).encode())):
            self.assertEqual(codex.CodexSource("/fixture/usage.sock").banked_resets(), {
                "status": "available", "available_count": 2, "details_status": "partial",
                "resets": [{"granted_at": 100, "expires_at": 120}]})
        good = codex.project_read("allowance", QUOTA)
        good["windows"][0].update({"remaining_percent": "synthetic-private", "private": "synthetic-private"})
        good["private"] = "synthetic-private"
        for content, expected in [
            (json.dumps(good).encode(), codex.project_read("allowance", QUOTA)),
            (b'{"status":"unavailable","reason":"synthetic-private"}', codex.unavailable("invalid_response")),
            (b'{"status":"available","windows":"raw"}', codex.unavailable("invalid_response")),
            (b'x' * (codex.MAX_BYTES + 1), codex.unavailable("invalid_response")),
        ]:
            with patch.object(codex.socket, "socket", return_value=MemorySocket(content)):
                self.assertEqual(codex.CodexSource("/fixture/usage.sock").allowance(), expected)
        with patch.object(codex.socket, "socket") as make_socket:
            self.assertEqual(codex.CodexSource(None).activity()["reason"], "not_configured")
            make_socket.assert_not_called()
        with patch.object(codex.socket, "socket", side_effect=OSError("synthetic-private")):
            self.assertEqual(codex.CodexSource("/fixture/usage.sock").activity()["reason"], "helper_unavailable")

    def test_directory_checks_before_binding(self):
        os.chmod(self.directory, 0o750)
        with patch.object(host_helper.socket, "socket") as make_socket:
            with self.assertRaises(ValueError):
                host_helper.serve(self.directory / "unused.sock", self.executable)
            make_socket.assert_not_called()


if __name__ == "__main__":
    unittest.main()
