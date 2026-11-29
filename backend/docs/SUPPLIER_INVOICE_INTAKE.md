# Supplier invoice intake

FIP now has a tenant-scoped supplier-invoice intake boundary between supplier master data and future accounts-payable posting.

## Lifecycle

- `DRAFT`: invoice metadata and amounts can be edited.
- `APPROVED`: the captured invoice is approved for downstream AP processing; the record is no longer editable.
- `CANCELLED`: the invoice is withdrawn from the intake lifecycle and cannot be edited.

Approval and cancellation are explicit state transitions and are audited transactionally.

## Persistence invariants

- invoice numbers are unique per organization and supplier;
- supplier references are enforced by a composite `(organization_id, supplier_id)` foreign key;
- invoice date cannot be after due date;
- subtotal, tax amount and total amount cannot be negative;
- total amount must equal subtotal plus tax amount;
- the invoice status and provenance fields are persisted in PostgreSQL;
- mutations use row locking to serialize concurrent edits/transitions.

## Scope boundary

This module captures supplier invoice facts but does **not** post accounting entries, create payable balances, calculate taxes, select OHADA accounts, or determine statutory compliance. Those responsibilities require separate, verified domain rules and approval boundaries.

Amounts are stored as exact PostgreSQL `NUMERIC(20,2)` values. Currency is carried as a three-letter code and is not used here to infer tax treatment or exchange rates.

## Authorization

- accountants can create, read, update, approve and cancel supplier invoices;
- managers can read, approve and cancel;
- auditors can read only;
- unknown roles fail closed through the existing permission service.

## Currency-code contract

The API trims and uppercases currency codes before applying the exact three-character validation. Only three ASCII letters are accepted; the field is a currency identifier, not an exchange-rate or tax rule.

The PostgreSQL migration enforces the same canonical format with a PostgreSQL regular-expression check. The ORM metadata emits that dialect-specific check only for PostgreSQL, so SQLite-backed unit-test schema creation does not receive PostgreSQL's `~` operator. PostgreSQL remains the authoritative persistence boundary for this constraint.


## Supplier payments and invoice allocations

The supplier-payment register is an append-only record of payment instructions or
settlement evidence supplied by an operator. It is not, by itself, proof that a
bank has settled the payment and it does not create a journal entry.

### API

- `POST /api/v1/supplier-payments/` records a payment. An `Idempotency-Key`
  header is mandatory.
- `GET /api/v1/supplier-payments/{payment_id}` reads the payment and its
  effective allocation summary.
- `POST /api/v1/supplier-payments/{payment_id}/allocations` allocates part of
  the payment to an approved supplier invoice. An `Idempotency-Key` header
  is mandatory.
- `GET /api/v1/supplier-payments/{payment_id}/reconciliation` returns the
  allocated, unapplied and reversed state.
- `POST /api/v1/supplier-payments/{payment_id}/reverse` appends a reversal.
  The original payment creator cannot reverse their own payment.

### Persistence and concurrency invariants

- Payment references and idempotency keys are unique within an organization
  (payment references are additionally scoped to the supplier).
- Payment creation rechecks the idempotency key after acquiring the supplier row
  lock. Concurrent same-supplier retries with the same key return the original
  payment and do not append a second audit event; reuse with a different payload
  remains a conflict. A PostgreSQL integration test synchronizes two independent
  service sessions after both initial idempotency reads have observed no row,
  then verifies one persisted payment and one `SUPPLIER_PAYMENT_RECORDED`
  audit event.
- Payments, allocations and reversals are append-only. Corrections are made by
  reversing a payment and recording a new one; existing allocation rows are
  retained as history.
- A payment can only be recorded for an active supplier. An allocation must
  target an approved invoice belonging to that same supplier.
- Supplier, currency and date compatibility is checked before allocation.
- Payment allocations cannot exceed the payment amount or the invoice's
  remaining approved amount. PostgreSQL repeats these checks in a trigger that
  locks the payment and invoice rows, so concurrent allocations cannot
  over-allocate either side.
- An invoice with active payment allocations cannot be cancelled. A cancelled
  invoice cannot be returned to draft after allocation history exists.
- Reversing a payment makes its allocations ineffective for outstanding
  exposure without deleting or rewriting those allocations.
- Approved supplier-invoice exposure aging now reports the remaining amount
  after effective allocations, grouped by supplier and currency.

### Explicit scope boundary

This increment records and allocates supplier payments only. It does not post
supplier invoices or payments to the general ledger, initiate a bank transfer,
claim bank settlement, or automatically match a payment to an imported bank
debit. Those steps require a separately reviewed accounting-posting and
Treasury provenance workflow. No tax rate, tax treatment, OHADA account mapping
or exchange rate is inferred here.
