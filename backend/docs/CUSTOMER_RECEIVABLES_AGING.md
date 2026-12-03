# Customer receivables aging

The tenant-scoped endpoint `GET /api/v1/customer-invoices/aging?as_of_date=YYYY-MM-DD` reports issued customer-invoice exposure at an explicit cut-off date.

## Calculation boundary

- Only invoices in `ISSUED` status are included. Draft invoices are not receivables.
- Outstanding exposure equals invoice total less receipt allocations that have not been reversed.
- Fully allocated invoices are omitted. An allocation total greater than the invoice total is treated as an integrity conflict (HTTP 409), not silently clamped.
- Aging is calculated from contractual `due_date`: due on or after the cut-off is current; overdue amounts are grouped into 1–30, 31–60, 61–90 and over-90-day buckets.
- Results are grouped by customer and ISO currency code. Different currencies are never added together or converted.
- The endpoint is read-only and requires `customer_invoice:read` in the active tenant.

This is an operational receivables exposure view, not a general-ledger balance, expected-credit-loss estimate, cash forecast, or statutory financial statement. It does not infer collection probability or future receipt dates. Reversed allocations are excluded using the persisted allocation-reversal records.

## Evidence and limitations

The output is derived from issued invoice records and receipt-allocation records stored by FIP. It does not establish that an invoice is legally recoverable or that a receipt has cleared the bank. Those conclusions require their respective source and reconciliation workflows.

## Query and scaling behavior

The aging endpoint now delegates the aggregation to PostgreSQL. Active receipt allocations are grouped by tenant and invoice after excluding allocations with a persisted reversal; the report then groups issued invoice exposure by customer and currency and computes the five due-date buckets in the database. The API receives one aggregate row per customer/currency rather than hydrating every invoice and customer into application memory. The query also returns an over-allocation count per group; any non-zero count causes HTTP 409 and the report is not returned as if the exposure were valid.

The query is tenant-filtered at both the invoice and allocation levels. It does not perform currency conversion, collection-probability estimation, or general-ledger reconciliation. Query-plan and large-volume performance should still be measured against representative production-like volume before setting operational scale targets.
