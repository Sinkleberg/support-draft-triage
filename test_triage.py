"""Behavioral checks for the portable inbox queue and report."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
import unittest

import triage


HERE = Path(__file__).resolve().parent
INPUT = HERE / "data" / "tickets.jsonl"
EXPECTED_DRAFTS = {"SUP-101", "SUP-103", "SUP-106", "SUP-110"}
EXPECTED_REVIEWS = {
    "SUP-102": "Refund, reimbursement or duplicate payment request.",
    "SUP-104": "Payment dispute or unauthorized charge.",
    "SUP-105": "Request falls outside the exact routine policy.",
    "SUP-107": "Order or address change requires an authorized reviewer.",
    "SUP-108": "Refund, reimbursement or duplicate payment request.",
    "SUP-109": "Request falls outside the exact routine policy.",
    "SUP-111": "Request falls outside the exact routine policy.",
    "SUP-112": "Same ticket ID has different message content or metadata.",
}


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(TemporaryDirectory(dir=HERE)))
        self.database = self.scratch / "queue.sqlite3"
        self.samples = [json.loads(line) for line in INPUT.read_text(encoding="utf-8").splitlines()]

    def export(self, messages, name="edited.jsonl"):
        path = self.scratch / name
        path.write_text("\n".join(map(json.dumps, messages)) + "\n", encoding="utf-8")
        return path

    def rows(self, db, sql):
        return [tuple(row) for row in db.execute(sql)]

    def test_fixture_routes_each_ticket_and_matches_counts(self):
        with closing(triage.connect(self.database)) as db:
            self.assertEqual({"created": 12, "duplicates": 1, "conflicts": 1}, triage.ingest(db, INPUT))
            pending = self.rows(db, "SELECT ticket_id, draft FROM tickets WHERE status = 'Draft pending'")
            self.assertEqual(EXPECTED_DRAFTS, {ticket_id for ticket_id, _ in pending})
            self.assertTrue(all(draft for _, draft in pending))
            reviews = self.rows(db, "SELECT ticket_id, reason, draft FROM tickets WHERE status = 'Human review'")
            self.assertEqual(EXPECTED_REVIEWS, {ticket_id: reason for ticket_id, reason, _ in reviews})
            self.assertTrue(all(draft is None for _, _, draft in reviews))
            counts = self.rows(db, "SELECT category, COUNT(*) FROM tickets GROUP BY category ORDER BY category")
            self.assertEqual([("Returns & payments", 4), ("Shipping", 4), ("Store help", 4)], counts)
            self.assertEqual([(14, 12, 1, 1)], self.rows(db, "SELECT received, created, duplicates, conflicts FROM receipts"))

    def test_policy_blocks_unknown_hint_and_mixed_or_near_match(self):
        cases = [
            ("Email", "Tracking link", "Where can I find my tracking link?", "Unknown or missing queue hint."),
            ("Store help", "Tracking link", "Where can I find my tracking link?", "Request falls outside the exact routine policy."),
            ("Shipping", "Tracking link", "Where can I find my tracking link? Also change my size.", "Request falls outside the exact routine policy."),
            ("Shipping", "Tracking link", "Can you send me the link?", "Request falls outside the exact routine policy."),
            ("Shipping", "Tracking link", "Where can I find my tracking link? I was charged twice.", "Refund, reimbursement or duplicate payment request."),
        ]
        for category, subject, body, expected in cases:
            with self.subTest(category=category, body=body):
                choice = triage.decide({"queue_hint": category, "subject": subject, "body": body})
                self.assertEqual(("Human review", expected, None), (choice.status, choice.reason, choice.draft))
        normal = triage.decide({"queue_hint": "Shipping", "subject": "TRACKING LINK", "body": "  Where can I  find my tracking link?  "})
        self.assertEqual("Draft pending", normal.status)

    def test_exact_batch_replay_does_not_change_state_after_reopen(self):
        with closing(triage.connect(self.database)) as db:
            triage.ingest(db, INPUT)
            earlier = triage.render(db)
        reformatted = self.export([dict(reversed(tuple(row.items()))) for row in self.samples])
        with closing(triage.connect(self.database)) as db:
            before_rows = self.rows(db, "SELECT * FROM history ORDER BY variant_id")
            self.assertIsNone(triage.ingest(db, reformatted))
            self.assertEqual(earlier, triage.render(db))
            self.assertEqual(before_rows, self.rows(db, "SELECT * FROM history ORDER BY variant_id"))
            self.assertEqual(13, len(before_rows))
            self.assertEqual([(1,)], self.rows(db, "SELECT COUNT(*) FROM receipts"))

    def test_conflict_clears_draft_and_original_replay_cannot_restore_it(self):
        original = self.samples[11]
        conflict = self.samples[-1]
        with closing(triage.connect(self.database)) as db:
            triage.ingest(db, self.export([original]))
            self.assertEqual([("Draft pending",)], self.rows(db, "SELECT status FROM tickets"))
            self.assertEqual({"created": 0, "duplicates": 1, "conflicts": 1}, triage.ingest(db, self.export([conflict, original])))
            self.assertEqual([("Human review", None)], self.rows(db, "SELECT status, draft FROM tickets"))
            self.assertEqual(
                [("Draft pending",), ("Human review",)], self.rows(db, "SELECT status FROM history ORDER BY variant_id")
            )
            report = triage.render(db)
            self.assertNotIn("You can look for the tracking link", report)
            self.assertIn("I was charged twice", report)

    def test_bad_source_rejects_duplicate_json_key_without_altering_state(self):
        invalid = self.scratch / "malformed.jsonl"
        invalid.write_text(
            json.dumps(self.samples[0]) + "\n" + json.dumps(self.samples[1])[:-1] + ', "body": "rewritten"}\n',
            encoding="utf-8",
        )
        with closing(triage.connect(self.database)) as db:
            triage.ingest(db, INPUT)
            prior = triage.render(db)
            with self.assertRaisesRegex(ValueError, "Export line 2: Repeated JSON field: body"):
                triage.ingest(db, invalid)
            self.assertEqual(prior, triage.render(db))

    def test_abrupt_process_exit_before_commit_then_restart(self):
        baseline = self.export([self.samples[0]], "baseline.jsonl")
        mixed_batch = self.export([self.samples[1], self.samples[2]], "mixed.jsonl")
        with closing(triage.connect(self.database)) as db:
            triage.ingest(db, baseline)
            prior_report = triage.render(db)

        run = subprocess.run(
            [sys.executable, "-B", "-c", """
import os
from pathlib import Path
import sys
import triage
original = triage.apply_ticket
def interrupt(db, ticket):
    original(db, ticket)
    os._exit(84)
triage.apply_ticket = interrupt
with triage.connect(Path(sys.argv[1])) as db:
    triage.ingest(db, Path(sys.argv[2]))
""", str(self.database), str(mixed_batch)],
            cwd=HERE, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(84, run.returncode, run.stderr)
        with closing(triage.connect(self.database)) as db:
            self.assertEqual(prior_report, triage.render(db))
            self.assertEqual({"created": 2, "duplicates": 0, "conflicts": 0}, triage.ingest(db, mixed_batch))
            self.assertIsNone(triage.ingest(db, mixed_batch))
            self.assertEqual([(3,)], self.rows(db, "SELECT COUNT(*) FROM tickets"))

    def test_report_escapes_html_and_has_no_active_content(self):
        with closing(triage.connect(self.database)) as db:
            triage.ingest(db, INPUT)
            report = triage.render(db)
        self.assertIn('&lt;em&gt;Happy birthday&lt;/em&gt; &amp; &quot;rush&quot;', report)
        for pattern in ("<em>Happy birthday</em>", "<script", "<form", " src=", "mailto:"):
            self.assertNotIn(pattern, report)
        self.assertIn("default-src 'none'", report)
        self.assertEqual(12, report.count('<details id="SUP-'))

    def test_cli_completes_with_network_and_process_launch_forbidden(self):
        output = self.scratch / "preview.html"
        run = subprocess.run(
            [sys.executable, "-B", "-c", """
import sys
def deny_transport(event, args):
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.startfile", "os.system", "os.spawn"}:
        raise AssertionError(f"Outbound or external process attempt: {event}")
sys.addaudithook(deny_transport)
import triage
triage.main()
""", "--database", str(self.database), "--output", str(output)],
            cwd=HERE, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertIn("Messages sent: 0.", run.stdout)
        self.assertIn("<dt>Messages sent</dt><dd>0</dd>", output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
