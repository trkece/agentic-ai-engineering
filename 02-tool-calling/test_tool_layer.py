"""Model-free tests: run with python -m unittest discover -s 02-tool-calling -v."""
import unittest
import tool_layer as t

ALICE = t.Principal("alice", frozenset({"C-1001"}),
                    frozenset({"customer:read", "transactions:read",
                               "orders:read", "refund:request"}))
READ_ONLY = t.Principal("bob", frozenset({"C-1001"}),
                        frozenset({"customer:read", "transactions:read", "orders:read"}))
REFUND = {"customer_id": "C-1001", "transaction_id": "TX-9002",
          "reason": "Duplicate charge"}


class ToolLayerTests(unittest.TestCase):
    def setUp(self):
        t.REFUND_REQUESTS.clear()
        t.AUDIT_LOG.clear()

    def call_tool(self, name, args, principal=ALICE):
        return t.execute_tool(name, args, principal, backoff_s=0)

    def test_unknown_tool_is_rejected(self):
        self.assertFalse(self.call_tool("delete_customer", {}).get("ok"))

    def test_missing_and_extra_arguments_are_rejected(self):
        self.assertFalse(self.call_tool("get_customer_details", {}).get("ok"))
        self.assertFalse(self.call_tool("get_customer_details",
                                        {"customer_id": "C-1001", "extra": "x"}).get("ok"))

    def test_identifier_format_is_validated(self):
        out = self.call_tool("get_customer_details", {"customer_id": "1001; DROP"})
        self.assertFalse(out["ok"])
        self.assertIn("invalid format", out["error"])

    def test_reason_length_is_bounded(self):
        out = self.call_tool("request_refund_review", {**REFUND, "reason": "x" * 301})
        self.assertFalse(out["ok"])
        self.assertIn("exceeds 300", out["error"])

    def test_record_level_authorization_is_enforced(self):
        out = self.call_tool("get_customer_details", {"customer_id": "C-1002"})
        self.assertFalse(out["ok"])
        self.assertIn("Not authorized", out["error"])

    def test_missing_scope_blocks_write(self):
        out = self.call_tool("request_refund_review", REFUND, READ_ONLY)
        self.assertFalse(out["ok"])
        self.assertEqual(t.REFUND_REQUESTS, {})

    def test_write_is_idempotent(self):
        first = self.call_tool("request_refund_review", REFUND)
        second = self.call_tool("request_refund_review", REFUND)
        self.assertEqual(first["result"]["status"], "PENDING_HUMAN_APPROVAL")
        self.assertTrue(second["result"]["duplicate"])
        self.assertEqual(len(t.REFUND_REQUESTS), 1)

    def test_unknown_transaction_does_not_create_request(self):
        args = {**REFUND, "transaction_id": "TX-9999"}
        out = self.call_tool("request_refund_review", args)
        self.assertFalse(out["result"]["created"])
        self.assertEqual(len(t.REFUND_REQUESTS), 0)

    def test_human_approval_is_not_exposed_as_a_model_tool(self):
        self.assertNotIn("review_refund_request", t.TOOLS)
        created = self.call_tool("request_refund_review", REFUND)
        request_id = created["result"]["request_id"]
        approved = t.review_refund_request(request_id, "supervisor-1", "APPROVED")
        self.assertTrue(approved["ok"])
        self.assertEqual(approved["request"]["status"], "APPROVED")
        self.assertEqual(t.AUDIT_LOG[-1]["event"], "human_review")

    def test_request_cannot_be_approved_twice(self):
        created = self.call_tool("request_refund_review", REFUND)
        request_id = created["result"]["request_id"]
        t.review_refund_request(request_id, "supervisor-1", "REJECTED")
        again = t.review_refund_request(request_id, "supervisor-2", "APPROVED")
        self.assertFalse(again["ok"])

    def test_every_tool_attempt_is_audited(self):
        self.call_tool("get_customer_details", {"customer_id": "C-1001"})
        self.call_tool("get_customer_details", {"customer_id": "C-1002"})
        self.assertEqual([entry["ok"] for entry in t.AUDIT_LOG], [True, False])

    def test_tool_schemas_come_from_registry(self):
        names = {item["function"]["name"] for item in t.tool_schemas()}
        self.assertEqual(names, set(t.TOOLS))


if __name__ == "__main__":
    unittest.main()
