"""Explain one saved research run step by step, in code only: no model, broker, network or ledger write."""

import json
import sqlite3
from collections import Counter
from pathlib import Path

from .financials import normalization_supported
from .models import dt, dumps
from .purchase import purchase_limit, unbounded_claims
from .valuation_baseline import price_check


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
    quote = audit.get("quote") or {}
    price = quote.get("ask") or (audit.get("research_reference") or {}).get("price")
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
    open_claims = [gap["claim"] + ": " + gap["status"] for gap in unbounded_claims(valuation)]
    step("ownership claims", not open_claims, ", ".join(open_claims) or "All settled, or given a worst case")
    items = valuation.get("open_items", [])
    bounded = all(item["worst_case_usd_per_share"] is not None for item in items)
    if chosen:
        step(
            "most we may pay",
            bounded,
            f"${purchase_limit(valuation, cfg.buy_margin_of_safety)} after {len(items)} worst cases and the margin"
            if bounded
            else "An open question has no worst case",
        )
    normalized = normalization_supported(valuation)
    step(
        "cash-flow review",
        normalized,
        "Supported" if normalized else "Missing or has unresolved material gaps",
    )
    unresolved = critique.get("unresolved_material_gaps")
    step(
        "critic",
        unresolved is False,
        "No gap that could change the action" if unresolved is False else "Material gaps left open",
        objections=critique.get("objections", [])[:4],
    )
    vetoes = [
        body.get("reason", kind) for kind, body in events if kind in {"research_veto", "adversarial_veto"}
    ]
    step("decision", bool(decision), decision.get("action", "No decision was saved"), vetoes=vetoes)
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
    elif comparison["status"] in {"price_above_every_tested_value", "price_above_every_base_value"}:
        conclusion = "do_not_buy"  # Open gaps cannot permit a buy above value.
    else:
        conclusion = "blocked" if blocked else "do_not_buy"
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
            "vetoes",
            "reasons",
            "objections",
            "by_role",
            "calls_by_role",
        ):
            if step.get(key):
                lines.append(
                    f"         {key.replace('_', ' ')}: {dumps(step[key]) if not isinstance(step[key], str) else step[key]}"
                )
    return "\n".join(lines)


def main(args, cfg):
    if args.input:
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
