# Supplier payment worklist read model

## Purpose

The supplier-payment worklist is a tenant-scoped, read-only projection. It does not create, reverse, allocate, reconcile, or post financial records.

## Allocation fields

The response exposes two different views of retained allocation rows:

- `historical_allocated_amount` and `historical_allocation_count` describe all persisted allocation rows for the payment. Reversal does not delete this history.
- `active_allocated_amount` and `active_allocation_count` describe allocations currently effective for the payment. A reversed payment reports zero for both.
- The legacy `allocated_amount` and `allocation_count` fields retain their active-value semantics for compatibility.
- `unapplied_amount` is the remaining amount available for allocation only while the payment is not reversed. A reversed payment reports zero.

All amount fields are represented at the application's currency precision. Historical allocation totals are evidence of retained allocation records; they are not a claim that the payment remains settled or that a bank debit occurred.

## Query and tenant boundary

The worklist scopes the payment query and its allocation aggregate to the requested organization. The allocation aggregate is grouped by organization and payment before it is joined to the payment rows. This prevents invoice-level joins or unrelated tenants from multiplying or leaking allocation totals.

Reversal is joined by both organization and payment. The database constraints and transactional service operations remain authoritative for persistence and lifecycle transitions; this read model only projects their persisted state. When reversal checks the latest bank-reconciliation event, the event sequence is reduced per `(organization_id, bank_transaction_id)` and the latest-event join includes the organization key. The organization predicate already scopes the aggregate; carrying the key through grouping and joining makes that tenant boundary explicit at both query stages and safer to preserve during future refactors.

## Pagination

The worklist uses descending keyset order on `(payment_date, id)`. Its signed cursor is bound to the organization and normalized filter set. Clients must treat the cursor as opaque and pass it unchanged to retrieve the next page. A row inserted ahead of an already-issued cursor remains before that cursor and is not repeated on subsequent pages; this is keyset traversal, not a point-in-time snapshot. Rows inserted behind the cursor may be observed by later pages.

## Validation boundary

PostgreSQL integration tests exercise disposable fixtures and database constraints. A passing CI run validates the configured test environment at the exact commit only; it does not verify production records, bank settlement, or accounting treatment. No accounting entry is created or changed by this read model.

## Verified CI evidence

The follow-up that makes the latest-reconciliation aggregate and join explicitly tenant-keyed was validated by GitHub Actions FIP CI run #2553 on commit `28e617106c2d5242ebdb7f9a4aed426e89e4c4de`. The run completed successfully on 2026-12-12. This evidence applies to that exact commit and the configured CI environment; it is not a production-database or production-concurrency certification. Any later commit requires its own validation.
