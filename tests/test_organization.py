import io
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from usagelimits import organization


START = "2025-01-01"
END = "2025-01-03"
DAY = 86400
FIRST = 1735689600
ENV = {
    "USAGELIMITS_OPENAI_ADMIN_KEY_FILE": "/synthetic/private-file",
    "USAGELIMITS_OPENAI_ORG_ID": "org-fixture",
    "USAGELIMITS_OPENAI_PROJECT_IDS": "proj_a, proj_b",
}


def usage(project="proj_a"):
    return {"object": "organization.usage.completions.result", "input_tokens": 9,
            "output_tokens": 4, "num_model_requests": 2, "project_id": project,
            "api_key_id": "private-row-data"}


def cost(currency="usd", value=0.01, project="proj_a"):
    return {"object": "organization.costs.result", "amount": {"currency": currency, "value": value},
            "project_id": project, "line_item": "private-row-data"}


def page(rows=(), begin=FIRST, cursor=None):
    return {"object": "page", "has_more": cursor is not None, "next_page": cursor, "data": [
        {"object": "bucket", "start_time": begin, "end_time": begin + DAY, "results": list(rows)}
    ]}


class Response(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status


class OrganizationTests(unittest.TestCase):
    def setUp(self):
        self.env = ENV.copy()
        self.enter_patch(patch.object(organization.os, "environ", self.env))
        self.read = self.enter_patch(patch.object(
            organization, "read_private_file", return_value=b"synthetic-report-token\n"))
        self.https = self.enter_patch(patch.object(organization.http.client, "HTTPSConnection"))
        self.conn = self.https.return_value

    def enter_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def source(self):
        return organization.OrganizationSource.from_env()

    def assert_unavailable(self, result, reason):
        self.assertEqual(result, {"status": "unavailable", "reason": reason})

    def test_usage_pages_retain_server_scope_and_exact_bounds(self):
        pages = [page([usage()], cursor="opaque+&cursor"),
                 page([usage("proj_b")], begin=FIRST + DAY)]
        self.conn.getresponse.side_effect = [Response(p) for p in pages]
        self.assertEqual(self.source().completions(START, END), {
            "status": "available", "start_date": START, "end_date": END,
            "totals": {"input_tokens": 18, "output_tokens": 8, "num_model_requests": 4},
        })
        self.read.assert_called_once_with("/synthetic/private-file", 4096)
        self.assertEqual(self.https.call_count, 2)
        for i, (call, constructor) in enumerate(zip(self.conn.request.call_args_list, self.https.call_args_list)):
            self.assertEqual(constructor.args, ("api.openai.com",))
            self.assertTrue(0 < constructor.kwargs["timeout"] <= 10)
            method, relative_path = call.args
            parts = urlsplit(relative_path)
            self.assertEqual((method, parts.netloc, parts.path),
                             ("GET", "", "/v1/organization/usage/completions"))
            expected = {"start_time": [str(FIRST)], "end_time": [str(FIRST + 2 * DAY)],
                        "bucket_width": ["1d"], "limit": ["7"], "group_by": ["project_id"],
                        "project_ids": ["proj_a", "proj_b"]}
            if i:
                expected["page"] = ["opaque+&cursor"]
            self.assertEqual(parse_qs(parts.query), expected)
            self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer synthetic-report-token",
                             "OpenAI-Organization": "org-fixture", "Accept": "application/json"})

    def test_exact_cost_totals_and_separate_endpoint(self):
        rows = [cost("usd", .1), cost("usd", .2), cost("usd", -.01), cost("eur", 2)]
        self.conn.getresponse.return_value = Response(page(rows))
        self.assertEqual(self.source().costs(START, END), {
            "status": "available", "start_date": START, "end_date": END,
            "totals": {"eur": "2", "usd": "0.29"},
        })
        self.assertEqual(urlsplit(self.conn.request.call_args.args[1]).path, "/v1/organization/costs")

    def test_no_credentials_or_network_on_bad_range(self):
        for start, end in [(END, START), (END, END), (START, "2025-02-02"), (None, END),
                           ("1969-12-31", "1970-01-01"), ("2025-02-29", "2025-03-01"),
                           ("20250101", END), ("2025-W01-3", END), (START, "2025-01-03Z")]:
            with self.subTest(start=start, end=end):
                self.assert_unavailable(self.source().costs(start, end), "invalid_range")
        self.assertEqual(organization.parse_range(START, "2025-02-01"), (FIRST, FIRST + 31 * DAY))
        self.read.assert_not_called()
        self.https.assert_not_called()

    def test_implicit_credentials_and_implicit_org_scope_are_never_used(self):
        for missing in ENV:
            with self.subTest(missing=missing):
                self.env.clear()
                self.env.update(ENV)
                del self.env[missing]
                self.env["OPENAI_API_KEY"] = "unrelated-fixture"
                self.assert_unavailable(self.source().completions(START, END), "not_configured")
        self.read.assert_not_called()
        self.https.assert_not_called()

    def test_bad_scope_rejected_before_read(self):
        for key, value in [("USAGELIMITS_OPENAI_ALLOW_ORG_WIDE", "true"),
                           ("USAGELIMITS_OPENAI_ALLOW_ORG_WIDE", "1"),
                           ("USAGELIMITS_OPENAI_ORG_ID", "org\nwrong"),
                           ("USAGELIMITS_OPENAI_PROJECT_IDS", "proj_a,"),
                           ("USAGELIMITS_OPENAI_PROJECT_IDS", "*")]:
            with self.subTest(key=key, value=value):
                self.env.clear()
                self.env.update(ENV)
                self.env[key] = value
                self.assert_unavailable(self.source().completions(START, END), "invalid_configuration")
        self.read.assert_not_called()
        self.https.assert_not_called()

    def test_org_wide_scope_requires_exact_opt_in(self):
        del self.env["USAGELIMITS_OPENAI_PROJECT_IDS"]
        self.env["USAGELIMITS_OPENAI_ALLOW_ORG_WIDE"] = "1"
        self.conn.getresponse.return_value = Response(page([usage(None)]))
        self.assertEqual(self.source().completions(START, END)["totals"]["input_tokens"], 9)
        query = parse_qs(urlsplit(self.conn.request.call_args.args[1]).query)
        self.assertNotIn("project_ids", query)
        self.assertNotIn("group_by", query)

    def test_costs_and_usage_refuse_unverifiable_scoped_rows(self):
        for method, row in [("costs", cost(project=None)), ("completions", usage("unrelated"))]:
            with self.subTest(method=method):
                self.conn.getresponse.return_value = Response(page([row]))
                self.assert_unavailable(getattr(self.source(), method)(START, END), "invalid_response")

    def test_private_file_failure_and_malformed_key(self):
        for content in (b"", b"x\ny", b" \x80"):
            self.read.return_value = content
            self.assert_unavailable(self.source().costs(START, END), "credential_unavailable")
        self.read.side_effect = ValueError("private path detail")
        self.assert_unavailable(self.source().costs(START, END), "credential_unavailable")
        self.https.assert_not_called()

    def test_http_errors_including_redirects_are_sanitized(self):
        for status, reason in [(401, "authentication_failed"), (403, "access_denied"),
                               (429, "rate_limited"), (500, "upstream_unavailable"),
                               (302, "upstream_unavailable")]:
            with self.subTest(status=status):
                self.conn.getresponse.return_value = Response(b"private upstream message", status)
                self.assert_unavailable(self.source().completions(START, END), reason)
        self.assertEqual(self.conn.request.call_count, 5)
        self.conn.request.side_effect = TimeoutError("sensitive request details")
        self.assert_unavailable(self.source().costs(START, END), "upstream_unavailable")

    def test_second_page_failure_discards_first_page(self):
        self.conn.getresponse.side_effect = [Response(page([usage()], cursor="page_2")),
                                             Response(b"private upstream error", 403)]
        self.assert_unavailable(self.source().completions(START, END), "access_denied")

    def test_cursor_loop_and_page_cap(self):
        repeated = dict(page(cursor="same"), data=[])
        self.conn.getresponse.side_effect = [Response(repeated), Response(repeated)]
        self.assert_unavailable(self.source().costs(START, END), "invalid_response")
        self.conn.getresponse.side_effect = [Response(dict(page(cursor=str(i)), data=[]))
                                             for i in range(organization._MAX_PAGES)]
        self.assert_unavailable(self.source().costs(START, END), "pagination_limit")

    def test_schema_and_body_limits(self):
        for bad in [b"x" * (organization._MAX_BODY + 1), b"not JSON", b'{"object":0,"object":"page"}',
                    [], {}, dict(page(), has_more=1), dict(page(), next_page="unused"),
                    dict(page(), has_more=True), page(begin=FIRST-DAY), page(begin=FIRST+2*DAY),
                    dict(page(), data=page()["data"] * 2), page([usage()]),
                    page([cost("USD")]), page([cost("usd", True)]),
                    page([cost("usd", None)]), page([cost("usd", "0.3")]),
                    page([cost("usd", 1e40)]), page([cost("usd", 1e-40)]),
                    page([cost("usd", float("nan"))])]:
            with self.subTest(kind=type(bad).__name__):
                self.conn.getresponse.return_value = Response(bad)
                self.assert_unavailable(self.source().costs(START, END), "invalid_response")
        for value in (True, -1, None, "3", 2**53, 0.5):
            self.conn.getresponse.return_value = Response(page([dict(usage(), input_tokens=value)]))
            self.assert_unavailable(self.source().completions(START, END), "invalid_response")

    def test_empty_success_is_distinct_from_failure(self):
        self.conn.getresponse.side_effect = [Response(page()), Response(dict(page(), data=[]))]
        self.assertEqual(self.source().costs(START, END)["totals"], {})
        self.assertEqual(self.source().completions(START, END)["totals"], {
            "input_tokens": 0, "output_tokens": 0, "num_model_requests": 0})
