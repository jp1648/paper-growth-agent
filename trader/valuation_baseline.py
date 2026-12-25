"""Starting valuation built by code from filed facts, before any model is paid.

It supplies arithmetic and the filing pages a reviewer needs. It never approves an investment: the
growth, return and terminal figures are published rules, and every deterministic trade gate still applies.
"""

import re
from datetime import date, datetime
from itertools import pairwise

from .financials import valuation_components
from .models import dec

ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A"}
REQUIRED_RETURN = dec(".09")
FORECAST_YEARS = 10
MAX_PERIOD_AGE_DAYS = 460  # One year plus the longest ordinary annual filing delay.
TERMINAL_GROWTH = (dec(".02"), dec(".03"), dec(".035"))
GROWTH_CEILING = dec(".15")
# Spending only enough to replace worn assets cannot also fund rapid expansion.
REPLACEMENT_GROWTH_CEILING = dec(".05")
CFO = "NetCashProvidedByUsedInOperatingActivities"
CAPEX = "PaymentsToAcquirePropertyPlantAndEquipment"
CAPEX_WIDE = "PaymentsToAcquireProductiveAssets"
LEASED_EQUIPMENT = "PaymentsToAcquireEquipmentOnLease"
SHARES = "WeightedAverageNumberOfDilutedSharesOutstanding"
SBC = "ShareBasedCompensation"
SBC_EXPENSE = "AllocatedShareBasedCompensationExpense"
REVENUE = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues")
DEPRECIATION = ("DepreciationDepletionAndAmortization", "Depreciation")

# name: heading, words its body must contain, characters kept.
# A statement's first rows follow its heading at once, unlike a contents page that names it.
FIRST_ROWS = {
    "cash_flow_statement": r"net income|net earnings|profit of consolidated",
    "balance_sheet": r"cash and (?:cash equivalents|short-term investments)",
}
SECTIONS = {
    "cash_flow_statement": (
        r"cash flows?(?: statements?)?",
        ("net income|net earnings|profit of consolidated", "depreciation", "investing", "financing"),
        8000,
    ),
    "balance_sheet": (
        r"balance sheets?|financial position",
        ("total assets", "total liabilities", "accounts payable", "retained earnings", "common stock"),
        7000,
    ),
    "earnings_per_share": (
        r"(?:earnings|profit|income) per (?:common )?share",
        ("basic", "dilut", "weighted", "effect of|dilutive|preferred", "computation|computed|numerator"),
        4000,
    ),
    "stock_compensation": (
        r"(?:share|stock)-based compensation|stock award plans?|employee stock",
        ("unrecognized", "vest", "restricted stock", "weighted|average", "granted", "fair value"),
        9000,
    ),
    "liquidity": (
        r"liquidity(?: and capital resources)?|financial condition",
        (
            "capital expenditures|purchases of property|capital spending",
            "commercial paper|credit",
            "repurchase|dividend",
            "sufficient|adequate|access",
        ),
        9000,
    ),
}


def filing_sections(text, names=SECTIONS):
    """Find the substantive copy of each section; contents pages and passing mentions score low."""
    lower = text.lower()
    found = {}
    for name in names:
        heading, words, size = SECTIONS[name]
        best = (0, None)
        for match in re.finditer(heading, lower):
            start = max(0, match.start() - 100)
            body = lower[start : start + size]
            present = sum(bool(re.search(word, body)) for word in words)
            score = present * 10 + min(len(match.group()), 30) / 3  # Prefer a full heading.
            if name in FIRST_ROWS and re.search(FIRST_ROWS[name], body[:500]):
                score += 10 + min(len(re.findall(r"\d{1,3},\d{3}", body[:2500])), 40) / 4
            if present * 2 >= len(words) and score > best[0]:
                best = (score, start)
        if best[1] is not None:
            found[name] = (best[1], text[best[1] : best[1] + size])
    return found


def annual_history(source, cutoff):
    """Newest filed value of each annual fact, by fiscal year end."""
    facts = source["content"]["facts"]
    years = {}
    for tag, units in facts.items():
        for unit, records in units.items():
            for record in records:
                if (
                    unit not in {"USD", "shares"}
                    or record.get("form") not in ANNUAL_FORMS
                    or not record.get("start")
                    or not record.get("end")
                    or not record.get("filed")
                    or date.fromisoformat(record["filed"]) >= cutoff.date()
                ):
                    continue
                days = (date.fromisoformat(record["end"]) - date.fromisoformat(record["start"])).days
                if not 350 <= days <= 380:
                    continue
                row = years.setdefault(record["end"], {})
                if tag not in row or record["filed"] > row[tag]["filed"]:
                    row[tag] = record
    return dict(sorted(years.items()))


def first(row, tags):
    return next((dec(row[tag]["val"]) for tag in tags if tag in row), None)


def growth_rates(history):
    """Bear, base and bull growth from three years of reported revenue; one good year is not a trend."""
    revenue = [(end, first(row, REVENUE)) for end, row in history.items()]
    revenue = [(end, value) for end, value in revenue if value and value > 0][-4:]
    ends = [date.fromisoformat(end) for end, _ in revenue]
    if len(revenue) < 4 or any(not 350 <= (later - earlier).days <= 380 for earlier, later in pairwise(ends)):
        return None  # Filed facts can skip years; a gap must not be read as one year of growth.
    periods = len(revenue) - 1
    historical = (revenue[-1][1] / revenue[0][1]) ** (dec(1) / periods) - 1
    return {
        "historical_revenue_growth": str(historical.quantize(dec(".0001"))),
        "years_measured": periods,
        "rates": scenario_rates(historical, GROWTH_CEILING),
        "replacement_spending_rates": scenario_rates(historical, REPLACEMENT_GROWTH_CEILING),
    }


def scenario_rates(historical, ceiling):
    base = min(max(historical, dec(0)), ceiling)
    return [str(rate.quantize(dec(".0001"))) for rate in (base / 3, base, base * dec("1.5") + dec(".01"))]


def terminal_multiples():
    return [str(((1 + g) / (REQUIRED_RETURN - g)).quantize(dec(".01"))) for g in TERMINAL_GROWTH]


def share_base(source, period_end, cutoff):
    """Use one interim filing, retaining the higher of quarterly and YTD dilution."""
    facts = source["content"]["facts"]
    annual = dec(annual_history(source, cutoff)[period_end][SHARES]["val"])
    diluted, as_of = annual, period_end
    reason = f"Annual diluted average {annual}."

    def available(tag):
        return [
            r
            for r in facts.get(tag, {}).get("shares", [])
            if period_end <= r.get("end", "") <= r.get("filed", "") < cutoff.date().isoformat()
            and dec(r["val"]) > 0
        ]

    interim = [
        r
        for r in available(SHARES)
        if r.get("form") in {"10-Q", "10-Q/A"}
        and r.get("start", "") > period_end
        and re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", r.get("accn") or "")
        and 75 <= (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days <= 285
    ]
    if interim:
        latest = max(interim, key=lambda r: (r["end"], r["filed"]))
        same = [r for r in interim if (r["end"], r["filed"]) == (latest["end"], latest["filed"])]
        starts = {r["start"] for r in same}
        duration = (date.fromisoformat(latest["end"]) - date.fromisoformat(max(starts))).days
        counts = {dec(r["val"]) for r in same}
        if (
            duration <= 105
            and len({r["accn"] for r in same}) == 1
            and len({(r["start"], dec(r["val"])) for r in same}) == len(starts)
        ):
            diluted, as_of = max(counts), latest["end"]
            reason = f"Latest interim diluted counts through {as_of}: {', '.join(map(str, sorted(counts)))}. Use the highest, replacing annual {annual}. Reconcile legacy awards separately."
        else:
            reason += " Interim disclosure ambiguous or missing a quarter. Retain annual proxy."
    for tag in ("CommonStockSharesOutstanding", "EntityCommonStockSharesOutstanding"):
        points = [r for r in available(tag) if r["end"] >= as_of]
        if points:
            latest = max(points, key=lambda r: (r["end"], r["filed"]))
            floor = max(
                dec(r["val"]) for r in points if (r["end"], r["filed"]) == (latest["end"], latest["filed"])
            )
            diluted = max(floor, diluted)
            as_of = latest["end"]
            reason += f" Outstanding floor {floor} dated {as_of}."
    return diluted, as_of, reason


def investment_schedule(text, cutoff):
    """Read an explicit fiscal maturity table. Never spread a combined tail into perpetuity."""
    body = " ".join(text.split())
    header = re.search(
        r"Future commitments by fiscal year as of ([A-Z][a-z]+ [0-9]{1,2}, [0-9]{4}), were as follows: "
        r"Remainder of ([0-9]{4}(?: [0-9]{4}){1,9}) and thereafter Total \(In (millions|billions)\)",
        body,
        re.IGNORECASE,
    )
    if not header:
        return []
    try:
        stamp = datetime.strptime(header[1], "%B %d, %Y").date()
    except ValueError:
        return []
    years = list(map(int, header[2].split()))
    if (
        not 0 < (cutoff.date() - stamp).days <= 120
        or years != list(range(years[0], years[0] + len(years)))
        or years[0] not in (stamp.year, stamp.year + 1)
    ):
        return []
    rows = re.findall(
        r"\bEquity investments ((?:\$? ?(?:[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[—–-])(?: |$))+)",
        body[header.end() : header.end() + 1200],
        re.IGNORECASE,
    )
    if len(rows) != 1:
        return []
    amounts = [
        dec(0) if token in ("—", "–", "-") else dec(token)
        for token in rows[0].replace("$", "").replace(",", "").split()
    ]
    if len(amounts) != len(years) + 1 or amounts[-2] or sum(amounts[:-1]) != amounts[-1]:
        return []
    scale = 10 ** (9 if header[3].lower() == "billions" else 6)
    return [(i + 1, year, str(-amounts[i] * scale)) for i, year in enumerate(years) if amounts[i]]


def starting_requests(source, cutoff, passages):
    """Requests for the ordinary valuation tool, or the exact reason none can be built."""
    history = annual_history(source, cutoff)
    complete = [
        end
        for end, row in history.items()
        if CFO in row and SHARES in row and (CAPEX in row or CAPEX_WIDE in row)
    ]
    if not complete:
        return {
            "available": False,
            "reason": "No year has matching operating cash flow, capital spending and shares",
        }
    period = complete[-1]
    if (cutoff.date() - date.fromisoformat(period)).days > MAX_PERIOD_AGE_DAYS:
        return {"available": False, "reason": f"Latest complete annual facts end {period}, which is too old"}
    row = history[period]
    growth = growth_rates(history)
    if growth is None:
        return {"available": False, "reason": "Four consecutive years of reported revenue are not filed"}
    statement = passages.get("cash_flow_statement")
    refs = [source["id"], *([statement] if statement else [])]
    capex_tag = CAPEX if CAPEX in row else CAPEX_WIDE
    if capex_tag == CAPEX_WIDE and not statement:
        return {
            "available": False,
            "reason": "Capital spending uses a wider filed line and its statement page was not found",
        }
    if SBC not in row and SBC_EXPENSE not in row:
        return {"available": False, "reason": "Annual stock compensation is not filed as a structured fact"}
    shares, share_date, share_rationale = share_base(source, period, cutoff)
    cash, capex = dec(row[CFO]["val"]), dec(row[capex_tag]["val"])
    leased = dec(row[LEASED_EQUIPMENT]["val"]) if LEASED_EQUIPMENT in row else dec(0)
    compensation = dec(row[SBC if SBC in row else SBC_EXPENSE]["val"])
    depreciation = first(row, DEPRECIATION)
    cautions = []
    if leased:
        cautions.append(
            "Equipment bought for leasing is deducted too; a finance arm's lending and borrowing still need review."
        )
    zero = "Starting case leaves the reported amount unchanged; reviewer must test whether it recurs."

    def bridge(capex_delta, why):
        result = {
            "adjustments": [
                {"category": name, "annual_delta_usd": amount, "rationale": reason, "evidence_ids": refs}
                for name, amount, reason in (
                    ("cash_taxes", "0", zero),
                    ("working_capital", "0", zero),
                    ("capital_expenditure", str(capex_delta), why),
                    ("net_borrowing", "0", "Borrowing is not counted as recurring owner cash."),
                )
            ],
            "valuation_shares": str(shares),
            "share_base_date": share_date,
            "share_evidence_ids": [source["id"]],
            "share_rationale": share_rationale,
            "financing_and_claims": "Equity cash flow after interest. No net cash added or debt subtracted. Preferred, award and minority claims need review.",
        }
        if SBC not in row:
            result["compensation_source_tag"] = SBC_EXPENSE
            result["compensation_policy"] = {
                "annual_cash_usd": str(compensation),
                "rationale": "Future service is charged at the latest annual recognized expense.",
                "legacy_award_treatment": "Existing awards are reflected only through the diluted share count.",
                "evidence_ids": [source["id"]],
            }
        if capex_tag == CAPEX_WIDE:
            result["capital_expenditure_source"] = {
                "tag": CAPEX_WIDE,
                "rationale": "The company files its cash purchases of property and equipment under this line.",
                "evidence_ids": [statement],
            }
        return result

    cases = [
        (
            "capital spending as reported",
            -leased,
            "Deducts filed purchases of equipment for leasing." if leased else zero,
            growth["rates"],
        )
    ]
    if depreciation is not None and depreciation != capex + leased:
        cases.append(
            (
                "capital spending equal to depreciation",
                capex - depreciation,
                "Uses depreciation as a rough replacement cost; a favorable bound when reported spending is higher.",
                growth["replacement_spending_rates" if capex + leased > depreciation else "rates"],
            )
        )
    requests, skipped = [], []
    for label, delta, why, rates in cases:
        owner_cash = cash - capex + delta - compensation
        if owner_cash <= 0:
            skipped.append({"label": label, "owner_cash_flow_usd": str(owner_cash), "reason": "Not positive"})
            continue
        requests.append(
            {
                "label": label,
                "inputs": {
                    "financial_source_id": source["id"],
                    "financial_period_end": period,
                    "growth_rates": rates,
                    "discount_rate": str(REQUIRED_RETURN),
                    "terminal_multiples": terminal_multiples(),
                    "years": FORECAST_YEARS,
                    "normalization_bridge": bridge(delta, why),
                },
            }
        )
    trend = {
        end: {
            "revenue": str(first(values, REVENUE)),
            "operating_cash_flow": str(first(values, (CFO,))),
            "capital_spending": str(first(values, (CAPEX, CAPEX_WIDE))),
            "stock_compensation": str(first(values, (SBC, SBC_EXPENSE))),
            "depreciation": str(first(values, DEPRECIATION)),
        }
        for end, values in list(history.items())[-4:]
    }
    return {
        "available": bool(requests),
        **({} if requests else {"reason": "Owner cash flow is not positive in any tested case"}),
        "period_end": period,
        "share_basis": {
            "valuation_shares": str(shares),
            "date": share_date,
            "reason": share_rationale,
            "annual": str(row[SHARES]["val"]),
        },
        "growth": growth,
        "annual_history_usd": trend,
        "requests": requests,
        "not_valued": skipped,
        "cautions": cautions,
        "rules": (
            f"{REQUIRED_RETURN} required return, {FORECAST_YEARS} years, terminal growth "
            f"{'/'.join(map(str, TERMINAL_GROWTH))}; growth is one third of, equal to, and 1.5 times plus one point "
            f"of recent revenue growth, capped at {GROWTH_CEILING} before the bull step, or at "
            f"{REPLACEMENT_GROWTH_CEILING} when spending only replaces worn assets."
        ),
    }


def required_growth(inputs, multiple, price):
    """Constant growth that makes a saved calculation equal the price; None outside -50% to 100%."""

    def value(rate):
        annual, terminal = valuation_components(inputs, rate)
        return annual + terminal * dec(multiple)

    low, high = dec("-.5"), dec(1)
    if not value(low) <= price <= value(high):
        return None
    for _ in range(40):
        middle = (low + high) / 2
        if value(middle) < price:
            low = middle
        else:
            high = middle
    return str(high.quantize(dec(".0001")))


def price_check(calculations, price, selected=None):
    """Compare the price with saved values. Describes arithmetic; it does not permit an order."""
    if price is None or not calculations:
        return {"status": "no_calculation" if not calculations else "no_price", "cases": []}
    price = dec(price)
    cases = []
    for identifier, calculation in calculations.items():
        values = {name: dec(calculation[name + "_value"]) for name in ("bear", "base", "bull")}
        inputs = calculation["inputs"]
        case = {
            "calculation_id": identifier,
            "selected": identifier == selected,
            **{name: str(value) for name, value in values.items()},
            "price_position": "above_bull"
            if price > values["bull"]
            else "above_base"
            if price > values["base"]
            else "above_bear"
            if price > values["bear"]
            else "below_bear",
        }
        if not inputs.get("annual_operating_forecast"):
            case["growth_needed_for_price"] = required_growth(inputs, inputs["terminal_multiples"][1], price)
        cases.append(case)
    positions = {case["price_position"] for case in cases}
    if positions == {"above_bull"}:
        status = "price_above_every_tested_value"
    elif positions <= {"above_bull", "above_base"}:
        status = "price_above_every_base_value"
    elif positions <= {"above_bear", "below_bear"}:
        status = "price_at_or_below_every_base_value"
    else:
        status = "depends_on_the_chosen_case"
    return {"status": status, "price": str(price), "cases": cases}
