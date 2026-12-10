"""Stateless MCP 2025-06-18 tools over the JSON response form of Streamable HTTP."""

import json
from dataclasses import dataclass
from typing import Callable

from . import __version__
from .codex import CodexSource
from .organization import OrganizationSource, parse_range

VERSION = "2025-06-18"


def record(properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


DATE = {"type": "string", "format": "date", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"}
COUNT = {"type": "integer", "minimum": 0}
NULLABLE_COUNT = {"type": ["integer", "null"], "minimum": 0}
RESET = record({"granted_at": COUNT, "expires_at": NULLABLE_COUNT})
PERCENT = {"type": "number", "minimum": 0, "maximum": 100}
UNAVAILABLE = record({"status": {"const": "unavailable"}, "reason": {"type": "string"}})
WINDOW = record({
    "name": {"enum": ["primary", "secondary"]},
    "used_percent": PERCENT,
    "remaining_percent": PERCENT,
    "window_minutes": NULLABLE_COUNT,
    "resets_at": NULLABLE_COUNT,
})
ACTIVITY_SUMMARY = record(dict.fromkeys(
    ("lifetime_tokens", "peak_daily_tokens", "longest_running_turn_seconds",
     "current_streak_days", "longest_streak_days"), NULLABLE_COUNT
))


def report(fields: dict) -> dict:
    available = record({"status": {"const": "available"}, **fields})
    return {"type": "object", "oneOf": [available, UNAVAILABLE]}


def organization_report(totals: dict) -> dict:
    return report({"start_date": DATE, "end_date": DATE, "totals": totals})


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    output: dict
    read: Callable[..., dict]
    date_range: bool = False

    def describe(self) -> dict:
        inputs = record({"start_date": DATE, "end_date": DATE} if self.date_range else {})
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": inputs,
            "outputSchema": self.output,
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        }


def quota_unavailable() -> dict:
    return {"status": "unavailable", "reason": "unsupported_counter"}


def error(request_id: int | str | None, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class Protocol:
    def __init__(self, codex: CodexSource, api: OrganizationSource):
        tools = (
            Tool("codex_allowance_windows", "Current primary and secondary Codex allowance windows.",
                 report({"windows": {"type": "array", "items": WINDOW}}), codex.allowance),
            Tool("codex_banked_resets",
                 "Count available banked Codex rate-limit resets and list their grant/expiration times "
                 "in UTC Unix seconds, soonest expiry first. Detail rows may be partial or absent. Never redeems a reset.",
                 report({"available_count": COUNT, "details_status": {"enum": ["complete", "partial", "not_provided"]},
                         "resets": {"type": ["array", "null"], "items": RESET}}), codex.banked_resets),
            Tool("chatgpt_token_activity",
                 "ChatGPT account lifetime activity summary and available daily token buckets.",
                 report({
                     "scope": {"const": "chatgpt_account"},
                     "summary": ACTIVITY_SUMMARY,
                     "daily_usage": {"type": ["array", "null"],
                                    "items": record({"start_date": DATE, "tokens": COUNT})},
                 }), codex.activity),
            Tool("chatgpt_remaining_quota",
                 "Availability of ChatGPT-wide remaining quota and message or token counters.",
                 UNAVAILABLE, quota_unavailable),
            Tool("openai_completion_usage",
                 "API completion input tokens, output tokens and request count for the configured "
                 "scope. UTC dates, start inclusive and end exclusive, 1 to 31 days.",
                 organization_report(record(dict.fromkeys(
                     ("input_tokens", "output_tokens", "num_model_requests"), COUNT))),
                 api.completions, True),
            Tool("openai_spend",
                 "API costs for the configured scope, totaled separately by currency. UTC dates, "
                 "start inclusive and end exclusive, 1 to 31 days.",
                 organization_report({"type": "object", "additionalProperties": {"type": "string"}}),
                 api.costs, True),
        )
        self.tools = {tool.name: tool for tool in tools}

    def dispatch(self, message: object) -> dict | None:
        if not isinstance(message, dict):
            return error(None, -32600, "Invalid request")
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return error(None, -32600, "Invalid request")
        if "id" not in message:
            # Notifications have no response. No provider operation is a notification.
            return None
        request_id = message["id"]
        if type(request_id) not in (int, str):
            return error(None, -32600, "Invalid request")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return error(request_id, -32602, "Invalid parameters")

        if method == "initialize":
            info = params.get("clientInfo")
            if (not isinstance(params.get("protocolVersion"), str)
                    or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(info, dict)
                    or not all(isinstance(info.get(k), str) for k in ("name", "version"))):
                return error(request_id, -32602, "Invalid initialization parameters")
            result = {"protocolVersion": VERSION, "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "UsageLimits", "version": __version__}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            if params.keys() - {"_meta"}:
                return error(request_id, -32602, "Invalid list parameters")
            result = {"tools": [tool.describe() for tool in self.tools.values()]}
        elif method == "tools/call":
            name = params.get("name")
            tool = self.tools.get(name) if isinstance(name, str) else None
            args = params.get("arguments", {})
            if (not tool or not isinstance(args, dict)
                    or params.keys() - {"name", "arguments", "_meta"}):
                return error(request_id, -32602, "Invalid tool or arguments")
            if tool.date_range:
                if set(args) != {"start_date", "end_date"}:
                    return error(request_id, -32602, "Expected start_date and end_date")
                try:
                    parse_range(args["start_date"], args["end_date"])
                except (TypeError, ValueError):
                    return error(request_id, -32602, "Invalid UTC date range")
            elif args:
                return error(request_id, -32602, "Tool takes no arguments")
            value = tool.read(**args)
            result = {
                "content": [{"type": "text", "text": json.dumps(value, allow_nan=False)}],
                "structuredContent": value,
                "isError": False,
            }
        else:
            return error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
