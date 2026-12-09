from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.supplier_payment import SupplierPaymentMethod
from app.schemas.supplier_payment import SupplierPaymentBankReconciliationEventResponse


class SupplierPaymentReconciliationBankTransactionStatus(BaseModel):
    id: str
    treasury_bank_account_id: str
    transaction_date: date
    amount: Decimal
    currency_code: str
    external_id: str
    reference: str | None

    @field_validator("currency_code", mode="before")
    @classmethod
    def normalize_currency_code(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("Currency code must be a string")
        value = value.strip().upper()
        if not value.isascii() or len(value) != 3 or not value.isalpha():
            raise ValueError("Currency code must be a three-letter ASCII code")
        return value

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentReconciliationLedgerLinkStatus(BaseModel):
    id: str
    reconciliation_event_id: str
    journal_entry_id: str
    journal_entry_status: Literal["DRAFT", "POSTED", "REVERSED"]
    link_sequence: int = Field(gt=0, strict=True)
    previous_link_id: str | None
    actor_id: str
    linked_at: datetime

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentReconciliationStatusResponse(BaseModel):
    organization_id: str
    supplier_payment_id: str
    supplier_id: str
    supplier_code_snapshot: str | None
    supplier_name_snapshot: str | None
    payment_reference: str
    payment_date: date
    amount: Decimal
    currency_code: str
    payment_method: SupplierPaymentMethod
    payment_reversed: bool
    status: Literal[
        "NOT_APPLICABLE",
        "UNMATCHED",
        "PROPOSAL_PENDING",
        "REJECTED",
        "CONFIRMED_NOT_LINKED",
        "LINKED_TO_POSTED_ENTRY",
        "LINKED_ENTRY_REVERSED",
        "REVERSED",
    ]
    bank_transaction: SupplierPaymentReconciliationBankTransactionStatus | None
    latest_event: SupplierPaymentBankReconciliationEventResponse | None
    latest_ledger_link: SupplierPaymentReconciliationLedgerLinkStatus | None

    @field_validator("currency_code", mode="before")
    @classmethod
    def normalize_currency_code(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("Currency code must be a string")
        value = value.strip().upper()
        if not value.isascii() or len(value) != 3 or not value.isalpha():
            raise ValueError("Currency code must be a three-letter ASCII code")
        return value

    @model_validator(mode="after")
    def validate_payment_method_status(self):
        is_bank_transfer = self.payment_method == SupplierPaymentMethod.BANK_TRANSFER
        if is_bank_transfer and self.status == "NOT_APPLICABLE":
            raise ValueError("Bank-transfer payments require a reconciliation status")
        if not is_bank_transfer and self.status != "NOT_APPLICABLE":
            raise ValueError("Non-bank payments cannot have a bank-reconciliation status")
        return self

    @model_validator(mode="after")
    def validate_status_evidence(self):
        event_required = self.status != "UNMATCHED" and self.status != "NOT_APPLICABLE"
        if event_required != (self.latest_event is not None):
            raise ValueError("Reconciliation status and latest event evidence are inconsistent")

        if self.latest_event is not None:
            if self.latest_event.organization_id != self.organization_id:
                raise ValueError("Reconciliation event belongs to a different organization")
            if self.latest_event.supplier_payment_id != self.supplier_payment_id:
                raise ValueError("Reconciliation event belongs to a different supplier payment")
            if self.bank_transaction is None or self.latest_event.bank_transaction_id != self.bank_transaction.id:
                raise ValueError("Reconciliation event and bank transaction identities do not match")

        transaction_required = event_required
        if transaction_required != (self.bank_transaction is not None):
            raise ValueError("Reconciliation event and bank transaction evidence are inconsistent")

        if self.bank_transaction is not None and self.bank_transaction.currency_code != self.currency_code:
            raise ValueError("Bank transaction and supplier payment currencies do not match")

        link_required = self.status in {
            "LINKED_TO_POSTED_ENTRY",
            "LINKED_ENTRY_REVERSED",
        }
        historical_link_allowed = self.status == "REVERSED"
        if link_required and self.latest_ledger_link is None:
            raise ValueError("Linked reconciliation status requires ledger-link evidence")
        if not link_required and not historical_link_allowed and self.latest_ledger_link is not None:
            raise ValueError("This reconciliation status cannot carry ledger-link evidence")

        expected_event_type = {
            "PROPOSAL_PENDING": "PROPOSED",
            "REJECTED": "REJECTED",
            "CONFIRMED_NOT_LINKED": "CONFIRMED",
            "LINKED_TO_POSTED_ENTRY": "CONFIRMED",
            "LINKED_ENTRY_REVERSED": "CONFIRMED",
            "REVERSED": "REVERSED",
        }.get(self.status)
        if self.latest_event is not None and self.latest_event.event_type != expected_event_type:
            raise ValueError("Reconciliation status does not match the latest event type")

        if self.latest_ledger_link is not None:
            linked_entry_status = self.latest_ledger_link.journal_entry_status
            if self.status == "LINKED_TO_POSTED_ENTRY" and linked_entry_status != "POSTED":
                raise ValueError("A posted-link status requires a POSTED journal entry")
            if self.status in {"LINKED_ENTRY_REVERSED", "REVERSED"} and linked_entry_status != "REVERSED":
                raise ValueError("A reversed-link status requires a REVERSED journal entry")

            expected_link_event_id = (
                self.latest_event.previous_event_id
                if self.status == "REVERSED"
                else self.latest_event.id
            )
            if self.latest_ledger_link.reconciliation_event_id != expected_link_event_id:
                raise ValueError("Ledger-link evidence does not belong to the active confirmation event")

        if self.payment_reversed and self.status in {
            "PROPOSAL_PENDING",
            "CONFIRMED_NOT_LINKED",
            "LINKED_TO_POSTED_ENTRY",
            "LINKED_ENTRY_REVERSED",
        }:
            raise ValueError("A reversed payment cannot retain an active reconciliation")

        return self

    model_config = ConfigDict(extra="forbid")
