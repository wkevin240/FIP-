from decimal import Decimal

import pytest

from app.services.treasury.bank_statement_import_service import BankStatementImportService

HEADER = "external_id,transaction_date,value_date,amount,description,reference\n"


def csv_content(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows) + "\n").encode("utf-8")


def test_parser_normalizes_signed_amounts_and_preserves_source_identity():
    content = csv_content(
        'BANK-001,2026-11-28,2026-11-29,125.50,"Customer, transfer",REF-1',
        "BANK-002,2026-11-28,,-25.00,Bank fee,",
    )

    rows = BankStatementImportService._parse_rows(content)

    assert len(rows) == 2
    assert rows[0]["amount"] == Decimal("125.50")
    assert rows[0]["description"] == "Customer, transfer"
    assert rows[0]["reference"] == "REF-1"
    assert rows[1]["amount"] == Decimal("-25.00")
    assert rows[1]["value_date"] is None
    assert len(rows[0]["row_hash"]) == 64
    assert rows[0]["row_hash"] != rows[1]["row_hash"]


def test_parser_accepts_redundant_trailing_decimal_zero_without_rounding():
    rows = BankStatementImportService._parse_rows(
        csv_content("BANK-001,2026-11-28,,1.230,Collection,")
    )
    assert rows[0]["amount"] == Decimal("1.23")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "must not be empty"),
        (b"\xff\xfe", "UTF-8"),
        (b"external_id,amount\nA,10\n", "header must be exactly"),
        (HEADER.encode(), "at least one transaction"),
        (csv_content("DUP,2026-11-28,,10.00,One,", "DUP,2026-11-29,,10.00,Two,"), "duplicate external_id"),
        (csv_content("A,2026-02-30,,10.00,Invalid date,"), "invalid date or amount"),
        (csv_content("A,2026-11-28,,NaN,Not finite,"), "invalid date or amount"),
        (csv_content("A,2026-11-28,,Infinity,Not finite,"), "invalid date or amount"),
        (csv_content("A,2026-11-28,,0,Zero amount,"), "non-zero"),
        (csv_content("A,2026-11-28,,1.234,Too precise,"), "without rounding"),
        (csv_content("A,2026-11-28,,100.00,,"), "requires external_id and description"),
        (HEADER.encode() + b"A,2026-11-28,,100.00,Description\n", "column count"),
        (csv_content("A,2026-11-28,,100.00,Description,\n\n"), "column count"),
    ],
)
def test_parser_rejects_invalid_statement_rows(content: bytes, message: str):
    with pytest.raises(ValueError, match=message):
        BankStatementImportService._parse_rows(content)


def test_parser_rejects_file_over_size_limit():
    content = b"x" * (BankStatementImportService.MAX_CONTENT_BYTES + 1)
    with pytest.raises(ValueError, match="5 MiB"):
        BankStatementImportService._parse_rows(content)


def test_parser_rejects_more_than_ten_thousand_rows():
    rows = [
        f"TX-{index},2026-11-28,,1.00,Movement,"
        for index in range(BankStatementImportService.MAX_ROWS + 1)
    ]
    with pytest.raises(ValueError, match="10000 row limit"):
        BankStatementImportService._parse_rows(csv_content(*rows))
