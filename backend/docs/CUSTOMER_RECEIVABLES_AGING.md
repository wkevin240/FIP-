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
