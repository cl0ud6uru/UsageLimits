"""Server-side OpenAI organization completion usage and cost reports."""

import http.client
import json
import os
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException, localcontext
from urllib.parse import urlencode

from .auth import read_private_file


_DAY = 86400
_EPOCH = date(1970, 1, 1)
_HOST = "api.openai.com"
_USAGE = "/v1/organization/usage/completions"
_COSTS = "/v1/organization/costs"
_COUNTERS = ("input_tokens", "output_tokens", "num_model_requests")
_MAX_COUNTER = 2**53 - 1   # JSON integers exactly representable in browsers.
_MAX_BODY = 256 * 1024
_MAX_PAGES = 8
_PAGE_SIZE = 7
_TIMEOUT = 4
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


def parse_range(start_date: str, end_date: str) -> tuple[int, int]:
    """Convert a 1–31 day, end-exclusive UTC date range to Unix seconds."""
    days = []
    for raw in (start_date, end_date):
        if not isinstance(raw, str) or len(raw) != 10:
            raise ValueError("invalid date range")
        day = date.fromisoformat(raw)
        if day.isoformat() != raw or day < _EPOCH:
            raise ValueError("invalid date range")
        days.append((day - _EPOCH).days)
    start, end = days
    if not 1 <= end - start <= 31:
        raise ValueError("invalid date range")
    return start * _DAY, end * _DAY


class _Unavailable(Exception):
    """Only fixed public reason codes belong in this exception."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("invalid JSON number")


def _fetch_page(path, params, headers):
    try:
        with closing(http.client.HTTPSConnection(_HOST, timeout=_TIMEOUT)) as connection:
            connection.set_debuglevel(0)
            connection.request("GET", path + "?" + urlencode(params, doseq=True), headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    reasons = {401: "authentication_failed", 403: "access_denied", 429: "rate_limited"}
                    raise _Unavailable(reasons.get(response.status, "upstream_unavailable"))
                body = response.read(_MAX_BODY + 1)
    except (OSError, http.client.HTTPException):
        raise _Unavailable("upstream_unavailable") from None
    if len(body) > _MAX_BODY:
        raise _Unavailable("invalid_response")
    return json.loads(body.decode("utf-8"), parse_float=Decimal, parse_constant=_invalid_constant,
                      object_pairs_hook=_unique_object)


def _add_cost(totals, row):
    amount = row.get("amount")
    if not isinstance(amount, dict):
        raise ValueError("missing cost")
    currency, value = amount.get("currency"), amount.get("value")
    if not isinstance(currency, str) or not re.fullmatch(r"[a-z]{3}", currency):
        raise ValueError("invalid currency")
    if type(value) not in (int, Decimal):
        raise ValueError("invalid cost")
    value = Decimal(value)
    # Bound fixed-point output and reject unsupported precision before summing.
    if not value.is_finite() or value.adjusted() >= 30 or value.as_tuple().exponent < -30:
        raise ValueError("invalid cost")
    totals[currency] = totals.get(currency, 0) + value


def _add_usage(totals, row):
    for field in _COUNTERS:
        value = row.get(field)
        if type(value) is not int or not 0 <= value <= _MAX_COUNTER - totals[field]:
            raise ValueError("invalid usage count")
        totals[field] += value


@dataclass(frozen=True, repr=False)
class OrganizationSource:
    key_file: str
    org_id: str
    project_ids: tuple[str, ...]
    allow_org_wide: str

    @classmethod
    def from_env(cls):
        get = os.environ.get
        projects = get("USAGELIMITS_OPENAI_PROJECT_IDS", "")
        return cls(
            get("USAGELIMITS_OPENAI_ADMIN_KEY_FILE", ""),
            get("USAGELIMITS_OPENAI_ORG_ID", ""),
            tuple(item.strip() for item in projects.split(",")) if projects else (),
            get("USAGELIMITS_OPENAI_ALLOW_ORG_WIDE", "0"),
        )

    def _headers(self):
        if not self.key_file or not self.org_id or (not self.project_ids and self.allow_org_wide == "0"):
            raise _Unavailable("not_configured")
        if (not _ID.fullmatch(self.org_id) or self.allow_org_wide not in ("0", "1")
                or (self.project_ids and self.allow_org_wide == "1")
                or len(self.project_ids) > 32 or any(not _ID.fullmatch(p) for p in self.project_ids)):
            raise _Unavailable("invalid_configuration")
        try:
            key = read_private_file(self.key_file, 4096).rstrip(b"\r\n").decode("ascii")
            if not re.fullmatch(r"[!-~]+", key):
                raise ValueError("invalid credential")
        except (ValueError, OSError):
            raise _Unavailable("credential_unavailable") from None
        return {"Authorization": "Bearer " + key, "OpenAI-Organization": self.org_id,
                "Accept": "application/json"}

    def _rows(self, path, start, end):
        headers = self._headers()
        params = {"start_time": start, "end_time": end, "bucket_width": "1d", "limit": _PAGE_SIZE}
        if self.project_ids:
            params.update(project_ids=self.project_ids, group_by="project_id")
        expected_type = ("organization.costs.result" if path == _COSTS
                         else "organization.usage.completions.result")
        seen_days = set()
        seen_cursors = set()
        for _ in range(_MAX_PAGES):
            page = _fetch_page(path, params, headers)
            if not isinstance(page, dict) or page.get("object") != "page":
                raise ValueError("invalid page")
            buckets = page.get("data")
            if not isinstance(buckets, list) or len(buckets) > _PAGE_SIZE:
                raise ValueError("invalid buckets")
            for bucket in buckets:
                if not isinstance(bucket, dict) or bucket.get("object") != "bucket":
                    raise ValueError("invalid bucket")
                begin, finish = bucket.get("start_time"), bucket.get("end_time")
                if (type(begin) is not int or type(finish) is not int or begin % _DAY != 0
                        or not start <= begin < finish <= min(begin + _DAY, end) or begin in seen_days):
                    raise ValueError("invalid bucket range")
                seen_days.add(begin)
                results = bucket.get("results")
                if not isinstance(results, list):
                    raise ValueError("invalid results")
                for row in results:
                    if not isinstance(row, dict) or row.get("object") != expected_type:
                        raise ValueError("invalid result type")
                    if self.project_ids and row.get("project_id") not in self.project_ids:
                        raise ValueError("unexpected project scope")
                    yield row
            more = page.get("has_more")
            if type(more) is not bool or "next_page" not in page:
                raise ValueError("invalid pagination")
            cursor = page["next_page"]
            if not more and cursor is None:
                return
            if (not more or not isinstance(cursor, str) or not 1 <= len(cursor) <= 2048
                    or cursor in seen_cursors):
                raise ValueError("invalid pagination")
            seen_cursors.add(cursor)
            params["page"] = cursor
        raise _Unavailable("pagination_limit")

    def _report(self, path, start_date, end_date):
        try:
            start, end = parse_range(start_date, end_date)
        except ValueError:
            return {"status": "unavailable", "reason": "invalid_range"}
        try:
            if path == _COSTS:
                totals = {}
                # 60 digits per input plus headroom for all rows in the byte limit.
                with localcontext() as context:
                    context.prec = 80
                    for row in self._rows(path, start, end):
                        _add_cost(totals, row)
                totals = {currency: format(value, "f") for currency, value in sorted(totals.items())}
            else:
                totals = dict.fromkeys(_COUNTERS, 0)
                for row in self._rows(path, start, end):
                    _add_usage(totals, row)
        except _Unavailable as exc:
            return {"status": "unavailable", "reason": exc.args[0]}
        except (ValueError, DecimalException, RecursionError):
            return {"status": "unavailable", "reason": "invalid_response"}
        return {"status": "available", "start_date": start_date, "end_date": end_date, "totals": totals}

    def completions(self, start_date: str, end_date: str) -> dict:
        return self._report(_USAGE, start_date, end_date)

    def costs(self, start_date: str, end_date: str) -> dict:
        return self._report(_COSTS, start_date, end_date)
