# Supplier invoice to journal draft

## Purpose

This workflow converts an **approved supplier invoice** and its separately
**approved manual accounting coding** into one balanced JournalEntry in
DRAFT status. It does not post the journal and does not create a payment.

The API requires the caller to select both the approved coding version and the
fiscal period/date. FIP does not infer an accounting date from the invoice
date, and it does not move an invoice into a different period automatically.

## API

- POST /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft
  - Permission: journal_entry:create
  - Header: Idempotency-Key
  - Body: coding_id, fiscal_period_id, entry_date
- GET /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft
  - Permission: journal_entry:read

The idempotency key is tenant-scoped and bound to a canonical request hash.
Reusing it with a different invoice, coding, period or date returns a conflict.
A second journal draft for the same invoice is rejected.

## Journal construction

The service uses only accounts explicitly selected in the approved coding:

1. Each approved subtotal allocation becomes a debit line.
2. A non-zero tax component becomes a debit line on the tax-component account
   explicitly selected by the accountant. This is not a VAT-recoverability
   decision or a tax calculation.
3. The supplier-payable account receives one credit for the invoice total.

The subtotal allocations must equal the invoice subtotal exactly. The tax
component and payable line must match the approved coding snapshots. All
accounts must still be active and belong to the same organization. The
organization functional currency must be configured and must match the invoice
currency; foreign-currency posting and FX conversion are not supported.

The caller must select an OPEN fiscal period and an entry date within its
boundaries. The journal is created with status DRAFT. Existing
JournalEntryService.post remains the only posting path and enforces the
separate journal creator / poster rule.

## Database guarantees

Migration 20261130_0044 adds a tenant-scoped source link with composite
foreign keys to the invoice, approved coding and journal entry. The insert
trigger rechecks source status, currency, amount snapshots, actor segregation,
period status/date, account ownership/activity, and exact journal-line
correspondence.

After the link is created:

- The source link cannot be updated or deleted.
- Journal header fields cannot be rewritten; only the normal DRAFT → POSTED
  and POSTED → REVERSED status transitions are allowed.
- Journal lines cannot be inserted, changed or deleted.
- The source link and journal audit events are written in the same database
  transaction as draft creation.

## Explicit boundaries

- No OHADA/SYSCOHADA account mapping is inferred.
- No VAT amount, deductibility, recoverability or tax rate is calculated.
- No FX rate or conversion is applied.
- No supplier payable balance or ledger posting is created while the journal
  remains DRAFT.
- The generated draft is source-locked. A dedicated void/correction lifecycle
  is not part of this first increment; do not create a journal draft until the
  approved coding, fiscal period and entry date have been reviewed.
- CI fixtures prove database mechanics only. They do not validate real
  supplier invoices or the accounting treatment selected by an organization.
