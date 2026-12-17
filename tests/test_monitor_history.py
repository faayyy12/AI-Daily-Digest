import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from digestlib import monitor_history as monitor


class FakeSpreadsheet:
    def __init__(self):
        self.sheets = {}
        self.cells = {}
        self.fail_sent_write = False

    def worksheets(self):
        return list(self.sheets.values())

    def add_worksheet(self, title, rows, cols):
        sheet = SimpleNamespace(title=title, row_count=rows, col_count=cols)
        self.sheets[title] = sheet
        self.cells[title] = []
        return sheet

    def values_batch_get(self, ranges, params):
        assert params["valueRenderOption"] == "UNFORMATTED_VALUE"
        return {"valueRanges": [
            {"values": [row.copy() for row in self.cells[part.split("'")[1]]]}
            for part in ranges
        ]}

    def values_batch_update(self, body):
        assert body["valueInputOption"] == "RAW"
        if self.fail_sent_write and any("sent" in update["values"][0] for update in body["data"]):
            raise OSError("mock write failed")
        for change in body["data"]:
            _, title, position = change["range"].split("'")
            index = int(position[2:]) - 1
            rows = self.cells[title]
            while len(rows) <= index:
                rows.append([])
            rows[index] = change["values"][0].copy()


def audit(article_ids=("one", "two"), second=0, topic="Edge AI"):
    return {
        "topic": topic, "as_of": f"2026-12-11T08:00:{second:02d}+08:00",
        "sample_data": False, "outcome": "Complete", "errors": [],
        "counts": {
            "relevant": len(article_ids), "irrelevant": 0, "insufficient_evidence": 0,
            "classification_errors": 0, "included": len(article_ids),
        },
        "articles": [
            {"article_id": article_id, "included": True, "verdict": "relevant",
             "title": '=HYPERLINK("text")', "reason": "A launch", "evidence": "Announced a launch."}
            for article_id in article_ids
        ],
    }


class MonitorHistoryTests(unittest.TestCase):
    def setUp(self):
        self.book = FakeSpreadsheet()
        self.history = monitor.SheetHistory(self.book)

    def test_audit_identity_is_stable_and_samples_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "verdicts.json")
            data = audit()
            path.write_text(json.dumps(data), encoding="utf-8")
            first, _ = monitor._read_audit(path)
            data["as_of"] = "2026-12-11T00:00:00+00:00"
            path.write_text(json.dumps(data), encoding="utf-8")
            second, _ = monitor._read_audit(path)
            self.assertEqual(first, second)
            data["sample_data"] = True
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "live monitor"):
                monitor._read_audit(path)

    def test_history_rerun_upserts_both_tabs_with_raw_values(self):
        data = audit()
        monitor._record(self.history, "run", data)
        self.assertEqual(self.book.cells["Articles"][1][3], '=HYPERLINK("text")')
        data["articles"][0]["title"] = "Corrected headline"
        self.history = monitor.SheetHistory(self.book)
        monitor._record(self.history, "run", data)
        self.assertEqual(len(self.book.cells["Runs"]), 2)
        self.assertEqual(len(self.book.cells["Articles"]), 3)
        self.assertEqual(self.book.cells["Articles"][1][3], "Corrected headline")

    def test_send_retry_and_next_run_skip_already_sent_ids(self):
        with patch.object(monitor, "_message", side_effect=lambda _, items: ("digest", items)), \
             patch.object(monitor, "_send_message") as send:
            data = audit()
            first = monitor._record(self.history, "run-1", data)
            self.assertEqual(monitor._send(self.history, first, data), "sent 2 updates")
            reopened = monitor.SheetHistory(self.book)
            first = monitor._record(reopened, "run-1", data)
            self.assertEqual(monitor._send(reopened, first, data), "already sent")
            later = audit(("two", "three"), second=1)
            second = monitor._record(reopened, "run-2", later)
            self.assertEqual(monitor._send(reopened, second, later), "sent 1 update")
            self.assertEqual([item["article_id"] for item in send.call_args.args[1]], ["three"])
            self.assertEqual(send.call_count, 2)
            other = audit(("two",), second=2, topic="Different topic")
            third = monitor._record(reopened, "run-3", other)
            self.assertEqual(monitor._send(reopened, third, other), "sent 1 update")

    def test_send_renders_brief_from_only_the_updates_being_delivered(self):
        credentials = dict.fromkeys(("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "RECIPIENT_EMAIL"), "mock")
        with patch.dict(monitor.os.environ, credentials), patch.object(monitor, "_send_message") as send:
            prior = audit(("old",))
            prior_run = monitor._record(self.history, "prior", prior)
            self.assertEqual(monitor._send(self.history, prior_run, prior), "sent 1 update")

            data = audit(("old", "new", "excluded"), second=1)
            data.update(outcome="Partial results", errors=[{"stage": "search"}])
            old, new, excluded = data["articles"]
            old["title"] = "Previously delivered headline"
            excluded.update(title="Excluded headline", included=False)
            new.update(title="New <camera> & prototype", summary="Connects two cameras.",
                       source="example.com", link="https://example.com/story?a=1&b=2",
                       published="2026-12-10T20:00:00+08:00", freshness="unknown")
            run = monitor._record(self.history, "new", data)
            self.assertEqual(monitor._send(self.history, run, data), "sent 1 update")

        subject, html = send.call_args.args
        self.assertEqual(subject, "Edge AI | 2026-12-11")
        for value in ("1 story in this brief", "Partial results", "Affected stages: search",
                      "Timing unclear", "New &lt;camera&gt; &amp; prototype", "Connects two cameras.",
                      'href="https://example.com/story?a=1&amp;b=2"', "2026-12-10 (estimated)"):
            self.assertIn(value, html)
        for value in ("Previously delivered headline", "Excluded headline", "Announced a launch.", "verdicts.json"):
            self.assertNotIn(value, html)

    def test_smtp_uncertainty_prevents_resend_until_confirmed(self):
        data = audit(("one",))
        run = monitor._record(self.history, "run-1", data)
        with patch.object(monitor, "_message", return_value=("subject", "body")), \
             patch.object(monitor, "_send_message", side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError, "SMTP outcome uncertain"):
                monitor._send(self.history, run, data)
        self.history = monitor.SheetHistory(self.book)
        run = self.history.runs["run-1"]
        self.assertEqual(run["delivery_state"], "uncertain")
        with self.assertRaisesRegex(ValueError, "Inspect Gmail Sent"):
            monitor._send(self.history, run, data)
        later = monitor._record(self.history, "run-2", data)
        self.assertEqual(monitor._send(self.history, later, data), "no new updates")
        self.assertEqual(monitor._resolve(self.history, "run-1", "not_sent"), "resolved as not_sent")
        self.assertEqual(self.history.articles[("run-1", "one")]["delivery_state"], "")

    def test_sheet_failure_after_smtp_acceptance_keeps_send_marker(self):
        data = audit(("one",))
        run = monitor._record(self.history, "run", data)
        self.book.fail_sent_write = True
        with patch.object(monitor, "_message", return_value=("subject", "body")), \
             patch.object(monitor, "_send_message") as send:
            with self.assertRaisesRegex(ValueError, "SMTP accepted the email"):
                monitor._send(self.history, run, data)
            send.assert_called_once()
        self.history = monitor.SheetHistory(self.book)
        self.assertEqual(self.history.runs["run"]["delivery_state"], "sending")
        self.book.fail_sent_write = False
        monitor._resolve(self.history, "run", "sent")
        self.assertEqual(self.history.runs["run"]["delivery_state"], "sent")
        self.assertEqual(self.history.articles[("run", "one")]["delivery_state"], "sent")

    def test_failed_run_is_logged_without_gmail(self):
        data = audit(())
        data.update(outcome="Failed", errors=[{"stage": "search"}])
        run = monitor._record(self.history, "run", data)
        self.assertEqual(run["failed_stages"], "search")
        with patch.object(monitor, "_send_message") as send:
            self.assertEqual(monitor._send(self.history, run, data), "skipped failed run")
            send.assert_not_called()

    def test_unexpected_headers_are_rejected(self):
        self.book.cells["Runs"] = [["existing unrelated cell"]]
        with self.assertRaisesRegex(ValueError, "unexpected column headers"):
            monitor.SheetHistory(self.book)

    def test_cli_history_command_does_not_send_and_can_be_repeated(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(monitor.tempfile, "gettempdir", return_value=folder), \
             patch.dict(monitor.os.environ, {"GOOGLE_SHEET_ID": "test-sheet"}, clear=True), \
             patch.object(monitor, "_connect", side_effect=lambda _: monitor.SheetHistory(self.book)), \
             patch.object(monitor, "_send_message") as send, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            path = Path(folder, "verdicts.json")
            path.write_text(json.dumps(audit()), encoding="utf-8")
            self.assertEqual(monitor.main(["--audit", str(path)]), 0)
            self.assertEqual(monitor.main(["--audit", str(path)]), 0)
            self.assertEqual(len(self.book.cells["Runs"]), 2)
            self.assertEqual(len(self.book.cells["Articles"]), 3)
            self.assertIn("not_requested", output.getvalue())
            send.assert_not_called()
