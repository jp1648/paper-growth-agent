"""The whole product without AI: SEC response, code valuation, reports, gates, next open, order.

Company numbers are filed public facts. Filing pages, analysts, prices and the broker are scripted.
The scripted lead always asks to buy, so every refusal below is made by code.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from trader.config import Security
from trader.diagnose import diagnose, load_run, render
from trader.evidence import EvidenceProvider
from trader.models import dec, dumps
from trader.research import build_graph
from trader.research_team import DeepResearchTeam, ResearchDesk
from trader.runner import Runner

COMPANIES = json.loads((Path(__file__).parent / "fixtures" / "company-facts.json").read_text())
PRICES = {"AAPL": "327.67", "AMZN": "250.92", "PG": "171.89", "CAT": "528.68", "MSFT": "422.34"}
CLAIMS = ("common_shares", "preferred_or_convertible", "legacy_awards", "noncontrolling_interests")
PAGES = (
    "Contents: Consolidated Statements of Cash Flows 36 Consolidated Balance Sheets 34 "
    + "Business overview. " * 60
    + "Consolidated Balance Sheets Cash and cash equivalents $ 10,000 Total assets 50,000 Accounts payable 5,000 "
    "Total liabilities 20,000 Common stock 1,000 Retained earnings 29,000 "
    + "Accounting policy. "
    * 60
    + "Consolidated Statements of Cash Flows Net income $ 9,000 Depreciation 2,000 Investing activities (3,000) "
    "Financing activities (4,000) "
    + "Segment note. " * 60
    + "Earnings per share computation: basic 100 weighted average shares; effect of dilutive awards 2 "
    + "Other note. " * 60
    + "Stock-based compensation: restricted stock units granted at fair value vest over four years; "
    "unrecognized cost is recognized over a weighted average of two years. "
    + "Tax note. " * 60
    + "Liquidity and capital resources: cash is sufficient for capital expenditures, dividends and commercial paper. "
)


class Analysts(BaseChatModel):
    """Fixed answers. Uses only what code hands over, so no analyst needs a tool call."""

    desks: list
    critic_gap: bool = False
    open_claim: str | None = None
    choose: int | None = 0

    @property
    def _llm_type(self):
        return "offline-rehearsal"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        desk = self.desks[-1]
        schema = kwargs["response_format"]["json_schema"]["name"]
        pages = list(desk.starting_valuation["sections"].values())
        refs = pages[:1] or list(desk.sources)[:1]
        waiting = [r for r in ("business", "catalysts", "valuation", "adversarial") if r not in desk.reports]
        if schema == "Decision" and waiting:
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {"subagent_type": waiting[0], "description": "Investigate"},
                        "id": waiting[0],
                        "type": "tool_call",
                    }
                ],
            )
        else:
            message = AIMessage(content=json.dumps(getattr(self, schema.lower())(desk, refs, pages)))
        message.usage_metadata = {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200}
        return ChatResult(generations=[ChatGeneration(message=message)])

    def research(self, desk, refs, pages):
        return {
            "business_quality": "Scripted",
            "growth_evidence": "Scripted",
            "financial_health": "Scripted",
            "contrary_evidence": [],
            "evidence_ids": refs,
            "missing_information": [],
        }

    def catalysts(self, desk, refs, pages):
        return {
            "developments": [],
            "catalyst_timeline": [],
            "why_now": "Scripted",
            "thesis_development": "Scripted",
            "monitoring_triggers": [],
            "requires_deeper_review": True,
            "evidence_ids": refs,
            "missing_information": [],
        }

    def valuation(self, desk, refs, pages):
        starting = desk.starting_valuation["calculations"]
        chosen = starting[self.choose] if self.choose is not None and starting else None
        cited = sorted(
            {*refs, *(i for ids in (chosen or {}).get("required_evidence", {}).values() for i in ids)}
        )
        return {
            "calculation_id": chosen and chosen["calculation_id"],
            **{k: chosen and chosen[k] for k in ("bear_value", "base_value", "bull_value")},
            "method": "Scripted",
            "assumptions": [],
            "sensitivity": "Scripted",
            "margin_of_safety": "Scripted",
            "evidence_ids": cited,
            "normalization_review": {
                "claims_coverage": {
                    name: {
                        "status": "unread" if name == self.open_claim else "supported_conditional_treatment",
                        "evidence_ids": [] if name == self.open_claim else refs,
                        "as_of_date": "2026-09-30",
                        "treatment_or_gap": "Scripted",
                    }
                    for name in CLAIMS
                },
                "cash_flow_basis": "Scripted",
                "debt_and_cash": "Scripted",
                "dilution_and_sbc": "Scripted",
                "nonrecurring_items": "Scripted",
                "unresolved_material_gaps": False,
                "evidence_ids": refs,
            },
        }

    def critique(self, desk, refs, pages):
        return {
            "objections": ["Scripted"],
            "thesis_breakers": [],
            "unresolved_material_gaps": self.critic_gap,
            "conclusion": "Scripted",
            "evidence_ids": refs,
        }

    def decision(self, desk, refs, pages):
        saved = json.loads((Path(__file__).parent / "fixtures" / "decision.json").read_text())
        return {
            **saved,
            "symbol": desk.context["symbol"],
            "quantity": "1",
            "limit_price": desk.reference_price(),
            "next_review": "2027-01-10T15:00:00Z",
            "evidence_ids": refs,
        }


@pytest.fixture
def rehearse(env, monkeypatch):
    """Research one company at 10 PM, then run the next open. Returns the diagnosis and broker."""
    service, broker, data = env
    desks = []
    prepare = ResearchDesk.prepare

    def captured(desk, acquire=None):
        desks.append(desk)
        return prepare(desk, acquire)

    monkeypatch.setattr(ResearchDesk, "prepare", captured)

    def run(symbol, price, *, facts=None, pages=PAGES, **script):
        company = COMPANIES[symbol]
        facts = facts or company["facts"]
        cfg = service.cfg
        cfg.universe = {symbol: Security(sector="Technology", cik=str(company["cik"]))}
        cfg.sec_user_agent = "offline test@example.com"
        cfg.overnight_research_hour = 22
        cfg.max_spread_fraction = dec("1")
        cfg.input_cost_per_million = cfg.output_cost_per_million = dec("1")
        data.ask, data.bid = dec(price), dec(price) - dec("0.01")
        monkeypatch.setattr(data, "session_close", lambda *_: dec(price))
        filing = company["annual_filing"]

        def respond(url):
            if "companyfacts" in url:
                body = {"cik": company["cik"], "entityName": company["entityName"], "facts": facts}
            elif "submissions" in url:
                recent = {k: [v] for k, v in {**filing, "form": "10-K"}.items()}
                body = {"cik": company["cik"], "name": company["entityName"], "filings": {"recent": recent}}
            elif url.endswith("index.json"):
                body = {"directory": {"item": [{"name": filing["primaryDocument"]}]}}
            else:
                return httpx.Response(200, text="<p>" + pages + "</p>")
            return httpx.Response(200, json=body)

        provider = EvidenceProvider(cfg, service.store, data)
        monkeypatch.setattr(provider, "request", respond)
        analysts = Analysts(desks=[], **script)
        analysts.desks = desks  # Shared, so answers can use the desk built by this run.
        team = DeepResearchTeam(cfg, service.store, provider, analysts)
        runner = Runner(service, build_graph(service, team))

        def at(stamp, is_open=False):
            moment = datetime.fromisoformat(stamp).replace(tzinfo=ZoneInfo("America/New_York"))
            for module in (
                "models", "service", "alpaca", "research", "reports", "runner", "spending", "evidence", "research_team"
            ):  # fmt: skip
                monkeypatch.setattr(f"trader.{module}.now", lambda: moment)
            broker.at, broker.open, data.at = moment, is_open, moment
            broker.raw_account["balance_asof"] = (moment.date() - timedelta(days=1)).isoformat()

        service.store.put("2026-12-16:postclose", {"status": "complete"}, "job")
        at("2026-12-16T22:01")
        runner.tick()
        assert broker.submits == 0  # Nothing is ordered while the market is closed.
        at("2026-12-17T09:31", is_open=True)
        runner.tick()
        saved = load_run(cfg.database, symbol=symbol)
        return diagnose(saved, cfg), broker, desks[-1]

    return run


def step(report, name):
    return next(s for s in report["steps"] if s["step"] == name)


@pytest.mark.parametrize("symbol", sorted(COMPANIES))
def test_every_company_finishes_with_a_clear_no_at_its_real_price(rehearse, symbol):
    report, broker, desk = rehearse(symbol, PRICES[symbol])
    assert report["conclusion"] == "do_not_buy" and broker.submits == 0
    assert len(desk.starting_valuation["sections"]) == 5
    for name in (
        "evidence",
        "starting valuation",
        "calculations repeat",
        "chosen valuation",
        "ownership claims",
    ):
        assert step(report, name)["status"] == "pass", render(report)
    assert step(report, "decision")["vetoes"] and "purchase limit" in step(report, "decision")["vetoes"][0]
    assert desk.budget.tools == 4  # Delegations only: the filing pages cost no analyst call.


@pytest.mark.parametrize("symbol", sorted(COMPANIES))
def test_every_company_is_bought_at_the_open_when_cheap_enough(rehearse, symbol):
    report, broker, _ = rehearse(symbol, "40.00")
    assert report["conclusion"] == "buy", render(report)
    assert broker.submits == 1 and next(iter(broker.orders.values()))["symbol"] == symbol
    assert step(report, "execution")["detail"] == "submitted"


@pytest.mark.parametrize(
    ("script", "failed"),
    [
        ({"critic_gap": True}, "critic"),
        ({"open_claim": "legacy_awards"}, "ownership claims"),
        ({"choose": None}, "chosen valuation"),
    ],
)
def test_each_open_gap_blocks_a_cheap_stock_and_is_named(rehearse, script, failed):
    report, broker, _ = rehearse("PG", "40.00", **script)
    assert broker.submits == 0
    assert report["first_problem"] == failed
    assert report["conclusion"] == ("unfinished" if failed == "chosen valuation" else "blocked")


def test_missing_filed_facts_are_explained_and_never_guessed(rehearse):
    facts = json.loads(dumps(COMPANIES["PG"]["facts"]))
    for tag in ("ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"):
        del facts["us-gaap"][tag]
    report, broker, _ = rehearse("PG", "40.00", facts=facts)
    assert broker.submits == 0 and report["conclusion"] == "unfinished"
    assert "stock compensation" in step(report, "starting valuation")["detail"]


def test_a_crashed_run_shows_its_error(rehearse):
    report, broker, _ = rehearse("PG", "40.00", choose=9)
    assert report["conclusion"] == "unfinished" and broker.submits == 0
    assert "IndexError" in step(report, "run finished")["detail"]


def test_unrecognized_filing_layout_is_reported_not_fatal(rehearse):
    report, _, desk = rehearse("PG", PRICES["PG"], pages="No recognizable statements here.")
    assert len(step(report, "filing pages")["gaps"]) >= 5
    assert desk.starting_valuation["available"]


def test_price_rising_above_value_before_the_open_stops_the_order(rehearse, env, monkeypatch):
    service, _, _ = env
    original = service.execute

    def reprice(decision, key, evidence=None, **kwargs):
        result = service.store.get(key, "research_result")
        result["valuation"]["base_value"] = "39.00"
        service.store.put(key, result, "research_result")
        return original(decision, key, evidence, **kwargs)

    monkeypatch.setattr(service, "execute", reprice)
    report, broker, _ = rehearse("PG", "40.00")
    assert broker.submits == 0
    assert any("purchase limit" in reason for reason in step(report, "execution")["reasons"])
