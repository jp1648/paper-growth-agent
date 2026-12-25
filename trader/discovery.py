"""End-of-day, research-only market screens. No model calls or order path."""

import argparse
import fcntl
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from itertools import batched
from zoneinfo import ZoneInfo

import httpx

from .alpaca import AlpacaBroker, AlpacaData
from .config import Settings
from .evidence import EvidenceProvider, EvidenceTooLarge, FilingText
from .models import dec, dt, now
from .store import Store

NY = ZoneInfo("America/New_York")
EXCLUDE = re.compile(
    r"\b(?:ETF|ETN|fund|trust units|units?|warrants?|rights?|preferred|depositary|ADR|ADS|notes?|debentures?|bonds?|acquisition corp(?:oration)?)\b",
    re.IGNORECASE,
)
VALUE, DEAL, GROWTH, QUALITY, SPECIAL = (
    "Deep value",
    "Possible cash spreads",
    "Growth at a reasonable price",
    "Quality",
    "Merger filings",
)
STRATEGIES = (VALUE, DEAL, GROWTH, QUALITY, SPECIAL)


def listings(assets, tickers):
    """Require an unambiguous SEC match on a US exchange. Do not infer ticker aliases."""
    identities = defaultdict(set)
    for cik, _, symbol, exchange in tickers:
        if exchange and exchange.upper() != "OTC" and str(cik).isdigit():
            identities[symbol].add(int(cik))
    return {
        a["symbol"]: next(iter(identities[a["symbol"]]))
        for a in assets
        if a["class"] == "us_equity"
        and a["status"] == "active"
        and a["exchange"] in {"NASDAQ", "NYSE", "ARCA", "BATS", "AMEX", "TXSE", "NYSEARCA", "NYSEAMERICAN"}
        and a.get("tradable")
        and re.fullmatch("[A-Z]{1,5}", a["symbol"])
        and len(identities[a["symbol"]]) == 1
        and a.get("name")
        and not EXCLUDE.search(a["name"])
    }


def prices(data, universe, day, misses):
    bars = {}
    for batch in batched(sorted(universe), 150):
        params = {
            "symbols": ",".join(batch),
            "timeframe": "1Day",
            "start": str(day),
            "end": f"{day}T23:59:59Z",
            "feed": "sip",
            "adjustment": "raw",
            "asof": "-",
            "limit": 10000,
        }
        try:
            page = data.get("/v2/stocks/bars", params)
            if page.get("next_page_token"):
                raise ValueError("Unexpected pagination")
            for symbol, rows in (page["bars"] or {}).items():
                if symbol not in batch or len(rows) != 1:
                    continue
                bar = rows[0]
                price = dec(bar["c"])
                if (
                    dt(bar["t"]).astimezone(NY).date() == day
                    and price >= 5
                    and price * dec(bar["v"]) >= 2_000_000
                ):
                    bars[symbol] = price
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            misses.append("price batch")
        time.sleep(0.36)
    return bars


FACTS = {
    "income": "NetIncomeLoss",
    "cash": "NetCashProvidedByUsedInOperatingActivities",
    "capex": "PaymentsToAcquirePropertyPlantAndEquipment",
    "sales": "RevenueFromContractWithCustomerExcludingAssessedTax",
    "shares": "WeightedAverageNumberOfDilutedSharesOutstanding",
}


def annual(sec, day, misses):
    facts = defaultdict(lambda: defaultdict(dict))
    for field, tag in FACTS.items():
        # During filing season the latest reported December year can still be two calendar years back.
        oldest = (day - timedelta(days=460)).year - (field == "sales")
        for year in range(day.year, oldest - 1, -1):
            unit = "shares" if field == "shares" else "USD"
            url = f"https://data.sec.gov/api/xbrl/frames/us-gaap/{tag}/{unit}/CY{year}.json"
            try:
                rows = sec.request(url).json(parse_float=dec)["data"]
                for r in rows:
                    end, start = date.fromisoformat(r["end"]), date.fromisoformat(r["start"])
                    if end <= day and 350 <= (end - start).days <= 380:
                        facts[int(r["cik"])][(end, start)][field] = (dec(r["val"]), r["accn"])
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                if year != day.year or getattr(getattr(exc, "response", None), "status_code", 0) != 404:
                    misses.append(f"{field} {year}")
    return facts


def financial(row, periods, day):
    """Use the same issuer, accession and annual period for both yields."""
    if not periods:
        return []
    end, start = max(periods)
    values = periods[end, start]
    if (
        (day - end).days > 460
        or end > day
        or not FACTS.keys() <= values.keys()
        or len({v[1] for v in values.values()}) != 1
    ):
        return []
    income, cash, capex, sales, shares = (values[k][0] for k in FACTS)
    if min(income, cash, sales, shares) <= 0 or capex < 0 or cash <= capex:
        return []
    cap = shares * row["price"]
    earnings, fcf, margin = income / cap, (cash - capex) / cap, (cash - capex) / sales
    if cap < 250_000_000 or max(earnings, fcf) > dec(".35") or margin > 1:
        return []
    prior = next(
        (
            v["sales"][0]
            for (e, _), v in sorted(periods.items(), reverse=True)
            if 350 <= (end - e).days <= 380 and "sales" in v
        ),
        None,
    )
    growth = sales / prior - 1 if prior and prior > 0 else None
    out = []

    def add(strategy, score):
        out.append(
            dict(
                row,
                strategy=strategy,
                score=score,
                earnings=earnings,
                fcf=fcf,
                margin=margin,
                growth=growth,
                end=str(end),
                accession=values["income"][1],
            )
        )

    if min(earnings, fcf) >= dec(".08"):
        add(VALUE, min(earnings, fcf))
    if growth is not None and dec(".10") <= growth <= 1 and earnings >= dec(".04") and fcf >= dec(".03"):
        add(GROWTH, min(growth, dec(".30")) * min(earnings, fcf))
    if margin >= dec(".15") and income / sales >= dec(".10") and cash >= income and fcf >= dec(".04"):
        add(QUALITY, margin * min(fcf, dec(".12")))
    return out


CASH = re.compile(
    r"\$([0-9]{1,4}(?:\.[0-9]{1,4})?)\s*(?:per (?:common )?share(?: of (?:company )?common stock)?[, ]+in cash|in cash[, ]+per (?:common )?share)",
    re.IGNORECASE,
)


def cash_offer(text):
    if re.search(
        r"contingent value right|exchange ratio|stock consideration|cash or stock|merger agreement (?:has been |was )?terminated",
        text,
        re.IGNORECASE,
    ):
        return None
    amounts = {
        dec(m[1])
        for m in CASH.finditer(text)
        if re.search(
            r"merger consideration|per share consideration|offer price|tender offer|right to receive",
            text[max(0, m.start() - 280) : m.end() + 160],
            re.IGNORECASE,
        )
    }
    return amounts.pop() if len(amounts) == 1 else None


def deals(sec, rows, day, misses):
    by_cik = defaultdict(list)
    for row in rows:
        by_cik[row["cik"]].append(row)
    latest = {}
    for form in ("DEFM14A", "SC 14D9"):
        try:
            time.sleep(0.3)
            response = sec.client.get(
                "https://efts.sec.gov/LATEST/search-index",
                params={
                    "forms": form,
                    "dateRange": "custom",
                    "startdt": str(day - timedelta(days=60)),
                    "enddt": str(day),
                },
                headers={"User-Agent": sec.cfg.sec_user_agent},
                follow_redirects=False,
            )
            hits = response.raise_for_status().json()["hits"]
            if hits["total"]["value"] > len(hits["hits"]):
                misses.append("filing search truncated")
            for item in hits["hits"]:
                meta = item["_source"]
                if meta["form"] not in (form, form + "/A") or len(meta["ciks"]) != 1:
                    continue
                cik = int(meta["ciks"][0])
                if len(by_cik[cik]) != 1 or not re.fullmatch(
                    r"\d{10}-\d{2}-\d{6}:[\w.-]{1,125}\.html?", item["_id"]
                ):
                    continue
                accession, file = item["_id"].split(":")
                url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{file}"
                filed = date.fromisoformat(meta["file_date"])
                if 0 <= (day - filed).days <= 60:
                    latest[cik] = max(latest.get(cik, (date.min, "", "")), (filed, url, meta["form"]))
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            misses.append(form)
    out = []
    for cik, (filed, url, form) in latest.items():
        row = by_cik[cik][0]
        item = dict(row, form=form, url=url, filed=str(filed), strategy=SPECIAL, score=filed.toordinal())
        try:
            parser = FilingText()
            parser.feed(sec.request(url).text)
            text = " ".join(" ".join(parser.parts).split())
            offer = cash_offer(text)
            if offer and not form.endswith("/A") and 0 < offer / row["price"] - 1 <= dec(".30"):
                item.update(strategy=DEAL, offer=offer, score=offer / row["price"] - 1)
        except EvidenceTooLarge:
            misses.append("filing above size limit")
        except (httpx.HTTPError, ValueError, TypeError, RuntimeError):
            misses.append("filing text")
        out.append(item)
    return out


def rank(candidates, sec, misses):
    # Resolve issuer identity and SIC on the short list. Industrial cash-flow
    # multiples are inappropriate for banks, insurers and other financials.
    checked = {}
    ranked = {}
    for strategy in STRATEGIES:
        picks = []
        for r in sorted(
            (r for r in candidates if r["strategy"] == strategy), key=lambda r: (-r["score"], r["symbol"])
        ):
            cik = r["cik"]
            if cik not in checked:
                if len(checked) >= 90:
                    misses.append("issuer check cap")
                    break
                try:
                    profile = sec.request(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()
                    if int(profile["cik"]) != cik:
                        raise ValueError("SEC identity mismatch")
                    checked[cik] = (profile["tickers"], int(profile["sic"]))
                except (httpx.HTTPError, KeyError, TypeError, ValueError):
                    misses.append("issuer check")
                    checked[cik] = ([], 0)
            tickers, sic = checked[cik]
            if r["symbol"] not in tickers or not sic:
                continue
            if strategy not in (DEAL, SPECIAL) and (6000 <= sic < 6800 or len(tickers) != 1):
                continue
            picks.append(r)
            if len(picks) == 5:
                break
        ranked[strategy] = picks
    return ranked


def scan(cfg, broker, data, day):
    misses = []
    sec = EvidenceProvider(cfg, None, data)
    assets = broker.request("GET", "/v2/assets", params={"status": "active", "asset_class": "us_equity"})
    tickers = sec.request("https://www.sec.gov/files/company_tickers_exchange.json").json()["data"]
    universe = listings(assets, tickers)
    bars = prices(data, universe, day, misses)
    facts = annual(sec, day, misses)
    if len(universe) < 1000 or len(bars) < 1000 or len(facts) < 1000 or misses.count("price batch") > 3:
        raise ValueError("Insufficient market coverage")
    rows = [{"symbol": s, "price": v, "cik": universe[s]} for s, v in bars.items()]
    candidates = [i for row in rows for i in financial(row, facts.get(row["cik"]), day)]
    filings = deals(sec, rows, day, misses)
    ranked = rank(candidates + filings, sec, misses)
    return {
        "day": str(day),
        "at": now().isoformat(),
        "assets": len(assets),
        "matched": len(universe),
        "liquid": len(bars),
        "annual": sum(bool(facts.get(r["cik"])) for r in rows),
        "filings": len(filings),
        "ranked": ranked,
        "misses": misses,
    }


def brief(report):
    lines = [
        f"US DISCOVERY · {report['day']} close · Research only",
        f"{report['assets']:,} active records → {report['matched']:,} listed matches → {report['liquid']:,} liquid stocks. {report['annual']:,} with some annual data.",
        "Historical SIP close ≥ $5, session turnover ≥ $2M. Annual yields use diluted average shares. Verify splits and one-offs.",
    ]
    for strategy in STRATEGIES:
        picks = report["ranked"][strategy]
        lines.extend(["", strategy])
        if not picks:
            lines.append("No qualifying matches in available data.")
        for r in picks[:3]:
            prefix = f"{r['symbol']} ${dec(r['price']):.2f}"
            if strategy in (SPECIAL, DEAL):
                detail = f"{r['form']} {r['filed']}"
                if strategy == DEAL:
                    detail = f"possible ${dec(r['offer']):.2f} cash · {dec(r['score']):.2%} gross · " + detail
                lines.append(f"{prefix} · {detail}\n{r['url']}")
            else:
                detail = f"FCF yield {dec(r['fcf']):.1%} · earnings yield {dec(r['earnings']):.1%}"
                if strategy == GROWTH:
                    detail += f" · sales +{dec(r['growth']):.1%}"
                if strategy == QUALITY:
                    detail += f" · FCF margin {dec(r['margin']):.1%}"
                lines.append(f"{prefix} · {detail} · FY {r['end']}")
    lines.extend(
        [
            "",
            "SEC merger proxies and tender responses, past 60 days. Verify latest terms, status, timing and break risk. Spreads exclude costs. No trade implied.",
        ]
    )
    if report["misses"]:
        from collections import Counter

        lines.append(
            "Partial data · " + ", ".join(f"{key} ×{n}" for key, n in Counter(report["misses"]).items())
        )
    return "\n".join(lines)[:4096]


def notify_discovery(store):
    from .notifications import _deliver, _may_send, _telegram

    report = store.get("market_discovery")
    if not report or not store.get("telegram_enabled") or now() - dt(report["at"]) > timedelta(days=5):
        return
    key = "discovery:" + report["day"]
    previous = store.get(key, "telegram_notification")
    if not _may_send(previous):
        return
    with _telegram(store) as telegram:
        previous = store.get(key, "telegram_notification")
        if telegram and _may_send(previous):
            _deliver(store, *telegram, key, brief(report), previous)


def choose(store, cfg, slot, current):
    """Freeze at most one new name for a session. Never refresh an in-flight identity."""
    saved = store.get(slot, "discovery_pick")
    if saved is not None:
        if saved and saved["symbol"] in cfg.research_universe:
            return {}
        return saved
    report = store.get("market_discovery")
    if not report or not timedelta(0) <= current - dt(report["at"]) <= timedelta(days=5):
        return {}
    day = date.fromisoformat(report["day"])
    if not 0 <= (current.astimezone(NY).date() - day).days <= 5:
        return {}
    # A nine-day rotation avoids permanently assigning any strategy to weekends.
    order = [VALUE, DEAL, VALUE, GROWTH, DEAL, QUALITY, SPECIAL, VALUE, DEAL]
    first = order[day.toordinal() % len(order)]
    for strategy in dict.fromkeys([first, *order]):
        for row in report["ranked"].get(strategy, []):
            symbol = row["symbol"]
            if symbol in cfg.research_universe or store.get(symbol, "thesis"):
                continue
            attempt = store.get(symbol, "research_attempt")
            if attempt and current - dt(attempt["at"]) < timedelta(days=14):
                continue
            identity = {"cik": str(row["cik"]), "sector": "Discovery only"}
            prior = store.get(symbol, "discovery_identity")
            if prior and prior != identity:
                continue
            if not prior:
                store.put(symbol, identity, "discovery_identity")
            pick = dict(row, day=report["day"])
            store.put(slot, pick, "discovery_pick")
            return pick
    store.put(slot, {}, "discovery_pick")
    return {}


def main():
    from .lifecycle import execution_end
    from .service import Service

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    cfg = Settings.load(args.config)
    if not cfg.market_discovery:
        raise ValueError("Discovery disabled")
    store = Store(cfg.database)
    broker, data = AlpacaBroker(cfg), AlpacaData(cfg)
    service = Service(cfg, store, broker, data)

    def enabled():
        service.require_experiment()
        return (
            not service.kill_path.exists()
            and not store.get("active", "paper_study")
            and now() < dt(execution_end(store, cfg))
        )

    with store.path.with_suffix(".discovery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not enabled():
            return
        local = now().astimezone(NY)
        sessions = broker.calendar(str(local.date() - timedelta(days=12)), str(local.date()))
        day = max(
            date.fromisoformat(s["date"])
            for s in sessions
            if date.fromisoformat(s["date"]) < local.date() or local.hour >= 18
        )
        if (local.date() - day).days > 5:
            raise ValueError("Stale calendar")
        previous = store.get("market_discovery")
        if previous and previous["day"] >= str(day):
            print("Session already screened", day)
            return
        report = scan(cfg, broker, data, day)
        if enabled():
            store.log("market_discovery", report)
            store.put("market_discovery", report)
            print("Screened", day, report["matched"], report["liquid"], "data gaps", len(report["misses"]))


if __name__ == "__main__":
    main()
