from datetime import UTC, datetime

import pytest

from trader.evidence import recent_and_annual
from trader.models import dec
from trader.screen import baseline_valuation

AT = datetime(2026, 12, 16, tzinfo=UTC)
CFO, CAPEX = "NetCashProvidedByUsedInOperatingActivities", "PaymentsToAcquirePropertyPlantAndEquipment"
SHARES, REVENUE = "WeightedAverageNumberOfDilutedSharesOutstanding", "Revenues"


def annual(value, year=2025, filed="2026-02-01", form="10-K"):
    return {
        "start": f"{year}-01-01",
        "end": f"{year}-12-31",
        "val": value,
        "filed": filed,
        "form": form,
        "accn": "0000000001-26-000001",
    }


def source(**changes):
    facts = {
        CFO: {"USD": [annual(1200)]},
        CAPEX: {"USD": [annual(100)]},
        "ShareBasedCompensation": {"USD": [annual(100)]},
        SHARES: {"shares": [annual(100)]},
        REVENUE: {"USD": [annual(1210), annual(1000, 2023)]},
        "EntityCommonStockSharesOutstanding": {"shares": [{"end": "2026-10-30", "val": 98}]},
    }
    facts.update(changes)
    return {
        "id": "sec-1",
        "source": "SEC EDGAR",
        "content": {"facts": {k: v for k, v in facts.items() if v is not None}},
    }


def test_baseline_deducts_stock_pay_and_orders_its_cases():
    result = baseline_valuation(source(), "150", AT)
    assert result["available"] and dec(result["owner_cash_per_share"]) == 10
    assert dec(result["revenue_growth"]).quantize(dec(".01")) == dec(".10")
    bear, base, bull = (dec(result[k]) for k in ("bear_value", "base_value", "bull_value"))
    # No growth, 9% discount, 12 times year-five cash: 10 * 3.88965 + 120 / 1.09**5.
    assert bear == dec("116.89") and bear < base < bull
    assert dec(result["value_to_price"]) == (base / 150).quantize(dec(".01"))


@pytest.mark.parametrize(
    "changes,price,reason",
    [
        ({CFO: {"USD": [annual(150)]}}, "150", "does not exceed"),
        ({CFO: None}, "150", "No recent annual"),
        ({CFO: {"USD": [annual(1200, 2012)]}}, "150", "No recent annual"),
        (
            {"EntityCommonStockSharesOutstanding": {"shares": [{"end": "2026-10-30", "val": 2500}]}},
            "6",
            "share count",
        ),
        ({}, "40", "implausibly cheap"),
        ({"ShareBasedCompensation": None}, "150", "stock compensation"),
    ],
)
def test_baseline_refuses_figures_it_cannot_trust(changes, price, reason):
    result = baseline_valuation(source(**changes), price, AT)
    assert result["available"] is False and reason in result["reason"]
    assert "base_value" not in result


def test_quarterly_reports_cannot_push_out_the_annual_figures():
    quarters = [
        {
            "end": f"2026-0{m}-30",
            "start": "2026-01-01",
            "val": m,
            "filed": f"2026-{m + 1:02}-15",
            "form": "10-Q",
        }
        for m in (4, 6, 9)
        for _ in range(4)
    ]
    years = [annual(y, y, f"{y + 1}-02-01") for y in range(2019, 2026)]
    kept = recent_and_annual([*years, *quarters], "2026-12-16")
    assert len(kept) == 16 and sum(r["form"] == "10-Q" for r in kept) == 12
    assert [r["val"] for r in kept if r["form"] == "10-K"] == [2025, 2024, 2023, 2022]
    assert recent_and_annual(years, "2026-02-01")[0]["val"] == 2024  # Filed today is not yet usable.
