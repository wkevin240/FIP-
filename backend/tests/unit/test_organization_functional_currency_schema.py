import pytest
from pydantic import ValidationError

from app.schemas.accounting.organization_settings import FunctionalCurrencyConfigure


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("xaf", "XAF"),
        (" XAF ", "XAF"),
        ("eur", "EUR"),
    ],
)
def test_functional_currency_code_is_trimmed_and_uppercased(raw: str, expected: str) -> None:
    assert FunctionalCurrencyConfigure(currency_code=raw).currency_code == expected


@pytest.mark.parametrize("raw", ["", "X", "US", "123", "XAF!", "XAF " * 2])
def test_functional_currency_code_rejects_non_three_letter_values(raw: str) -> None:
    with pytest.raises(ValidationError):
        FunctionalCurrencyConfigure(currency_code=raw)
