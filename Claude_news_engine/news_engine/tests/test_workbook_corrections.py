"""Workbook corrections of 2026-12-15 (docs/workbook-corrections-2026-12-15.md): the corrected claims stay corrected,
and every Kalshi-produced title is named in its own POC sheet. Reads the committed workbook (read-only)."""
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl")

from scripts import export_tier1_methodology as export  # noqa: E402
from webapp.tier1_market import MARKET_SERIES  # noqa: E402

KALSHI_ROWS = {   # sheet -> (row, title the Kalshi series produces)
    "POC_PPI_Leading_Indicators": (9, "PPI m/m"),
    "POC_NFP_Leading_Indicators": (9, "Non-Farm Employment Change"),
    "POC_FOMC_Rate_Decision": (7, "Federal Funds Rate"),
    "POC_GDP_Nowcast": (8, "Advance GDP q/q"),
    "POC_ISM_Manufacturing_PMI": (7, "ISM Manufacturing PMI"),
    "POC_Retail_Sales": (8, "Retail Sales m/m"),
}


@pytest.fixture(scope="module")
def workbook():
    return openpyxl.load_workbook(export.WORKBOOK_PATH)


def test_ppi_sheet_no_longer_claims_a_timing_lead_over_cpi(workbook) -> None:
    ppi = workbook["POC_PPI_Leading_Indicators"]
    assert "CPI is usually released before PPI" in ppi["C3"].value
    assert "11 of 12 cycles" in ppi["C3"].value
    assert "not a Tier 1 indicator" in ppi["A3"].value
    assert "no same-month timing lead" in ppi["C6"].value
    assert ppi["E6"].value.startswith("Guessing. There is no timing lead")
    text = export.render(export.WORKBOOK_PATH)
    for wrong in ("PPI is released before CPI", "release-timing lead is certain", "TIMING lead is Certain"):
        assert wrong not in text


def test_evidence_tags_match_what_the_sources_tested(workbook) -> None:
    assert workbook["POC_PPI_Leading_Indicators"]["E4"].value.startswith("Likely.")
    assert "REJECTED as a conversion rule" in workbook["POC_Core_PCE"]["E4"].value
    assert "Not yet tested against a real PCE print" not in workbook["POC_Core_PCE"]["A8"].value
    assert "tested on the unemployment rate, not on payrolls" in workbook["POC_NFP_Leading_Indicators"]["E2"].value


def test_august_2026_predictions_are_filled_in(workbook) -> None:
    log = workbook["Pending_Predictions_Log"]
    for cell in ("F2", "G2", "F3", "G3"):
        assert "TBD" not in log[cell].value, cell


def test_each_kalshi_title_is_named_in_its_sheet_and_never_certain(workbook) -> None:
    assert {title for _, title in KALSHI_ROWS.values()} == set(MARKET_SERIES)
    for sheet, (row, title) in KALSHI_ROWS.items():
        tier, indicator, mechanism, _, confidence = (workbook[sheet].cell(row, column).value for column in range(1, 6))
        assert tier == "Market-implied - live producer (owner decision 7)", sheet
        assert MARKET_SERIES[title].series_ticker in indicator and title in indicator, sheet
        assert mechanism and confidence == "Likely", sheet
