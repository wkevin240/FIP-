# Posted journal reversal approval

## Purpose

A posted journal reversal is a material accounting mutation. FIP now requires a maker-checker decision before the reversal journal can be created and posted.

This workflow is distinct from the existing draft-journal void workflow. A posted journal is never deleted or edited: its original ledger postings remain immutable, and a separate reversal journal offsets them.

## HTTP contract

### Request a reversal

`POST /api/v1/accounting/journal-entries/{entry_id}/reversal-requests`

Permission: `journal_entry:request_reversal` (ACCOUNTANT, OWNER, ADMIN).

Body:

```json
{
  "reason": "Explain the source error and requested correction"
}
```

The response contains the append-only event identifier, request UUID, sequence number, reason and requester.

An exact retry by the same requester with the same reason returns the existing pending event. A different request while one is pending is rejected.

### Decide the request

`POST /api/v1/accounting/journal-entries/{entry_id}/reversal-requests/{request_id}/decision`

Permission: `journal_entry:decide_reversal` (MANAGER, OWNER, ADMIN).

Approval body:

```json
{
  "approve": true,
  "reason": "Independent review decision",
  "reversal": {
    "idempotency_key": "unique-reversal-key",
    "description": "Correction of the posted source"
  }
}
```

Rejection body:

```json
{
  "approve": false,
  "reason": "Reason for rejecting the reversal request"
}
```

The decision maker must differ from both the original journal creator and the requester. On approval, the approval event, reversal journal, ledger postings, original REVERSED transition and audit events commit in one database transaction. The approver is also the reversal journal creator and poster. A failed posting rolls back the approval event and all reversal effects.

An exact approval retry returns the same reversal. A changed reason, decision or reversal payload is rejected. Rejected requests leave the original journal POSTED and permit a new request with a new request UUID.

### Read lifecycle

`GET /api/v1/accounting/journal-entries/{entry_id}/reversal-lifecycle`

Permission: `journal_entry:read`.

Returns the ordered event history, current lifecycle status and reversal journal identifier where one exists.

## Integrity and authorization

- Requesters must be active organization ACCOUNTANT, OWNER or ADMIN members.
- Decision makers must be active organization MANAGER, OWNER or ADMIN members.
- The original journal creator cannot request or approve its reversal.
- The requester cannot approve their own request.
- Event rows are append-only: PostgreSQL rejects INSERTs that violate the state machine, all UPDATE/DELETE operations, and TRUNCATE. Sequence numbers are contiguous under the original journal row lock.
- PostgreSQL guards reject direct event updates/deletes, reversal journal insertion without a matching approval, reversal posting by a different actor, and marking the original REVERSED without the approved posted reversal.
- Deferred database constraints require the reversal journal to be POSTED in the same transaction that marks the source REVERSED. They compare both line sets by line number, account, debit and credit, so a merely balanced but non-inverse journal is not accepted. An APPROVED event also cannot commit without that completed pair.
- All operations lock the fiscal period before the original journal. Requests and decisions require the original period to remain OPEN.
- A pending request blocks period close and is surfaced as a GENERAL_LEDGER blocker in the close checklist.
- The original and reversal journals remain in the same fiscal period. Cross-period corrections are not inferred or supported by this workflow.

## Ledger and reporting semantics

A journal with status REVERSED still has immutable ledger postings. Its reversal is a separate POSTED journal with opposite lines. Ledger reconciliation therefore includes both POSTED and REVERSED journal lines when comparing expected lines with retained LedgerPosting rows. Excluding the original REVERSED journal would incorrectly classify its retained postings as orphans.

This workflow does not decide the accounting date for a correction in a later period, nor does it infer OHADA/SYSCOHADA account mappings or tax treatment. Those policies require separate authoritative review.

## Evidence boundary

PostgreSQL integration tests exercise the API, database guards, idempotency, audit chain, retained ledger postings and period-close blocker using rollback-scoped technical fixtures. They prove workflow mechanics only; they are not evidence that any real company's reversal is justified or correctly classified.


## Database-level pair integrity

The deferred PostgreSQL reversal-pair check is stronger than a balance check. It requires the reversal to contain exactly one counterpart for every source line, preserving the line number and account while swapping debit and credit. Missing lines, extra lines, changed accounts, changed line numbers and amount differences are rejected with SQLSTATE `23514`.

The same deferred transaction boundary requires all four facts to agree at commit:

1. the latest lifecycle decision is `REVERSAL_APPROVED`;
2. the approver is both the reversal journal creator and poster, the reversal is `POSTED`, and the source is `REVERSED`;
3. the two journal line sets are exact opposites;
4. both journals have a complete, one-to-one `LedgerPosting` projection matching every line's source ID, account, amount, period and posting date.

An approval event without a completed reversal, a posted reversal whose source remains POSTED, a REVERSED source without an exact posted counterpart, or a pair with missing/altered ledger postings cannot commit. Existing line immutability protects both line sets after posting. The database check supplements the service-generated reversal; it does not infer whether the underlying business reason is valid.

## Runtime preflight coverage

The read-only PostgreSQL runtime preflight now inventories the two guards on
`journal_entry_reversal_events`:

- `trg_journal_entry_reversal_event_guard` — BEFORE row INSERT/UPDATE/DELETE.
  Its function enforces the reversal request/decision state machine on INSERT
  and rejects UPDATE/DELETE attempts.
- `trg_journal_reversal_event_no_truncate` — BEFORE statement TRUNCATE.

For both triggers, preflight checks presence, ordinary/always enabled mode,
the exact event and row/statement mask, absence of column filters, WHEN
predicates and trigger arguments, and the expected public SECURITY INVOKER
PL/pgSQL function with its reviewed zero-argument body. Missing or altered
objects produce critical findings. The inventory count is exposed in JSON and
text output.

The check is read-only and point-in-time. It does not replace the event
state-machine constraints, maker-checker authorization, deferred reversal-pair
integrity, or application transaction boundaries, and it cannot prevent a
database superuser from changing objects after the check completes. No
accounting policy or OHADA/SYSCOHADA rule is inferred by this technical check.
