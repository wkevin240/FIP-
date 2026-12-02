from datetime import date
from decimal import Decimal

from pydantic import BaseModel


class CustomerReceivableAgingRow(BaseModel):
    customer_id: str
    customer_name: str
    currency_code: str
    current_amount: Decimal
    overdue_1_30_amount: Decimal
    overdue_31_60_amount: Decimal
    overdue_61_90_amount: Decimal
    overdue_90_plus_amount: Decimal
    total_amount: Decimal


class CustomerReceivableAgingResponse(BaseModel):
    as_of_date: date
    basis: str = "ISSUED customer invoices less active receipt allocations; currencies remain separate"
    rows: list[CustomerReceivableAgingRow]
