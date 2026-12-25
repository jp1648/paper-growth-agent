"""Research only. Uses the scheduled NYSE calendar, never the execution clock."""

import argparse
import fcntl
import re
from datetime import date, time, timedelta
from decimal import InvalidOperation

from holidays import financial_holidays

from .config import Settings
from .discovery import DEAL, NY
from .lifecycle import execution_end
from .models import dec, dt, now
from .notifications import _deliver, _may_send, _telegram
from .robinhood import RobinhoodResearch
from .service import Service
from .store import Store

EARNINGS = "Earnings surprises"
SPREAD = "Cash merger spreads"
INVALID = (KeyError, ValueError, TypeError, InvalidOperation, AttributeError)


def rule(field, op, *values, **settings):
    return {
        "filter_type": "FILTER_TYPE_" + field,
        "predicate": "PREDICATE_" + op,
        "values": list(values),
        **settings,
    }


def screens():
    base = [rule("MARKET_CAP", "GREATER_THAN", "1000000000"), rule("LAST", "GREATER_THAN", "5")]
    return {
        "Value": [rule("PE", "BETWEEN", "3", "12"), *base],
        "Oversold quality": [
            rule("RSI", "LESS_THAN", "35", interval="1d", length=14),
            rule("NET_PROFIT_MARGIN", "GREATER_THAN", "0.10"),
            *base,
        ],
        "Growth at a reasonable price": [
            rule("PEG", "BETWEEN", "0.1", "1.5"),
            rule("PE", "BETWEEN", "5", "30"),
            *base,
        ],
        "Unusual volume": [rule("RELATIVE_VOLUME", "GREATER_THAN", "2", interval="1d", length=10), *base],
    }


def ticker(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", value)


def shortlist(name, result):
    found = {}
    for row in result["results"]:
        try:
            symbol, c = row["ticker"], row["columns"]
            if row["instrument_type"] != "EQUITY" or not ticker(symbol) or c["Symbol"] != symbol:
                continue
            price, change = dec(c["Last"]), dec(c["% Change"])
            if price <= 5 or dec(c["Market cap"]) <= 1_000_000_000 or price * dec(c["Volume"]) < 1_000_000:
                continue
            if name == "Value":
                pe = dec(c["P/E"])
                if not 3 <= pe <= 12:
                    continue
                score, why = -pe, f"P/E {pe:.1f}"
            elif name == "Oversold quality":
                rsi, margin = dec(c["RSI"]), dec(c["Net profit margin"])
                if not 0 <= rsi < 35 or margin <= dec(".10"):
                    continue
                score, why = -rsi, f"RSI {rsi:.0f}, net margin {margin:.0%}"
            elif name == "Growth at a reasonable price":
                peg, pe = dec(c["PEG"]), dec(c["P/E"])
                if not dec(".1") <= peg <= dec("1.5") or not 5 <= pe <= 30:
                    continue
                score, why = -peg, f"PEG {peg:.2f}, P/E {pe:.1f}"
            else:
                volume = dec(next((v for k, v in c.items() if k.split(" (")[0] == "Relative volume"), None))
                if volume <= 2 or abs(change) < dec(".03"):
                    continue
                score, why = volume, f"{volume:.1f}× relative volume"
            found[symbol] = {
                "symbol": symbol,
                "price": price,
                "score": score,
                "why": f"{change:+.1%} · {why}",
            }
        except INVALID:
            continue
    return sorted(found.values(), key=lambda r: (-r["score"], r["symbol"]))[:3]


def surprises(rows, day):
    found = {}
    for row in rows:
        try:
            symbol = row["symbol"]
            filed = date.fromisoformat(row["report"]["date"])
            actual, estimate = dec(row["eps"]["actual"]), dec(row["eps"]["estimate"])
            if not ticker(symbol) or not 0 <= (day - filed).days <= 2 or abs(estimate) < dec(".10"):
                continue
            delta = (actual - estimate) / abs(estimate)
            if abs(delta) >= dec(".10"):
                found[symbol] = {
                    "symbol": symbol,
                    "score": abs(delta),
                    "why": f"{filed} EPS {actual:.2f} vs {estimate:.2f} est. ({delta:+.0%})",
                }
        except INVALID:
            continue
    return sorted(found.values(), key=lambda r: (-r["score"], r["symbol"]))[:15]


def quotes(rows, asof):
    out = {}
    for row in rows:
        try:
            symbol, q = row["symbol"], row["quote"]
            stamp = dt(q["venue_last_trade_time"])
            if (
                not ticker(symbol)
                or q["symbol"] != symbol
                or not timedelta(0) <= asof - stamp <= timedelta(minutes=10)
            ):
                continue
            last, prev = dec(q["last_trade_price"]), dec(q["adjusted_previous_close"])
            if last >= 5 and prev > 0 and q["has_traded"] and q["state"] == "active":
                out[symbol] = (last, last / prev - 1)
        except INVALID:
            continue
    return out


def catalysts(report, earnings, live):
    for r in earnings:
        if r["symbol"] in live:
            price, move = live[r["symbol"]]
            if abs(move) >= dec(".03"):
                report[EARNINGS].append(dict(r, price=price, why=f"{move:+.1%} · " + r["why"]))
    for r in report.pop("targets"):
        if r["symbol"] not in live:
            continue
        price = live[r["symbol"]][0]
        offer = dec(r["offer"])
        spread = offer / price - 1
        if 0 < spread <= dec(".30"):
            report[SPREAD].append(
                {
                    "symbol": r["symbol"],
                    "price": price,
                    "score": spread,
                    "why": f"{spread:.2%} gross to possible ${offer:.2f} · {r['form']} {r['filed']}",
                    "url": r["url"],
                }
            )
    report[SPREAD].sort(key=lambda r: -r["score"])


def collect(fetch, night, asof):
    day = asof.astimezone(NY).date()
    groups = {SPREAD: [], EARNINGS: []}
    gaps = []
    coverage = {}
    sources = []

    quote_time = asof

    def read(label, tool, args):
        nonlocal quote_time
        response = fetch(tool, args)
        if response["state"] != "received":
            gaps.append(label + " unavailable")
            return {}
        source = response["sources"][0]
        sources.append(source["id"])
        try:
            if tool == "get_equity_quotes":
                quote_time = max(asof, dt(source["retrieved_at"]))
            data = source["content"]["response"]["structuredContent"]["data"]
            if not isinstance(data, dict) or not data:
                raise ValueError("No data")
            return data
        except INVALID:
            gaps.append(label + " unreadable")
            return {}

    for name, filters in screens().items():
        groups[name] = []
        data = read(name, "preview_scan", {"filters": filters})
        if data:
            try:
                result = data["result"]
                coverage[name] = [len(result["results"]), int(result["total_items"])]
                groups[name] = shortlist(name, result)
            except INVALID:
                gaps.append(name + " unreadable")
    calendar = read("EPS", "get_earnings_calendar", {"start_date": str(day), "days": -3})
    earnings = surprises(calendar.get("results") or [], day)
    targets = []
    if night and 0 <= (day - date.fromisoformat(night["day"])).days <= 5:
        targets = night["ranked"][DEAL][:5]
        if night.get("misses"):
            gaps.append("partial evening scan")
    else:
        gaps.append("no recent SEC scan")
    groups["targets"] = targets
    symbols = list(dict.fromkeys(r["symbol"] for r in targets + earnings))
    live = {}
    if symbols:
        data = read("Quotes", "get_equity_quotes", {"symbols": symbols})
        live = quotes(data.get("results") or [], quote_time)
        if len(set(symbols) - live.keys()):
            gaps.append(f"{len(set(symbols) - live.keys())} quotes missing, stale or ineligible")
    catalysts(groups, earnings, live)
    return {"at": asof.isoformat(), "groups": groups, "sources": sources, "coverage": coverage, "gaps": gaps}


def brief(report, previous=None):
    local = dt(report["at"]).astimezone(NY)
    lines = [f"ROBINHOOD · {local:%b %d %H:%M %Z} · Research only"]
    for name, items in report["groups"].items():
        prior = {r["symbol"]: dec(r["price"]) for r in (previous or {}).get("groups", {}).get(name, [])[:3]}
        new = [
            r
            for r in items
            if r["symbol"] not in prior or abs(dec(r["price"]) / prior[r["symbol"]] - 1) >= dec(".01")
        ]
        if not new:
            continue
        lines.extend(["", name])
        for row in new[:3]:
            lines.append(f"{row['symbol']} ${dec(row['price']):.2f} · {row['why']}")
            if "url" in row:
                lines.append(row["url"])
    if len(lines) == 1 and not set(report["gaps"]).difference((previous or {}).get("gaps", [])):
        return None
    if report["coverage"]:
        lines.append(
            "\nPreview rows / reported matches · "
            + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in report["coverage"].items())
        )
    if report["gaps"]:
        lines.append("Partial coverage · " + ", ".join(report["gaps"]))
    lines.append("Screening leads only. Verify prices, deal status, costs and break risk.")
    return "\n".join(lines)[:4096]


def notify_intraday(store):
    record = store.get("intraday_alert")
    if (
        not record
        or not store.get("telegram_enabled")
        or not timedelta(0) <= now() - dt(record["at"]) <= timedelta(minutes=20)
    ):
        return
    key = "intraday:" + record["slot"]
    with _telegram(store) as telegram:
        previous = store.get(key, "telegram_notification")
        if telegram and _may_send(previous):
            _deliver(store, *telegram, key, record["message"], previous)


def trading_day(day):
    return day.weekday() < 5 and day not in financial_holidays("XNYS", years=day.year)


def session(current):
    local = current.astimezone(NY)
    if not trading_day(local.date()):
        return None
    if local.hour >= 13 and local.date() in financial_holidays(
        "XNYS", years=local.year, categories="half_day"
    ):
        return None
    for name, hour in (("am", 10), ("pm", 14)):
        if time(hour, 30) <= local.time() < time(hour, 45):
            return f"{local.date()}-{name}"
    return None


def run(service, adapter):
    store, cfg = service.store, service.cfg

    def enabled():
        service.require_experiment()
        return (
            cfg.robinhood_intraday
            and not service.kill_path.exists()
            and not store.get("active", "paper_study")
            and now() < dt(execution_end(store, cfg))
        )

    if not enabled():
        return "disabled"
    current = now()
    slot = session(current)
    if not slot:
        return "outside regular scan window"
    if store.get(slot, "intraday_screen"):
        return "already scanned"

    def fetch(tool, args):
        if not enabled() or now() - current > timedelta(minutes=9):
            raise RuntimeError("Intraday screen stopped")
        return adapter.market(slot, tool, args)

    report = collect(fetch, store.get("market_discovery"), current)
    if not enabled() or session(now()) != slot:
        return "window ended"
    morning = slot[:-2] + "am"
    prior = None
    if (
        slot.endswith("pm")
        and (store.get("intraday:" + morning, "telegram_notification") or {}).get("status") == "sent"
    ):
        prior = store.get(morning, "intraday_screen")
    message = brief(report, prior)
    if message:
        store.put("intraday_alert", {"at": current, "slot": slot, "message": message})
    store.put(slot, report, "intraday_screen")
    store.log(
        "intraday_screen",
        {"slot": slot, "sources": report["sources"], "gaps": report["gaps"], "coverage": report["coverage"]},
    )
    if message:
        notify_intraday(store)
    return f"{slot} · {len(report['sources'])} responses · {len(report['gaps'])} coverage gaps"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "--evening-brief", action="store_true", help="Enable the bounded daily research brief"
    )
    args = parser.parse_args()
    cfg = Settings.load(args.config)
    if not cfg.robinhood_intraday:
        return
    store = Store(cfg.database)
    with store.path.with_suffix(".intraday.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not store.experiment:
            raise RuntimeError("Initialized experiment required")
        service = Service(cfg, store, None, None)
        service.require_experiment()
        if args.evening_brief and now().astimezone(NY).hour in (18, 19, 20):
            from .briefing import evening

            print(evening(service))
        else:
            print(run(service, RobinhoodResearch(cfg, store, intraday=True)))


if __name__ == "__main__":
    main()
