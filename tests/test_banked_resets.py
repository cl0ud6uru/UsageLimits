"""Contract for the read-only earned reset projection (synthetic data only)."""
import unittest

from usagelimits import codex


def credit(identity="synthetic-private", granted=100, expires=200, status="available"):
    return {"id": identity, "grantedAt": granted, "expiresAt": expires, "status": status,
            "resetType": "codexRateLimits", "title": "synthetic-private", "description": "synthetic-private"}


def report(summary):
    return codex.project_read("banked_resets", {"accountId": "synthetic-private", "rateLimitResetCredits": summary})


class BankedResetTests(unittest.TestCase):
    def test_only_available_sorted_by_expiry_no_identifiers_or_free_text(self):
        result = report({"availableCount": 2, "credits": [
            credit("one", expires=None), credit("two", expires=190),
            credit("three", status="redeemed"), credit("four", status="redeeming"),
            credit("five", status="unknown"),
        ]})
        self.assertEqual(result, {"status": "available", "available_count": 2, "details_status": "complete",
                                  "resets": [{"granted_at": 100, "expires_at": 190},
                                             {"granted_at": 100, "expires_at": None}]})

    def test_zero_unknown_and_provider_capped_lists_remain_distinct(self):
        for count, details, state, rows in ((0, [], "complete", []), (3, [], "partial", []),
                                            (0, None, "not_provided", None), (2, None, "not_provided", None),
                                            (4, [credit()], "partial", [{"granted_at": 100, "expires_at": 200}])):
            with self.subTest(count=count, state=state):
                result = report({"availableCount": count, "credits": details})
                self.assertEqual((result['available_count'], result['details_status'], result['resets']),
                                 (count, state, rows))
        self.assertEqual(report({"availableCount": 3})["details_status"], "not_provided")
        for raw in ({}, {"rateLimitResetCredits": None}, {"rateLimits": {"credits": {"balance": 42}}}):
            with self.assertRaisesRegex(codex.ReadFailure, "^no_data$"):
                codex.project_read("banked_resets", raw)

    def test_invalid_payloads_fail_closed(self):
        for summary in ({}, {"availableCount": True}, {"availableCount": -1}, {"availableCount": 2**53},
                        {"availableCount": 2, "credits": {}}, {"availableCount": 0, "credits": [credit()]},
                        {"availableCount": 2, "credits": [credit(), credit()]},
                        *({"availableCount": 1, "credits": [row]} for row in (
                            None, {}, credit(expires=True), credit(granted=-1), credit(expires="soon"),
                            credit(expires=50), credit(expires=253402300800), credit(identity="")))):
            with self.subTest(summary=summary), self.assertRaisesRegex(codex.ReadFailure, "^invalid_response$"):
                report(summary)
