# Draft-only support inbox triage

Turn a fictional e-commerce inbox export into a local review queue. Each item keeps its original message, policy reason and decision history. Routine requests receive fixed draft text. Refunds, payment disputes, address changes, mixed requests and unclear messages go to human review with no draft.

[Open the offline review queue](review-queue.html)

![Before and after: 14 export records become 12 tickets, with four unsent drafts, eight human reviews and zero messages sent](before-after.png)

## Measured result

| Check | Result |
| --- | --- |
| Intake | 14 records, 12 unique ticket IDs |
| Routing | 4 Shipping, 4 Returns & payments, 4 Store help |
| Review queue | 4 unsent drafts, 8 human reviews |
| Replay and conflict | 1 identical ticket ignored, 1 conflicting ID held and its previous draft cleared |
| Send attempts | 0. The CLI passed with Python socket activity and external process launches forbidden. |
| Restart | A process exited after its first database insert and before commit. The prior queue survived, and recovery applied the batch once. |

## Reproduce locally

Requires Python 3.11+ and its standard library. From this folder, run the first command twice against the same SQLite file. The second run reports an unchanged queue and writes byte-identical HTML.

~~~sh
python -B triage.py --database demo-queue.sqlite3 --output demo-review.html
python -B test_triage.py
~~~

Open **demo-review.html** directly. The report is standalone, with no external assets, links or send action. The [fixture](data/tickets.jsonl) is original fictional data. The **--input** option accepts an equivalent UTF-8 JSONL export. Treat the database and generated HTML as sensitive if an authorized future pilot uses real messages, since both retain input text.

## Five-minute buyer check

1. Open **SUP-101**. See the routine tracking draft, its original question and reason. The identical input replay did not add another ticket or a decision history entry.
2. Open **SUP-104** and **SUP-108**. The dispute and mixed tracking/refund request went to human review with no draft.
3. Open **SUP-112**. The same ID arrived first with a tracking request and then with a duplicate-charge request. Both inputs and decisions appear in history, and the earlier draft is gone.
4. Open **SUP-109**. The HTML-looking text displays literally in the original message. The queue never treats the input as markup.

## Policy and scope

The fixture covers three routing categories and a conservative, English-only allowlist of four routine requests. A draft requires matching category, subject and full message. Escalation rules run first. The demo does not identify a customer, look up an order, authorize a refund or send a message. The HTML is a read-only queue snapshot for review. A live inbox, actual store policy and any approval or delivery workflow would need separate testing and authorization.

The eight automated tests passed with Python 3.14.5 and SQLite 3.50.4. The actual HTML was rendered in headless Chrome. A browser test copy verified expandable drafts, conflict history and literal message text at desktop and narrow widths.

**Buyer-facing example.** I can turn one support export into a review queue, test replay and escalation rules, and leave every proposed reply unsent for your team to approve.

This is a portfolio demonstration using fictional messages, developed and tested with Codex assistance.
