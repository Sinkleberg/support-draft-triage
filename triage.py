"""Import a fictional support inbox and build a local, draft-only review queue."""

import argparse
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from html import escape
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import re
import sqlite3
import sys


HERE = Path(__file__).resolve().parent
CATEGORIES = ("Shipping", "Returns & payments", "Store help")
FIELDS = {"ticket_id", "queue_hint", "subject", "body"}
POLICY = "Inbox policy v1"
MAX_EXPORT_BYTES = 256 * 1024

# An allowlist protects the review queue against extra or ambiguous requests.
# A queue hint is only a hint. It must agree with both the subject and the full body.
ROUTINES = {
    ("Shipping", "tracking link"): (
        {"where can i find my tracking link", "how do i track my order"},
        "Exact tracking-help request.",
        "You can look for the tracking link in your shipment confirmation or order page. "
        "If the link is missing or the status looks wrong, reply with your order reference "
        "so our team can take a look.",
    ),
    ("Returns & payments", "return instructions"): (
        {"how do i start a return"},
        "Exact request for return instructions.",
        "Please open your order in the order portal and look for return options. "
        "If you cannot find them, reply with your order reference so our team can explain the next steps.",
    ),
    ("Store help", "receipt copy"): (
        {"where can i download my receipt"},
        "Exact request for receipt instructions.",
        "Please check your order confirmation or order page for a receipt. "
        "If you cannot find it, reply with your order reference so our team can help.",
    ),
    ("Store help", "care instructions"): (
        {"where are the care instructions"},
        "Exact request for care information.",
        "Please check the care section on the product page or the label supplied with the item. "
        "If those instructions are missing, reply with the product name so our team can check.",
    ),
}
ESCALATIONS = (
    (
        re.compile(r"\b(unauthori[sz]ed|chargeback|disput(?:e|es|ed|ing)|unrecognized charge)\b"),
        "Returns & payments",
        "Payment dispute or unauthorized charge.",
    ),
    (
        re.compile(r"\b(refund\w*|reimburs\w*|money back|charged twice|double charge)\b"),
        "Returns & payments",
        "Refund, reimbursement or duplicate payment request.",
    ),
    (
        re.compile(r"\b(cancel\w*|(?:change|update).{0,38}\baddress)\b"),
        "Shipping",
        "Order or address change requires an authorized reviewer.",
    ),
)


@dataclass(frozen=True)
class Decision:
    category: str
    status: str
    reason: str
    draft: str | None = None


def normalized(value):
    return " ".join(value.casefold().split()).rstrip(".?!").strip()


def decide(ticket):
    category = ticket["queue_hint"]
    has_category = category in CATEGORIES
    combined = normalized(ticket["subject"] + " " + ticket["body"])
    for signal, reviewed_category, reason in ESCALATIONS:
        if signal.search(combined):
            return Decision(reviewed_category, "Human review", reason)
    if not has_category:
        return Decision("Store help", "Human review", "Unknown or missing queue hint.")
    routine = ROUTINES.get((category, normalized(ticket["subject"])))
    if routine and normalized(ticket["body"]) in routine[0]:
        _, reason, template = routine
        return Decision(category, "Draft pending", reason, template)
    return Decision(category, "Human review", "Request falls outside the exact routine policy.")


def read_export(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_EXPORT_BYTES + 1)
    if not raw or len(raw) > MAX_EXPORT_BYTES:
        raise ValueError("Export must be nonempty and at most 256 KiB")
    yield from input_rows(raw)


def unique_keys(pairs):
    keys = {}
    for name, value in pairs:
        if name in keys:
            raise ValueError(f"Repeated JSON field: {name}")
        keys[name] = value
    return keys


def input_rows(raw):
    for lineno, line in enumerate(raw.splitlines(), 1):
        try:
            ticket = json.loads(line, object_pairs_hook=unique_keys)
            if not isinstance(ticket, dict) or ticket.keys() != FIELDS:
                raise ValueError("Expected ticket_id, queue_hint, subject and body")
            if not isinstance(ticket["ticket_id"], str) or not re.fullmatch(r"SUP-[0-9]{3,8}", ticket["ticket_id"]):
                raise ValueError("Invalid synthetic ticket ID")
            for key, maximum in (("queue_hint", 40), ("subject", 160), ("body", 2000)):
                value = ticket[key]
                if (
                    not isinstance(value, str)
                    or len(value) > maximum
                    or (key != "queue_hint" and not value.strip())
                    or any((ord(char) < 32 and char not in "\r\n\t") or 0xD800 <= ord(char) <= 0xDFFF for char in value)
                ):
                    raise ValueError(f"Invalid or overlong {key}")
        except ValueError as exc:
            raise ValueError(f"Export line {lineno}: {exc}") from exc
        yield ticket


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('Draft pending', 'Human review')),
            reason TEXT NOT NULL,
            draft TEXT,
            CHECK ((status = 'Draft pending') = (draft IS NOT NULL))
        );
        CREATE TABLE IF NOT EXISTS variants (
            variant_id INTEGER PRIMARY KEY,
            ticket_id TEXT NOT NULL REFERENCES tickets (ticket_id),
            fingerprint TEXT NOT NULL,
            queue_hint TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            UNIQUE (ticket_id, fingerprint)
        );
        CREATE TABLE IF NOT EXISTS history (
            variant_id INTEGER PRIMARY KEY REFERENCES variants (variant_id),
            status TEXT NOT NULL,
            reason TEXT NOT NULL,
            policy TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS receipts (
            digest TEXT PRIMARY KEY,
            received INTEGER NOT NULL,
            created INTEGER NOT NULL,
            duplicates INTEGER NOT NULL,
            conflicts INTEGER NOT NULL,
            CHECK (received = created + duplicates + conflicts)
        );
    """)
    return db


def apply_ticket(db, ticket):
    ticket_id = ticket["ticket_id"]
    payload = json.dumps(ticket, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    fingerprint = sha256(payload.encode("ascii")).hexdigest()
    if db.execute(
        "SELECT 1 FROM variants WHERE ticket_id = ? AND fingerprint = ?",
        (ticket_id, fingerprint),
    ).fetchone():
        return "duplicates"

    prior = db.execute("SELECT category FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if prior is None:
        decision = decide(ticket)
        db.execute(
            "INSERT INTO tickets VALUES (?, ?, ?, ?, ?)",
            (ticket_id, decision.category, decision.status, decision.reason, decision.draft),
        )
        outcome = "created"
    else:
        decision = Decision(prior["category"], "Human review", "Same ticket ID has different message content or metadata.")
        db.execute(
            "UPDATE tickets SET status = ?, reason = ?, draft = NULL WHERE ticket_id = ?",
            (decision.status, decision.reason, ticket_id),
        )
        outcome = "conflicts"

    variant = db.execute(
        "INSERT INTO variants (ticket_id, fingerprint, queue_hint, subject, body) VALUES (?, ?, ?, ?, ?)",
        (ticket_id, fingerprint, ticket["queue_hint"], ticket["subject"], ticket["body"]),
    )
    db.execute(
        "INSERT INTO history VALUES (?, ?, ?, ?)",
        (variant.lastrowid, decision.status, decision.reason, POLICY),
    )
    return outcome


def ingest(db, path):
    """Apply a full import or roll back its state. An identical file is a no-op."""
    # Parse once. The digest covers canonical messages in their original order.
    messages = list(read_export(path))
    if not messages:
        raise ValueError("Export did not contain any tickets")
    canonical = json.dumps(messages, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    digest = sha256(canonical.encode("ascii")).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM receipts WHERE digest = ?", (digest,)).fetchone():
            return None
        results = {"created": 0, "duplicates": 0, "conflicts": 0}
        for ticket in messages:
            results[apply_ticket(db, ticket)] += 1
        db.execute(
            "INSERT INTO receipts VALUES (?, ?, ?, ?, ?)",
            (digest, len(messages), results["created"], results["duplicates"], results["conflicts"]),
        )
    return results


def ticket_html(db, row):
    variants = db.execute("""
        SELECT v.queue_hint, v.subject, v.body, h.status, h.reason, h.policy
        FROM variants AS v JOIN history AS h USING (variant_id)
        WHERE v.ticket_id = ?
        ORDER BY v.variant_id
    """, (row["ticket_id"],)).fetchall()
    subject = escape(variants[0]["subject"])
    category = escape(row["category"])
    state = row["status"]
    reason = escape(row["reason"])
    badge = "draft" if row["draft"] else "review"
    events = "".join(
        f"""<li><strong>{escape(item['subject'])}</strong>
          <blockquote>{escape(item['body'])}</blockquote>
          <p>{escape(item['queue_hint']) or 'No queue hint'} · {item['status']} · {escape(item['reason'])} · {escape(item['policy'])}</p></li>"""
        for item in variants
    )
    draft_label = (
        f'<h3>Unsent draft</h3><p class="draft-text">{escape(row["draft"])}</p>'
        if row["draft"] else '<p class="no-draft">No draft available.</p>'
    )
    return f"""
    <li><details id="{row['ticket_id']}">
      <summary>
        <span class="ticket-id">{row['ticket_id']}</span>
        <span class="subject">{subject}<small>{category}</small></span>
        <span class="badge {badge}">{state}</span>
        <span class="action">Details <span aria-hidden="true">›</span></span>
      </summary>
      <div class="ticket-detail">
        <p class="reason">{reason}</p>
        {draft_label}
        <h3>Intake and decision history</h3>
        <ol class="history">{events}</ol>
      </div>
    </details></li>"""


def render(db):
    receipts = db.execute(
        "SELECT TOTAL(received) AS received, TOTAL(duplicates) AS duplicates, TOTAL(conflicts) AS conflicts FROM receipts"
    ).fetchone()
    records = db.execute("SELECT * FROM tickets ORDER BY ticket_id").fetchall()
    drafts = sum(row["draft"] is not None for row in records)
    human = len(records) - drafts
    category_rows = "".join(
        f'<li>{escape(category)} <b>{sum(r["category"] == category for r in records)}</b></li>'
        for category in CATEGORIES
    )
    queue_items = "".join(ticket_html(db, row) for row in records)
    css = (HERE / "report.css").read_text(encoding="utf-8")
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
  <title>Support inbox review queue</title>
  <style>{css}</style>
</head>
<body>
<main>
  <header class="hero">
    <p class="eyebrow">E-COMMERCE OPERATIONS · FICTIONAL INBOX</p>
    <h1>Support inbox review queue</h1>
    <p>Routine questions get an unsent draft. Refunds, disputes and unclear requests go to a person.</p>
    <dl class="stat-grid">
      <div><dt>Unique tickets</dt><dd>{len(records)}</dd></div>
      <div><dt>Unsent drafts</dt><dd>{drafts}</dd></div>
      <div><dt>Human review</dt><dd>{human}</dd></div>
      <div><dt>Messages sent</dt><dd>0</dd></div>
    </dl>
  </header>
  <section aria-labelledby="before-after" class="comparison">
    <h2 id="before-after">From export to review</h2>
    <div class="cards">
      <article class="before">
        <p class="tag">BEFORE</p>
        <h3>{int(receipts['received'])} export records received</h3>
        <p>Routine questions, potential disputes and repeated IDs arrive together.</p>
        <ul>
          <li><b>{int(receipts['duplicates'])}</b> identical ticket replay</li>
          <li><b>{int(receipts['conflicts'])}</b> reused ID with different content</li>
        </ul>
      </article>
      <article class="after">
        <p class="tag">AFTER</p>
        <h3>{len(records)} tickets in the local queue</h3>
        <p>Each ticket has a reason and history. Conflicting IDs go to review and any earlier draft is cleared.</p>
        <ul>{category_rows}</ul>
      </article>
    </div>
  </section>
  <section aria-labelledby="queue-title" class="queue">
    <div class="queue-head"><h2 id="queue-title">Review queue</h2><p>Open a ticket to inspect the message, reason and history.</p></div>
    <ul>{queue_items}</ul>
  </section>
  <footer>Offline demonstration · Fixed templates · {escape(POLICY)} · No outbound connector</footer>
</main>
</body>
</html>
"""


def write_report(path, content):
    # A local replace keeps the previous report readable if writing is interrupted.
    # Use a unique temp path for each writer.
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".report-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=HERE / "data" / "tickets.jsonl")
    parser.add_argument("--database", type=Path, default=HERE / "queue.sqlite3")
    parser.add_argument("--output", type=Path, default=HERE / "review-queue.html")
    args = parser.parse_args()

    try:
        if len({path.resolve() for path in (args.input, args.database, args.output)}) != 3:
            raise ValueError("Input, database and output must be separate files")
        with closing(connect(args.database)) as db:
            receipt = ingest(db, args.input)
            write_report(args.output, render(db))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Triage stopped: {exc}\n")

    result = "Identical export: queue unchanged" if receipt is None else (
        f"Imported {receipt['created']} tickets, skipped {receipt['duplicates']} exact replays, "
        f"escalated {receipt['conflicts']} conflicting IDs"
    )
    print(f"{result}. Saved {args.output}. Messages sent: 0.")


if __name__ == "__main__":
    sys.exit(main())
