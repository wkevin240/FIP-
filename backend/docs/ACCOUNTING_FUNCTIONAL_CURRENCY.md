# Organization functional currency

FIP now supports a one-time organization functional-currency setting as a prerequisite for future invoice-to-ledger automation.

## API

- `GET /api/v1/accounting/organization-settings/functional-currency` reads the current setting.
- `PUT /api/v1/accounting/organization-settings/functional-currency` configures it once.

The value is trimmed and uppercased. The API and PostgreSQL accept exactly three uppercase ASCII letters. This is a syntax check only; it does not consult or certify an external currency registry.

## Configuration policy

- New organizations start with `functional_currency_code = NULL`.
- Existing organizations are not backfilled. Their historical journal currency is not inferred from invoice, bank-account or payment currencies.
- The setting can be configured only while the organization has no journal entries.
- Once configured, the value cannot be changed or cleared through the application or direct SQL.
- Repeating the same value is idempotent and does not append a duplicate audit event.
- Owners and administrators can configure the value. Accountants, managers and auditors can read it but cannot change it.
- Every first-time configuration is recorded in the organization AuditLog.

The organization row is locked while configuration is checked. Journal-entry inserts acquire the same organization-row lock at the PostgreSQL boundary. This serializes first-time configuration against concurrent journal creation: either the journal exists first and configuration is rejected, or configuration commits first and the journal insert follows it.

## Financial boundary

The setting does not create an account mapping, journal, ledger posting, exchange rate or tax treatment. It does not prove that any existing historical journal used this currency. Organizations with prior journal history remain unconfigured until a separately reviewed historical-currency migration process exists.

Supplier invoices whose currency differs from the configured functional currency must not be converted implicitly. Foreign-currency posting remains blocked until FIP has a versioned, approved exchange-rate source and a documented revaluation/realization policy.

This increment is infrastructure only. It does not yet create a journal entry from a supplier invoice and does not encode OHADA or Cameroon tax rules.

General journal creation is not yet blocked when this setting is NULL. This slice only prevents the functional currency from being assigned after journal history already exists. If an organization creates its first journal before configuring the setting, it remains unconfigured and cannot use this endpoint to assign a currency later. Future supplier-invoice-to-journal automation must fail closed for such an organization until a separately reviewed historical-currency migration is available.
