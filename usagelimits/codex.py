"""Typed projections and client for the optional local Codex usage helper."""

import datetime
import json
import os
import socket
import time


# The helper accepts a single fixed command per half-closed Unix connection.
COMMANDS = {"allowance": b"allowance\n", "activity": b"activity\n", "banked_resets": b"banked_resets\n"}
MAX_BYTES = 1024 * 1024
CLIENT_SECONDS = 10.0
MAX_INTEGER = 2**53 - 1  # Exact integer range in JavaScript clients.
SUMMARY_FIELDS = {
    "lifetimeTokens": "lifetime_tokens",
    "peakDailyTokens": "peak_daily_tokens",
    "longestRunningTurnSec": "longest_running_turn_seconds",
    "currentStreakDays": "current_streak_days",
    "longestStreakDays": "longest_streak_days",
}

REASONS = frozenset({
    "not_configured", "helper_unavailable", "provider_unavailable", "timeout",
    "unsupported_method", "provider_error", "invalid_response", "no_data",
    "interaction_required", "invalid_request", "invalid_configuration",
})


class ReadFailure(Exception):
    def __init__(self, reason):
        self.reason = reason if reason in REASONS else "invalid_response"
        super().__init__(self.reason)


def unavailable(reason):
    return {"status": "unavailable", "reason": reason}


def time_left(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def read_socket(stream, limit, deadline):
    data = bytearray()
    while len(data) <= limit:
        stream.settimeout(time_left(deadline))
        chunk = stream.recv(min(8192, limit + 1 - len(data)))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
    raise ReadFailure("invalid_response")


def _object(value):
    if not isinstance(value, dict):
        raise ReadFailure("invalid_response")
    return value


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ReadFailure("invalid_response")
        obj[key] = value
    return obj


def _invalid_number(_):
    raise ReadFailure("invalid_response")


def parse_message(data):
    return _object(json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_number))


def _integer(value, minimum=0, maximum=MAX_INTEGER, optional=False):
    if value is None and optional:
        return None
    if type(value) is not int or not minimum <= value <= maximum:
        raise ReadFailure("invalid_response")
    return value


def _windows(rows):
    if not isinstance(rows, list) or len(rows) > 2:
        raise ReadFailure("invalid_response")
    windows = []
    seen = set()
    for row in rows:
        row = _object(row)
        name = row.get("name")
        if name not in ("primary", "secondary") or name in seen:
            raise ReadFailure("invalid_response")
        seen.add(name)
        used = row.get("used_percent")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            raise ReadFailure("invalid_response")
        windows.append({
            "name": name,
            "used_percent": used,
            "remaining_percent": 100 - used,
            "window_minutes": _integer(row.get("window_minutes"), minimum=1, optional=True),
            "resets_at": _integer(row.get("resets_at"), maximum=253402300799, optional=True),
        })
    if not windows:
        raise ReadFailure("no_data")
    return {"status": "available", "windows": windows}


def _reset_report(count, rows):
    """Validate public fields at both boundaries; never infer the count from rows."""
    count = _integer(count)
    if rows is None:
        return {"status": "available", "available_count": count, "details_status": "not_provided", "resets": None}
    if not isinstance(rows, list) or len(rows) > count:
        raise ReadFailure("invalid_response")
    resets = []
    for row in rows:
        row = _object(row)
        granted = _integer(row.get("granted_at"), maximum=253402300799)
        expires = _integer(row.get("expires_at"), minimum=granted, maximum=253402300799, optional=True)
        resets.append({"granted_at": granted, "expires_at": expires})
    resets.sort(key=lambda r: (r["expires_at"] is None, r["expires_at"] or 0, r["granted_at"]))
    return {"status": "available", "available_count": count,
            "details_status": "complete" if len(resets) == count else "partial", "resets": resets}


def _project_banked_resets(summary):
    if summary is None:
        raise ReadFailure("no_data")
    summary = _object(summary)
    credits = summary.get("credits")
    if credits is None:
        return _reset_report(summary.get("availableCount"), None)
    if not isinstance(credits, list):
        raise ReadFailure("invalid_response")
    seen = set()
    rows = []
    for credit in credits:
        credit = _object(credit)
        status = credit.get("status")
        if status in ("redeeming", "redeemed", "unknown"):
            continue
        identity = credit.get("id")
        if status != "available" or not isinstance(identity, str) or not identity or identity in seen:
            raise ReadFailure("invalid_response")
        seen.add(identity)  # Used only for validation; never sent across the socket.
        rows.append({"granted_at": credit.get("grantedAt"), "expires_at": credit.get("expiresAt")})
    return _reset_report(summary.get("availableCount"), rows)


def _activity(summary, buckets):
    summary = {} if summary is None else _object(summary)
    values = {key: _integer(summary.get(key), optional=True) for key in SUMMARY_FIELDS.values()}
    daily = None
    if buckets is not None:
        if not isinstance(buckets, list):
            raise ReadFailure("invalid_response")
        daily = []
        for row in buckets:
            row = _object(row)
            start = row.get("start_date")
            if type(start) is not str or len(start) != 10:
                raise ReadFailure("invalid_response")
            try:
                canonical = datetime.date.fromisoformat(start).isoformat()
            except ValueError:
                raise ReadFailure("invalid_response") from None
            if start != canonical:
                raise ReadFailure("invalid_response")
            daily.append({"start_date": canonical, "tokens": _integer(row.get("tokens"))})
    if not daily and all(value is None for value in values.values()):
        raise ReadFailure("no_data")
    return {"status": "available", "scope": "chatgpt_account", "summary": values, "daily_usage": daily}


def project_read(operation, result):
    """Build the public response on the host, before anything crosses its socket."""
    result = _object(result)
    if operation == "banked_resets":
        return _project_banked_resets(result.get("rateLimitResetCredits"))
    if operation == "allowance":
        meters = result.get("rateLimitsByLimitId")
        if meters is not None:
            meters = _object(meters)
        if meters and "codex" in meters:
            meter = _object(meters["codex"])
        else:
            legacy = result.get("rateLimits")
            if legacy is None:
                raise ReadFailure("no_data")
            meter = _object(legacy)
            if meters and meter.get("limitId") != "codex":
                raise ReadFailure("no_data")
        if meter.get("limitId") not in (None, "codex"):
            raise ReadFailure("no_data")
        windows = []
        for name in ("primary", "secondary"):
            if meter.get(name) is not None:
                row = _object(meter[name])
                windows.append({
                    "name": name, "used_percent": row.get("usedPercent"),
                    "window_minutes": row.get("windowDurationMins"), "resets_at": row.get("resetsAt"),
                })
        return _windows(windows)
    if operation != "activity":
        raise ReadFailure("invalid_request")
    summary = result.get("summary")
    if summary is not None:
        summary = _object(summary)
        summary = {target: summary.get(key) for key, target in SUMMARY_FIELDS.items()}
    buckets = result.get("dailyUsageBuckets")
    if buckets is not None:
        if not isinstance(buckets, list):
            raise ReadFailure("invalid_response")
        buckets = [
            {"start_date": _object(row).get("startDate"), "tokens": row.get("tokens")}
            for row in buckets
        ]
    return _activity(summary, buckets)


class CodexSource:
    def __init__(self, socket_path: str | None):
        self.socket_path = socket_path

    def allowance(self):
        return self._read("allowance")

    def activity(self):
        return self._read("activity")

    def banked_resets(self):
        return self._read("banked_resets")

    def _read(self, operation):
        if self.socket_path is None or self.socket_path == "":
            return unavailable("not_configured")
        if not isinstance(self.socket_path, str) or not os.path.isabs(self.socket_path) or "\0" in self.socket_path:
            return unavailable("invalid_configuration")
        try:
            deadline = time.monotonic() + CLIENT_SECONDS
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                stream.settimeout(time_left(deadline))
                stream.connect(self.socket_path)
                stream.sendall(COMMANDS[operation])
                stream.shutdown(socket.SHUT_WR)
                raw = read_socket(stream, MAX_BYTES, deadline)
            message = parse_message(raw)
            if message.get("status") == "unavailable":
                reason = message.get("reason")
                if type(reason) is str and reason in REASONS:
                    return unavailable(reason)
            if message.get("status") != "available":
                raise ReadFailure("invalid_response")
            if operation == "allowance":
                return _windows(message.get("windows"))
            if operation == "banked_resets":
                return _reset_report(message.get("available_count"), message.get("resets"))
            if message.get("scope") != "chatgpt_account":
                raise ReadFailure("invalid_response")
            return _activity(message.get("summary"), message.get("daily_usage"))
        except ReadFailure as error:
            return unavailable(error.reason)
        except TimeoutError:
            return unavailable("timeout")
        except OSError:
            return unavailable("helper_unavailable")
        except (ValueError, RecursionError):
            return unavailable("invalid_response")
