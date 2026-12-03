# Supplier payable aging (AP Aging)

## Purpose

The supplier-invoice aging endpoint reports operational exposure from approved supplier invoices as of a caller-supplied date. The repository performs the aggregation in PostgreSQL and returns one row per supplier and currency.

## Calculation basis

For each approved invoice:

`outstanding = invoice.total_amount - SUM(non-reversed payment allocations)`

An allocation is excluded when its payment has a persisted reversal event. Allocations are grouped by organization and invoice before they are joined to invoices, preventing a payment's multiple allocation rows from multiplying invoice amounts. The query also verifies that the payment supplier, allocation supplier and invoice supplier agree, and that the payment and invoice currencies agree. A mismatch is treated as an integrity failure rather than silently netted into a supplier's exposure.

The query scopes allocations and invoices to the requested organization. Supplier identity is joined on both organization and supplier ID. Currency remains part of the grouping key; amounts in different currencies are never added together or converted.

## Aging buckets

The due date is compared with `as_of_date`:

- Current: due date is on or after the as-of date.
- 1–30 days overdue: due date is before the as-of date and on or after as-of date minus 30 days.
- 31–60 days overdue: before the 30-day boundary and on or after the 60-day boundary.
- 61–90 days overdue: before the 60-day boundary and on or after the 90-day boundary.
- More than 90 days overdue: before the 90-day boundary.

The service converts aggregate values to `Decimal` and derives each returned total from the five bucket amounts.

## Integrity behavior

An invoice whose active allocations exceed its approved total is not silently clamped to zero. The aggregate reports the count of over-allocated invoices and the service rejects the report with HTTP 409. Allocation-integrity failures are retained in the aggregate even when their net outstanding amount is exactly zero; a zero-balance filter must never hide a cross-supplier or cross-currency allocation.

Fully allocated invoices contribute no exposure row. Draft and cancelled invoices are excluded because the query selects only approved invoices.

## Interpretation limits

This report is not a general-ledger payable balance, supplier statement reconciliation, payment forecast, cash position, tax calculation, or statutory financial statement. It does not establish that a payment cleared a bank account; it uses FIP's persisted payment and reversal records. It does not infer missing allocations or convert currencies.

The report is only as complete as the approved invoices, payment allocations, and reversal events recorded in the selected organization. Query-plan and representative-volume benchmarking remain separate performance work; CI success alone is not a performance benchmark.

## Verification

The PostgreSQL API contract in `backend/tests/integration/test_supplier_invoice_api_postgres.py` exercises approval, active allocation netting, reversal exclusion, and tenant isolation using a transaction that is rolled back during cleanup. Unit tests cover service-level currency separation and over-allocation rejection. These checks do not replace additional PostgreSQL cases for all aging boundaries, multiple currencies, full settlement, and over-allocation at the database query boundary.
