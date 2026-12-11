"""Record a monitor audit in Google Sheets and optionally send its updates."""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

RUN_COLUMNS = (
    "run_id", "started_at", "topic", "outcome", "candidates", "relevant",
    "irrelevant", "insufficient_evidence", "classification_errors",
    "included", "failed_stages", "delivery_state", "delivery_count",
)
ARTICLE_COLUMNS = (
    "run_id", "article_id", "link", "title", "source", "published", "date_status",
    "verdict", "reason", "evidence", "included", "delivery_state",
)
SCHEMAS = {"Runs": RUN_COLUMNS, "Articles": ARTICLE_COLUMNS}
UNRESOLVED = {"sending", "uncertain"}
BLOCKED_DELIVERY = UNRESOLVED | {"sent"}


def _key(row, title):
    if title == "Runs":
        return row["run_id"]
    return row["run_id"], row["article_id"]


class SheetHistory:
    def __init__(self, spreadsheet):
        self.spreadsheet = spreadsheet
        self.sheets = {sheet.title: sheet for sheet in spreadsheet.worksheets()}
        for title, columns in SCHEMAS.items():
            if title not in self.sheets:
                self.sheets[title] = spreadsheet.add_worksheet(title, rows=1000, cols=len(columns))

        ranges = [f"'{title}'!A:{chr(64 + min(len(columns), self.sheets[title].col_count))}"
                  for title, columns in SCHEMAS.items()]
        values = spreadsheet.values_batch_get(ranges, {"valueRenderOption": "UNFORMATTED_VALUE"})
        self.records, self.positions, self.next_row = {}, {}, {}
        for title, response in zip(SCHEMAS, values["valueRanges"], strict=True):
            columns = SCHEMAS[title]
            rows = response.get("values", [])
            if rows and tuple(rows[0]) != columns:
                raise ValueError(f"{title} worksheet has unexpected column headers")
            self.records[title], self.positions[title] = {}, {}
            self.next_row[title] = len(rows) + 1
            for number, values in enumerate(rows[1:], 2):
                if not any(value != "" for value in values):
                    continue
                row = dict.fromkeys(columns, "")
                row.update(zip(columns, values))
                key = _key(row, title)
                parts = key if isinstance(key, tuple) else (key,)
                if not all(parts) or key in self.positions[title]:
                    raise ValueError(f"{title} worksheet row {number} has a missing or duplicate key")
                self.records[title][key] = row
                self.positions[title][key] = number

    @property
    def runs(self):
        return self.records["Runs"]

    @property
    def articles(self):
        return self.records["Articles"]

    def put(self, run, articles):
        data, committed = [], []
        next_row = self.next_row.copy()
        for title, records in (("Runs", [run]), ("Articles", articles)):
            columns = SCHEMAS[title]
            if next_row[title] == 1:
                data.append({"range": f"'{title}'!A1", "values": [list(columns)]})
                next_row[title] += 1
            for record in records:
                key = _key(record, title)
                index = self.positions[title].get(key)
                if index is None:
                    index = next_row[title]
                    next_row[title] += 1
                values = [record.get(column, "") for column in columns]
                data.append({"range": f"'{title}'!A{index}", "values": [values]})
                committed.append((title, key, index, record))
            sheet = self.sheets[title]
            rows = next_row[title] - 1
            if rows > sheet.row_count or len(columns) > sheet.col_count:
                sheet.resize(rows=max(rows, sheet.row_count), cols=max(len(columns), sheet.col_count))
        self.spreadsheet.values_batch_update({"valueInputOption": "RAW", "data": data})
        self.next_row = next_row
        for title, key, index, record in committed:
            self.positions[title][key] = index
            self.records[title][key] = record.copy()


def _read_audit(path):
    audit = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(audit, dict) or audit.get("sample_data") is not False:
        raise ValueError("Supply a live monitor verdicts.json audit")
    started = datetime.fromisoformat(audit["as_of"])
    topic = audit["topic"]
    if started.utcoffset() is None or not isinstance(topic, str) or not topic.strip():
        raise ValueError("Audit needs a topic and a timezone-aware start time")
    key = json.dumps([topic, started.astimezone(timezone.utc).isoformat()], ensure_ascii=False)
    run_id = hashlib.sha256(key.encode("utf-8")).hexdigest()
    articles = audit["articles"]
    article_ids = [article["article_id"] for article in articles]
    if len(set(article_ids)) != len(article_ids) or not all(article_ids):
        raise ValueError("Audit needs unique, nonempty article IDs")
    return run_id, audit


def _record(history, run_id, audit):
    previous = history.runs.get(run_id, {})
    counts = audit["counts"]
    run = {
        "run_id": run_id, "started_at": audit["as_of"], "topic": audit["topic"],
        "outcome": audit["outcome"], "candidates": len(audit["articles"]),
        **{name: counts[name] for name in ("relevant", "irrelevant", "insufficient_evidence",
                                          "classification_errors", "included")},
        "failed_stages": ", ".join(sorted({error["stage"] for error in audit["errors"]})),
        "delivery_state": previous.get("delivery_state", "not_requested"),
        "delivery_count": previous.get("delivery_count", 0),
    }
    articles = []
    for article in audit["articles"]:
        article_id = article["article_id"]
        old = history.articles.get((run_id, article_id), {})
        row = {field: article.get(field) if article.get(field) is not None else ""
               for field in ARTICLE_COLUMNS}
        row.update(run_id=run_id, delivery_state=old.get("delivery_state", ""))
        articles.append(row)
    history.put(run, articles)
    return run


def _set_state(history, run, articles, run_state, article_state):
    updated = [dict(article, delivery_state=article_state) for article in articles]
    count = len(updated) if run_state in {"sending", "uncertain", "sent"} else 0
    history.put(dict(run, delivery_state=run_state, delivery_count=count), updated)


def _message(audit, selected):
    from digestlib.render import build_monitor_html

    for name in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "RECIPIENT_EMAIL"):
        if not os.environ.get(name, "").strip():
            raise ValueError(f"Set {name} before sending a digest")

    email_audit = dict(audit, counts=dict(audit["counts"], included=len(selected)))
    topic = " ".join(audit["topic"].split())
    subject = f"{topic} | {audit['as_of'][:10]}"
    return subject, build_monitor_html(email_audit, selected)


def _send_message(subject, html):
    from digestlib.channels.email import send_email

    send_email(subject, html)


def _send(history, run, audit):
    run_id = run["run_id"]
    state = run["delivery_state"]
    if state == "sent":
        return "already sent"
    if state in UNRESOLVED:
        raise ValueError("Inspect Gmail Sent, then resolve this run with --resolve sent or --resolve not_sent")
    if run["outcome"] == "Failed":
        return "skipped failed run"

    same_topic = {key for key, previous in history.runs.items() if previous["topic"] == run["topic"]}
    blocked = {article_id for (prior_run, article_id), article in history.articles.items()
               if prior_run in same_topic and article["delivery_state"] in BLOCKED_DELIVERY}
    selected = [article for article in audit["articles"]
                if article.get("included") is True and article.get("verdict") == "relevant"
                and article["article_id"] not in blocked]
    if not selected:
        _set_state(history, run, [], "no_updates", "")
        return "no new updates"

    message = _message(audit, selected)
    rows = [history.articles[(run_id, article["article_id"])] for article in selected]
    _set_state(history, run, rows, "sending", "sending")
    try:
        _send_message(*message)
    except Exception as error:
        _set_state(history, run, rows, "uncertain", "uncertain")
        raise ValueError(f"SMTP outcome uncertain ({type(error).__name__}). Inspect Gmail Sent before retrying") from None

    # Keep the pre-SMTP marker if the final history update fails.
    try:
        _set_state(history, run, rows, "sent", "sent")
    except Exception as error:
        raise ValueError(f"SMTP accepted the email, but the Sheets update failed ({type(error).__name__}). "
                         "Inspect Gmail Sent and the run state before retrying") from None
    count = len(rows)
    return f"sent {count} {'update' if count == 1 else 'updates'}"


def _resolve(history, run_id, state):
    run = history.runs.get(run_id)
    if run is None or run["delivery_state"] not in UNRESOLVED:
        raise ValueError("This run has no unresolved delivery")
    pending = [row for (key, _), row in history.articles.items()
               if key == run_id and row["delivery_state"] in UNRESOLVED]
    if not pending:
        raise ValueError("Unresolved run has no pending article rows")
    _set_state(history, run, pending, state, "sent" if state == "sent" else "")
    return f"resolved as {state}"


def _connect(sheet_id):
    import gspread

    key = json.loads(os.environ["GOOGLE_SHEETS_CREDENTIALS_JSON"])
    if not isinstance(key, dict) or key.get("type") != "service_account":
        raise ValueError("GOOGLE_SHEETS_CREDENTIALS_JSON needs a Google service-account key")
    try:
        client = gspread.service_account_from_dict(key, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    except ValueError:
        raise ValueError("Google could not load the service-account key") from None
    return SheetHistory(client.open_by_key(sheet_id))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", default="monitor-output/live/verdicts.json")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--send", action="store_true", help="send new included updates through Gmail")
    action.add_argument("--resolve", choices=("sent", "not_sent"),
                        help="record the confirmed outcome of an earlier uncertain send")
    args = parser.parse_args(argv)
    try:
        run_id, audit = _read_audit(args.audit)
        sheet_id = os.environ["GOOGLE_SHEET_ID"].strip()
        if not sheet_id:
            raise ValueError("Set GOOGLE_SHEET_ID to the target spreadsheet ID")
        # Serialize manual invocations from this computer for the same spreadsheet.
        lock_id = hashlib.sha256(sheet_id.encode("utf-8")).hexdigest()
        lock_path = Path(tempfile.gettempdir()) / f"ai-digest-{lock_id}.sqlite3"
        with closing(sqlite3.connect(lock_path, timeout=10)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            history = _connect(sheet_id)
            if args.resolve:
                status = _resolve(history, run_id, args.resolve)
            else:
                run = _record(history, run_id, audit)
                status = _send(history, run, audit) if args.send else run["delivery_state"]
        print(f"Run {run_id}: {status}")
        return 0
    except KeyError as error:
        print(f"Missing setting or audit field: {error}", file=sys.stderr)
    except json.JSONDecodeError:
        print("Invalid JSON in the audit or Sheets credentials", file=sys.stderr)
    except ValueError as error:
        print(str(error), file=sys.stderr)
    except Exception as error:
        # Provider exceptions may contain credentials. Keep logs to the class name.
        print(f"History or delivery failed ({type(error).__name__})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
