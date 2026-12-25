"""Explain one saved research run step by step, in code only: no model, broker, network or ledger write."""

import json
import sqlite3
from collections import Counter
from pathlib import Path

from .config import ScenarioWeights
from .financials import valuation_diagnostics
from .models import ZERO, dec, dt, dumps
from .purchase import bear_comparisons, earlier_flags, price_test, stress_summary, without_earlier_flags
from .valuation_baseline import price_check


def latest_valuations(database, count):
    """Select completed decisions in journal order without opening a writable store."""
    if count < 1:
        raise ValueError("Use a positive valuation count")
    with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True) as db:
        keys = db.execute(
            """
            SELECT json_extract(body,'$.run_key') FROM journal
            WHERE kind='research_decision' AND scope=(
                SELECT json_extract(body,'$.id') FROM documents
                WHERE scope='global' AND kind='state' AND key='active'
            ) AND json_extract(body,'$.valuation.base_value') IS NOT NULL
            ORDER BY sequence DESC LIMIT ?
        """,
            (count,),
        ).fetchall()
    if not keys:
        raise ValueError("No completed valuations in the active experiment")
    return [load_run(database, run_key=key) for (key,) in keys]


def cash_flow_audit(chosen, price):
    """Show the normalized owner cash bridge and the reliance on terminal value."""
    bridge = chosen.get("normalization_bridge")
    if not bridge:
        return None
    inputs = chosen["inputs"]
    assumptions = bridge["assumptions"]
    changes = {
        r["category"]: r["annual_delta_usd"] for r in assumptions["adjustments"] if dec(r["annual_delta_usd"])
    }
    starting = dec(bridge["historical_cfo_less_capex_usd"])
    compensation = dec(bridge.get("future_compensation_cash_usd", bridge["sbc_expense_equivalent_usd"]))
    cash = starting - compensation + sum(map(dec, changes.values()), ZERO)
    shares = dec(assumptions["valuation_shares"])
    return {
        "period": inputs["financial_period_end"],
        "historical_after_capex": str(starting),
        "compensation": str(compensation),
        "annual_changes": changes,
        "owner_cash": str(cash),
        "shares": str(shares),
        "per_share": inputs["cash_flow_per_share"],
        "reconciles": cash == dec(bridge["bridged_equity_cash_flow_usd"])
        and shares > 0
        and (cash / shares).quantize(dec(".000001")) == dec(inputs["cash_flow_per_share"]),
        "finite_payments": [
            (r["year"], r["amount_usd"]) for r in inputs.get("finite_cash_adjustments") or []
        ],
        "terminal_fractions": [
            r["terminal_value_fraction"] for r in valuation_diagnostics(inputs, price)["rows"]
        ]
        if price and dec(price) > 0
        else None,
    }


def load_run(database, *, run_key=None, symbol=None):
    """Read a run through a read-only connection, so a live ledger cannot be changed by diagnosis."""
    with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True, timeout=30) as db:
        if run_key is None:
            row = db.execute(
                "SELECT key FROM documents WHERE kind='research_audit' AND json_extract(body,'$.symbol')=? "
                "ORDER BY rowid DESC LIMIT 1",
                (symbol,),
            ).fetchone()
            if row is None:
                raise ValueError(f"No saved research for {symbol}")
            run_key = row[0]
        saved = {
            kind: json.loads(body)
            for kind, body in db.execute(
                "SELECT kind,body FROM documents WHERE key=? AND kind IN ('research_result','research_audit')",
                (run_key,),
            )
        }
        if not saved:
            raise ValueError(f"No saved research for run {run_key}")
        owner = (saved.get("research_audit") or {}).get("symbol") or saved["research_result"]["decision"][
            "symbol"
        ]
        thesis = db.execute(
            "SELECT body FROM documents WHERE kind='thesis' AND key=? "
            "AND json_extract(body,'$.run_key')=? LIMIT 1",
            (owner, run_key),
        ).fetchone()
        errors = db.execute(
            "SELECT json_extract(body,'$.error') FROM journal WHERE kind='error' "
            "AND json_extract(body,'$.run_key')=? ORDER BY sequence",
            (run_key,),
        ).fetchall()
        if errors:
            saved["errors"] = [row[0] for row in errors]
        if thesis:
            saved["execution"] = json.loads(thesis[0]).get("execution")
    return {"run_key": run_key, **saved}


def replay(cfg, audit, cutoff):
    """Rebuild the starting valuation and repeat every saved calculation from saved sources."""
    from .research_team import Budget, ResearchDesk

    symbol = audit["symbol"]

    def desk():
        return ResearchDesk(
            cfg,
            None,
            {"symbol": symbol, "portfolio": {}, "run_key": "diagnosis"},
            {"symbol": symbol, "sources": audit["sources"]},
            Budget(cfg),
            None,
            evaluation_at=cutoff,
        )

    problem = None
    try:
        desk().verify_calculations(audit.get("calculations", {}))
    except (ValueError, TypeError, KeyError) as exc:
        problem = str(exc)[:300]
    baseline = desk()
    saved = next((b for k, b in audit.get("events", []) if k == "starting_valuation"), None)
    summary = baseline.build_starting_valuation((saved or {}).get("sections", {}))
    return problem, summary, baseline.calculations, saved


def diagnose(run, cfg):
    audit, result = run.get("research_audit") or {}, run.get("research_result") or {}
    sources = audit.get("sources") or (result.get("evidence") or {}).get("sources") or []
    audit = {**audit, "sources": sources}
    reports = audit.get("reports") or result.get("team_reports") or {}
    valuation, critique = reports.get("valuation") or {}, reports.get("adversarial") or {}
    decision = result.get("decision") or {}
    audit.setdefault("symbol", decision.get("symbol"))
    quote = audit.get("quote") or result.get("quote") or {}
    price = quote.get("ask") or (
        audit.get("research_reference") or result.get("research_reference") or {}
    ).get("price")
    stamps = [result.get("research_completed_at"), *(audit.get("team_report_times") or {}).values()]
    cutoff = max((s for s in stamps if s), key=dt, default=None)
    events = [(kind, body) for kind, body in audit.get("events", [])]
    steps = []

    def step(name, ok, detail, **extra):
        steps.append(
            {
                "step": name,
                "status": {True: "pass", False: "fail", None: "info"}[ok],
                "detail": detail,
                **extra,
            }
        )

    facts = [
        s
        for s in sources
        if s.get("source") == "SEC EDGAR" and isinstance(s.get("content"), dict) and "facts" in s["content"]
    ]
    step("evidence", bool(facts), f"{len(sources)} sources, {len(facts)} with structured company facts")
    calculations = audit.get("calculations") or result.get("calculations") or {}
    audit["calculations"] = calculations
    baseline, rebuilt, saved = {}, {}, None
    if facts:
        problem, baseline, rebuilt, saved = replay(cfg, audit, cutoff)
        pages = (saved or {}).get("sections", {})
        step(
            "filing pages",
            bool(pages) if saved else None,
            f"{len(pages)} key pages read by code" if saved else "Run predates code-read filing pages",
            gaps=(saved or {}).get("gaps", []),
        )
        check = price_check(rebuilt, price)
        step(
            "starting valuation",
            baseline["available"],
            "; ".join(
                f"{c['label']}: {c['bear_value']}/{c['base_value']}/{c['bull_value']}"
                for c in baseline["calculations"]
            )
            or baseline.get("reason", "No calculation"),
            price_comparison=check["status"],
            gaps=baseline["gaps"],
        )
        step(
            "calculations repeat",
            problem is None,
            problem or f"{len(calculations)} saved calculations give the same answer again",
        )
    if not result:
        step("run finished", False, "; ".join(run.get("errors", [])) or "No final result was saved")
    missing = [r for r in ("business", "catalysts", "valuation", "adversarial") if r not in reports]
    step("analyst reports", not missing, "Missing: " + ", ".join(missing) if missing else "All four returned")
    chosen = calculations.get(valuation.get("calculation_id"))
    step(
        "chosen valuation",
        chosen is not None,
        f"{valuation['bear_value']}/{valuation['base_value']}/{valuation['bull_value']}"
        if chosen
        else "The valuation analyst returned no calculation",
    )
    comparison = price_check(calculations, price, valuation.get("calculation_id"))
    step("price against value", None, comparison["status"], price=price, cases=comparison["cases"])
    # Recomputed with today's rule and settings, so an older run shows what it would decide now.
    earlier = earlier_flags(valuation, critique)
    test = price_test(
        *without_earlier_flags(valuation, critique), price, cfg, {source["id"] for source in sources}
    )
    if chosen:
        if cash := cash_flow_audit(chosen, price):
            step(
                "cash flow bridge",
                cash["reconciles"],
                f"Owner cash per share ${cash['per_share']} for {cash['period']}",
                cash_flow=cash,
            )
        rows = test["deductions"]
        taken = sum((dec(row["usd_per_share"]) for row in rows), ZERO)
        assumed = sum(not row["stated"] for row in rows)
        stress = stress_summary(test, valuation)
        warning = (
            f". Before margin, ${stress['remaining']} is below bear value ${valuation['bear_value']}. Check for overlapping scenarios."
            if stress.get("below_bear")
            else ""
        )
        scenarios = test.get("scenarios")
        basis = (
            f"weighted equity ${scenarios['expected_value']}"
            if scenarios
            else f"base ${test['base_value']}, less ${taken} for {len(rows)} risks ({assumed} at the standard allowance)"
        )
        prior = (result.get("price_test") or {}).get("limit")
        step(
            "most we may pay",
            test["limit"] is not None,
            f"${test['limit']} from {basis}, less the {float(cfg.buy_margin_of_safety):.0%} margin{warning}"
            if test["limit"] is not None
            else "No supported price",
            scenarios=scenarios,
            original_limit=prior,
            bear_comparisons=bear_comparisons(valuation, calculations),
            deductions=[f"${row['usd_per_share']} {row['from']}: {row['issue'][:90]}" for row in rows],
        )
    step("stops", not test["stops"], "; ".join(test["stops"]) or "Nothing rules a purchase out")
    if chosen and not test["stops"]:
        step(
            "price test",
            None,
            f"Price ${price} is at or below the limit: buy"
            if test["passes"]
            else f"Price ${price} is above the limit of ${test['limit']}: do not buy",
        )
    vetoes = [
        body.get("reason", kind)
        for kind, body in events
        if kind in {"research_veto", "adversarial_veto", "code_purchase_refused"}
    ]
    by_code = any(kind == "code_purchase" for kind, _ in events)
    step(
        "decision",
        bool(decision),
        decision.get("action", "No decision was saved")
        + (", made by code after the lead proposed to wait" if by_code else "")
        + (", decided under the earlier rules" if earlier else ""),
        vetoes=vetoes,
        critic_objections=critique.get("objections", [])[:4],
    )
    if run.get("execution"):
        execution = run["execution"]
        step(
            "execution",
            None,
            execution.get("status", "unknown"),
            reasons=execution.get("reasons") or execution.get("reason"),
        )
    tools = [body for kind, body in events if kind == "research_tool_result"]
    repeated = sum(
        count - 1
        for count in Counter((b["name"], b.get("arguments_hash")) for b in tools).values()
        if count > 1
    )
    cost = Counter()
    for kind, body in events:
        if kind == "model_cost" and body.get("estimated_usd") is not None:
            cost[body.get("stage", "unknown")] += float(body["estimated_usd"])
    step(
        "cost",
        not audit.get("stopped"),
        f"${float(audit.get('estimated_usd') or 0):.2f}, {audit.get('model_calls', 0)} model calls, "
        f"{audit.get('tool_calls', 0)} tool calls, {repeated} exact repeats",
        by_role={role: round(value, 2) for role, value in cost.most_common()},
        calls_by_role=dict(Counter(b["role"] for b in tools)),
    )
    blocked = [
        s["step"]
        for s in steps
        if s["status"] == "fail" and s["step"] not in {"filing pages", "starting valuation", "cost"}
    ]
    if not decision or chosen is None:
        conclusion = "unfinished"
    elif decision["action"] in {"BUY", "ADD"}:
        conclusion = "buy"
    elif decision["action"] in {"SELL", "REDUCE"}:
        conclusion = "sell"
    elif test["stops"]:
        conclusion = "stopped"
    elif test["passes"] and decision.get("exit_reason") != "thesis_invalid":
        conclusion = "would_buy_now"  # An older run, or a stock we only research.
    else:
        conclusion = "do_not_buy"
    return {
        "run_key": run.get("run_key"),
        "symbol": audit["symbol"],
        "conclusion": conclusion,
        "first_problem": blocked[0] if blocked else None,
        "steps": steps,
    }


def render(report):
    marks = {"pass": "ok  ", "fail": "FAIL", "info": "    "}
    lines = [
        f"{report['symbol']}  {report['conclusion'].replace('_', ' ')}  ({report['run_key'] or 'saved file'})"
    ]
    if report["first_problem"]:
        lines.append(f"First problem: {report['first_problem']}")
    for step in report["steps"]:
        lines.append(f"  {marks[step['status']]} {step['step']}: {step['detail']}")
        for key in (
            "price_comparison",
            "gaps",
            "deductions",
            "bear_comparisons",
            "original_limit",
            "scenarios",
            "cash_flow",
            "vetoes",
            "reasons",
            "critic_objections",
            "by_role",
            "calls_by_role",
        ):
            if step.get(key):
                lines.append(
                    f"         {key.replace('_', ' ')}: {dumps(step[key]) if not isinstance(step[key], str) else step[key]}"
                )
    return "\n".join(lines)


def main(args, cfg):
    if args.weights:
        downside, base, upside = args.weights
        cfg = cfg.model_copy(
            update={"scenario_weights": ScenarioWeights(downside=downside, base=base, upside=upside)}
        )
    if args.last is not None:
        runs = latest_valuations(cfg.database, args.last)
    elif args.input:
        saved = json.loads(Path(args.input).read_text())
        runs = (
            [{"run_key": None, **saved}]
            if "research_audit" in saved or "research_result" in saved
            else [{"run_key": None, **run} for run in saved.values()]
        )
    else:
        symbols = [args.symbol] if args.symbol else list(cfg.research_universe)
        runs, skipped = [], []
        if args.run_key:
            runs.append(load_run(cfg.database, run_key=args.run_key))
        else:
            for symbol in symbols:
                try:
                    runs.append(load_run(cfg.database, symbol=symbol))
                except ValueError as exc:
                    skipped.append(str(exc))
        for message in skipped:
            print(message)
    if args.export:
        with Path(args.export).open("x") as output:  # Never replace earlier evidence.
            output.write(dumps({str(run["run_key"] or i): run for i, run in enumerate(runs)}))
    reports = [diagnose(run, cfg) for run in runs]
    print(dumps(reports) if args.json else "\n\n".join(map(render, reports)))
    return 0
