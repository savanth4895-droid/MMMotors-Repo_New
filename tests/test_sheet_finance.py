"""Finance column (S) of the Google Sheet copy."""
import pytest

from common import _sheet_cells


@pytest.mark.parametrize("sale, expected", [
    ({"finance_type": "cash", "financier": "L&T Finance Ltd"}, "L&T"),  # what the form saves
    ({"financier": "l & t"}, "L&T"),
    ({"financier": "Jana Small Finance Bank"}, "Jana"),
    ({"financier": "TVS Credit Services"}, "TVS Credit"),
    ({"financier": "Muthoot Capital"}, "Muthoot"),
    ({"financier": "BAJAJ FINANCE"}, "Bajaj"),
    ({"financier": "Shri Ram Finance"}, "Shriram"),
    ({"financier": "HDB Financial"}, "HDB"),
    ({"financier": "IDFC First Bank"}, "IDFC"),
    ({"financier": "Tata Capital Ltd"}, "TATA CAPITAL"),
    ({"financier": " HDFC "}, "HDFC"),                 # not in the dropdown (and not HDB): full name
    ({"finance_type": "cash", "financier": ""}, "Cash"),
    ({"financier": "cash"}, "Cash"),
    ({"finance_type": "loan"}, "loan"),
    ({}, "Cash"),
])
def test_finance_column(sale, expected):
    assert _sheet_cells(sale)["S"] == expected
