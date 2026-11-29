# Customer invoice intake boundary

This increment records a customer invoice as a tenant-scoped source document and supports a controlled `DRAFT -> ISSUED` transition.

## Lifecycle

- Draft invoices may be created and edited by users with the matching customer-invoice permission.
- Issuance is an explicit action. The invoice creator cannot issue their own invoice.
- Issued invoices are immutable through this API. Corrections require a future credit-note workflow.
- Invoice number uniqueness is enforced within an organization.
- A composite customer foreign key prevents an invoice from referencing a customer in another organization.
- Material changes are appended to the tenant audit chain in the same transaction as the invoice mutation.

## Financial boundary

The API stores the provided subtotal, tax amount, total and three-letter currency code. It verifies `total = subtotal + tax` and date ordering. It does not calculate tax, validate a tax rate or currency against an authoritative registry, infer exchange rates, or calculate an outstanding balance. `ISSUED` means the source invoice was issued in FIP, not that accounting recognition has been posted or legally certified.

## Accounting recognition

After issuance, a user with `journal_entry:create` can call `POST /api/v1/customer-invoices/{invoice_id}/accounting-entry` and explicitly provide:
- the open fiscal period;
- the receivable account;
- the revenue account;
- the tax payable account when the invoice tax amount is greater than zero.

FIP creates a **draft** journal entry: debit receivables for the invoice total, credit revenue for the subtotal, and credit tax payable for the tax amount. The three account selections are supplied by the organization; FIP does not guess OHADA account codes or tax treatment. The journal service validates that accounts belong to the tenant, are active, and that the entry date falls within the selected open period. Its deterministic idempotency key prevents duplicate recognition entries for the same invoice. A different authorized user must still post the journal entry through the normal journal-entry posting workflow before it reaches the ledger. The accounting-entry endpoint does not itself post or create ledger postings.

Example request (replace the identifiers with IDs from the same organization):

```http
POST /api/v1/customer-invoices/{invoice_id}/accounting-entry
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "fiscal_period_id": "<open_fiscal_period_id>",
  "receivable_account_id": "<receivable_account_id>",
  "revenue_account_id": "<revenue_account_id>",
  "tax_account_id": "<tax_payable_account_id>"
}
```

The response is a `DRAFT` journal entry. A different user with `journal_entry:post` permission must call `POST /api/v1/accounting/journal-entries/{entry_id}/post`. Only after that succeeds are ledger postings created.

**Currency limitation:** journal lines currently store amounts without a currency dimension or exchange-rate conversion. This workflow must only be used after the operator independently confirms that invoice amounts are already expressed in the organization's accounting currency. FIP does not currently store or validate an organization's base currency, and foreign-currency valuation and exchange differences are not implemented.

Endpoints are under `/api/v1/customer-invoices`: create, list/filter, read, update a draft, and issue a draft. The invoice lifecycle permissions are granted to owners, admins and accountants; managers and auditors have read access.

