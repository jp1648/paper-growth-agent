"""Optional Telegram alerts for fills, stopped research, budget and each day; never submit orders."""

import fcntl
import hashlib
import json
import os
import re
import textwrap
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from .models import dec, dt, dumps, now
from .purchase import stress_summary
from .spending import spending_status

NEW_YORK = ZoneInfo("America/New_York")
EXPIRY_WARNING = timedelta(days=3)
# Weekly research can hold the market day open; the summary does not wait past this New York time.
SUMMARY_DEADLINE = time(20)
MESSAGE_LIMIT = 4096


def resolve_delivery(store, resolution):
    """Record an operator's observation without changing or replaying the original attempt."""
    if not store.experiment:
        raise ValueError("Notification resolution requires an existing experiment")
    if not isinstance(resolution, dict):
        raise TypeError("Resolution must be an object")
    if set(resolution) - {"notification_id", "outcome", "evidence", "message_id", "attempted_at"}:
        raise ValueError("Unexpected resolution fields")
    identifier = resolution.get("notification_id")
    outcome = resolution.get("outcome")
    evidence = resolution.get("evidence")
    if (
        not isinstance(identifier, str)
        or not identifier.strip()
        or outcome not in {"observed_sent", "closed_unconfirmed"}
    ):
        raise ValueError("Specify notification_id and an allowed resolution outcome")
    if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 2000:
        raise ValueError("Resolution requires concise operator evidence")
    message_id = resolution.get("message_id")
    if outcome == "observed_sent" and (type(message_id) is not int or message_id <= 0):
        raise ValueError("Observed delivery requires the verified Telegram message ID")
    if outcome == "closed_unconfirmed" and message_id is not None:
        raise ValueError("Unconfirmed delivery cannot claim a message ID")
    with store.path.with_suffix(".telegram.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = store.get(identifier, "telegram_notification")
        if not original or original["status"] != "unknown":
            raise ValueError("Only an unknown notification attempt can be resolved")
        if resolution.get("attempted_at") != original["attempted_at"]:
            raise ValueError("Resolution must name the exact attempted_at value")
        previous = store.get(identifier, "telegram_resolution")
        if previous:
            if previous["resolution"] != resolution:
                raise ValueError("A different resolution is already recorded")
            return previous
        record = {"resolution": resolution, "original_attempt": original, "recorded_at": now()}
        store.put(identifier, record, "telegram_resolution")
        store.log("telegram_resolution", record)
        return record


@contextmanager
def _telegram(store):
    """Yield the bot token and chat, or None when alerts are off or another process is sending."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        yield None
        return
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?\d+", chat):
        raise ValueError("Invalid Telegram configuration")
    with store.path.with_suffix(".telegram.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield token, chat


def notify_fills(store):
    with _telegram(store) as telegram:
        if telegram is None:
            return
        token, chat = telegram
        enabled = store.get("telegram_enabled")
        if not enabled:
            store.put("telegram_enabled", {"at": now()})
            return  # Activation starts with future fills, not historical trade spam.
        for fill in store.activities():
            if fill.get("activity_type") != "FILL" or dt(fill["transaction_time"]) < dt(enabled["at"]):
                continue
            identifier = fill["id"]
            previous = store.get(identifier, "telegram_notification")
            revisions = [r for r in store.items("broker_revision") if r["after"] == fill]
            revision = max(revisions, key=lambda r: r.get("sequence", 0)) if revisions else None
            revision_id = hashlib.sha256(dumps(revision).encode()).hexdigest() if revision else None
            correction = False
            resolution = store.get(identifier, "telegram_resolution") or {}
            observed = resolution.get("resolution", {}).get("outcome") == "observed_sent"
            if (
                previous
                and (previous["status"] == "sent" or observed)
                and revision_id != previous.get("revision_id")
            ):
                if not (store.get("reconciliation") or {}).get("ok"):
                    continue
                if fill not in (store.get("audit") or {}).get("fills", []):
                    continue
                identifier = f"{fill['id']}:correction:{revision_id}"
                previous = store.get(identifier, "telegram_notification")
                correction = True
            if not _may_send(previous):
                continue
            text = (
                f"PAPER TRADE FILL\n{fill['side'].upper()} {fill['qty']} {fill['symbol']} "
                f"@ ${fill['price']}\nTime: {fill['transaction_time']}\nFill ID: {fill['id']}"
            )
            if correction:
                text = text.replace("PAPER TRADE FILL", "PAPER TRADE CORRECTION", 1)
                text += "\nCurrent corrected broker record; this is not a new trade."
            _deliver(
                store, token, chat, identifier, text, previous, fill_id=fill["id"], revision_id=revision_id
            )
        for job in store.items("job"):
            if not job.get("closed_symbol") or dt(job["at"]) < dt(enabled["at"]):
                continue
            identifier = f"research-stopped:{job['key']}"
            previous = store.get(identifier, "telegram_notification")
            if _may_send(previous):
                _deliver(store, token, chat, identifier, stopped_text(job), previous, job_key=job["key"])


def stopped_text(job):
    lines = [
        f"RESEARCH STOPPED\n{job['closed_symbol']}: {job['reason']}",
        f"Charged: ${dec(job.get('charged_usd', 0)):.2f}. No order was placed. Not tried again until tomorrow.",
    ]
    if job.get("unknown_total"):
        lines.append("The real cost is unproven, so new research is paused until it is reviewed.")
    return "\n".join(lines)


def notify_status(service):
    """Warn before the research budget ends and report each market day once."""
    store, current = service.store, now()
    with _telegram(store) as telegram:
        if telegram is None or not store.get("telegram_enabled"):
            return
        budget = _budget(store, service.cfg, current)
        if budget and budget["level"]:
            identifier = f"research-budget:{budget['id']}:{budget['level']}"
            previous = store.get(identifier, "telegram_notification")
            if _may_send(previous):
                _deliver(store, *telegram, identifier, budget_text(budget), previous)
        day = current.astimezone(NEW_YORK).date().isoformat()
        identifier = f"daily-summary:{day}"
        previous = store.get(identifier, "telegram_notification")
        if _may_send(previous) and _day_finished(store, day, current):
            text = summary_text(service, budget, current)
            _deliver(store, *telegram, identifier, text, previous, summary_until=current)


def _research_spend(store):
    rows = store.db.execute(
        "SELECT key,body FROM documents WHERE scope='global' AND kind='research_spend' ORDER BY key"
    )
    return {key: json.loads(body) for key, body in rows}


def _budget(store, cfg, current):
    from .research_budget import budget_status

    status = budget_status(store, current)
    if status is None:
        return None
    allocation = store.get("confirmed", "research_funding", scope="global")["allocation"]
    # A run in progress holds the full per-run cap; that money is not spent yet.
    held = sum(
        (
            dec(row["usd"])
            for key, row in _research_spend(store).items()
            if row.get("status") == "reserved" and key not in allocation["spending_baseline"]
        ),
        dec(0),
    )
    left, per_run, ends = status["remaining_usd"] + held, cfg.research_max_cost_usd, dt(status["valid_until"])
    level = None
    if ends <= current + timedelta(seconds=cfg.research_max_seconds):
        level = "expired"
    elif left < per_run:
        level = "used"
    elif left < 2 * per_run:
        level = "low"
    elif ends <= current + EXPIRY_WARNING:
        level = "expiring"
    return {
        # Two approvals on one day share an allocation ID, so the approval time tells them apart.
        "id": f"{status['allocation_id']}:{allocation['approved_at']}",
        "level": level,
        "left": left,
        "approved": status["approved_usd"],
        "per_run": per_run,
        "ends": ends,
    }


def budget_text(budget):
    left = f"${budget['left']:.2f} left of ${budget['approved']:.2f}."
    ends = f"{budget['ends'].astimezone(NEW_YORK):%a %b %d}"
    floor = f"${budget['per_run']:.2f}"
    renew = "Approve a new budget to continue. Monitoring and existing positions are unaffected."
    return {
        "low": f"RESEARCH BUDGET LOW\n{left} New research stops when it falls below {floor}, "
        "the most one run may cost.",
        "used": f"RESEARCH STOPPED: BUDGET USED\n{left} One run may cost up to {floor}. {renew}",
        "expiring": f"RESEARCH BUDGET EXPIRES SOON\n{left} It ends {ends}, and new research stops then.",
        "expired": f"RESEARCH STOPPED: BUDGET EXPIRED\n{left} It ended {ends}. {renew}",
    }[budget["level"]]


def _unfinished(store):
    return [
        job["state"]["symbol"]
        for job in store.items("job")
        if job.get("status") in {"running", "pending"} and isinstance(job.get("state"), dict)
    ]


def _day_finished(store, day, current):
    if (store.get(f"{day}:postclose", "job") or {}).get("status") == "complete":
        return True
    # Stuck research keeps the close from being recorded, and that day most needs a report.
    return current.astimezone(NEW_YORK).time() >= SUMMARY_DEADLINE and bool(
        store.get(day, "daily_report") or _unfinished(store)
    )


def _activity(service, since, current):
    """Count unique candidates, not repeated polls. Never forward raw exceptions."""
    store = service.store
    lines = []
    errors = mismatches = 0
    affected, limited = set(), set()
    ratio = service.cfg.research_screen_ratio
    for event in store.events(("research_screen", "opportunity_ranking", "error"), since=since):
        if not since < dt(event["at"]) <= current:
            continue
        body = event["body"]
        if event["kind"] == "research_screen":
            results = body["results"]
            available = [v for v in results.values() if v.get("available")]
            screen = f"Latest screen: {len(results)} stocks, {len(results) - len(available)} unavailable"
            if ratio is not None:
                passed = sum(dec(v["value_to_price"]) >= ratio for v in available)
                screen += f", {passed} at or above {ratio}x value/price"
            lines = [screen + "."]
        elif event["kind"] == "error":
            errors += 1
            if "Research manifest differs" in str(body.get("error")):
                mismatches += 1
                symbol = body.get("run_key", "").split(":")[-1]
                if symbol in service.cfg.research_universe:
                    affected.add(symbol)
        else:
            for item in body["outcomes"]:
                if str(item.get("status", "")).startswith(
                    ("research funding unavailable: daily allowance", "daily model budget")
                ):
                    limited.add(item["symbol"])
    if limited:
        cfg = service.cfg
        remaining = spending_status(store, cfg.research_daily_cost_usd, current)["ordinary_remaining_usd"]
        lines.append(f"Daily budget delayed {len(limited)} distinct stocks during this period.")
        lines.append(
            f"Today: ${remaining:.2f} left of ${cfg.research_daily_cost_usd:.2f}. A new run needs ${cfg.research_max_cost_usd:.2f} available."
        )
    if errors:
        lines.append(f"Operational errors: {errors}.")
        if mismatches:
            names = ", ".join(sorted(affected)[:8])
            lines.append(f"Research manifest mismatches: {mismatches}" + (f" ({names})" if names else ""))
    return lines


def summary_text(service, budget, current):
    from .paper_dispatch import funding_gate

    store = service.store
    local = current.astimezone(NEW_YORK)
    # Cover everything since the last summary that arrived, so late work is never left out.
    delivered = [
        dt(record["summary_until"])
        for record in store.items("telegram_notification")
        if record.get("summary_until") and record["status"] == "sent"
    ]
    midnight = datetime.combine(local.date(), time(), NEW_YORK)
    since = max([*delivered, current - timedelta(days=7)]) if delivered else midnight
    runs = [
        row
        for row in _research_spend(store).values()
        if row.get("experiment_id") == store.scope
        and row.get("status") != "reserved"
        and since < dt(row.get("finished_at") or row["started_at"]) <= current
    ]
    costs = {}
    for row in runs:
        costs[row["run_key"]] = costs.get(row["run_key"], dec(0)) + dec(row["usd"])

    snapshot = store.get("snapshot")
    lines = [
        f"DAILY SUMMARY - {local:%a %b %d}",
        f"Paper account: ${dec(snapshot['account']['equity']):,.2f}",
    ]
    positions = [f"{p['symbol']} {p['qty']} (${dec(p['market_value']):,.2f})" for p in snapshot["positions"]]
    lines.append("Holding: " + (", ".join(positions) or "nothing"))
    if service.kill_path.exists():
        lines.append("Trading is PAUSED.")

    fills = [
        f"{fill['side'].upper()} {fill['qty']} {fill['symbol']} @ ${fill['price']}"
        for fill in store.activities()
        if fill.get("activity_type") == "FILL" and since < dt(fill["transaction_time"]) <= current
    ]
    lines += ["", *(["Trades:", *fills] if fills else ["No trades."])]

    lines += _activity(service, since, current)
    research = []
    for event in store.events("research_decision", since=since):
        if since < dt(event["at"]) <= current:
            research.append(_decision_text(store, event["body"], costs))
    for job in store.items("job"):
        if job.get("closed_symbol") and since < dt(job["at"]) <= current:
            charged = dec(job.get("charged_usd", 0))
            research.append(f"{job['closed_symbol']}: stopped before a decision (${charged:.2f})")
    research += [f"{symbol}: still running" for symbol in _unfinished(store)]

    footer = ["", f"Research cost: ${sum(costs.values(), dec(0)):.2f}"]
    if budget is None:
        footer.append("Budget: none approved, so research cannot run.")
    else:
        footer.append(
            f"Budget: ${budget['left']:.2f} left of ${budget['approved']:.2f}, "
            f"until {budget['ends'].astimezone(NEW_YORK):%b %d}"
        )
        if budget["level"] in {"used", "expired"}:
            footer.append("New research is stopped until you approve a new budget.")
        elif not _unfinished(store):
            reason = funding_gate(store, service.cfg, current)
            # The daily cap resets overnight, so reaching it is not a problem to report.
            if reason and not reason.startswith("daily allowance"):
                footer.append(f"New research is blocked: {reason}.")

    lines += ["", "Research:" if research else "No research finished."]
    room = MESSAGE_LIMIT - len("\n".join([*lines, *footer])) - 40
    for index, entry in enumerate(research):
        if len(entry) + 1 > room:
            lines.append(f"...and {len(research) - index} more.")
            break
        lines.append(entry)
        room -= len(entry) + 1
    return "\n".join([*lines, *footer])


def _decision_text(store, body, costs):
    decision, key, symbol = body["decision"], body["run_key"], body["symbol"]
    cost = f" (${costs[key]:.2f})" if key in costs else ""
    # First sentence only. A capital before the full stop is usually an initial, as in "U.S. sales".
    why = re.split(r"(?<=[^A-Z\s][.!?])\s+(?=[A-Z])", decision["why_now"].strip(), maxsplit=1)[0]
    lines = [f"{symbol}: {decision['action']}{cost}", textwrap.shorten(why, 240, placeholder="...")]
    test = body.get("price_test") or {}
    if test.get("limit") is not None and test.get("price") is not None:
        lines.append(f"Reference ${test['price']} | Base ${test['base_value']} | Buy limit ${test['limit']}")
        if scenarios := test.get("scenarios"):
            lines.append(f"Weighted value ${dec(scenarios['expected_value']):.2f} before margin")
        if test.get("stops"):
            lines.append("Purchase blocked by research checks.")
        stress = stress_summary(test, body.get("valuation"))
        if stress:
            driver = stress["largest"]
            lines.append(
                f"Downside risks −${stress['total']}, largest −${driver['usd_per_share']} "
                + textwrap.shorten(driver["issue"], 65)
            )
            if stress["below_bear"]:
                lines.append("Below bear value before safety margin. Check risk overlap.")
    thesis = store.get(symbol, "thesis") or {}
    execution = thesis.get("execution") if thesis.get("run_key") == key else None
    if execution and decision["action"] not in {"HOLD", "WATCH"}:
        reasons = "; ".join(execution.get("reasons") or filter(None, [execution.get("reason")]))
        order = f"Order: {execution['status']}" + (f" - {reasons}" if reasons else "")
        lines.append(textwrap.shorten(order, 240, placeholder="..."))
    return "\n".join(lines)


def _may_send(previous):
    return not previous or (
        previous["status"] == "retryable"
        and previous.get("attempts", 1) < 3
        and now() >= dt(previous["retry_at"])
    )


def _deliver(store, token, chat, identifier, text, previous, **identity):
    # Telegram has no sendMessage idempotency key; uncertain sends require review, not replay.
    record = {
        "status": "unknown",
        "attempted_at": now(),
        "notification_id": identifier,
        **identity,
        "attempts": (previous.get("attempts", 1) if previous else 0) + 1,
    }
    store.put(identifier, record, "telegram_notification")
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text},
            timeout=10,
            follow_redirects=False,
        )
        body = response.json()
        if not isinstance(body, dict):
            raise TypeError("Invalid notification response")
        if response.is_success and body.get("ok") is True:
            result = body.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            if type(message_id) is not int or message_id <= 0:
                raise ValueError("Missing confirmed message ID")
            record.update(status="sent", message_id=message_id)
        elif response.status_code == 429 and body.get("ok") is False:
            parameters = body.get("parameters", {})
            if not isinstance(parameters, dict):
                raise ValueError("Invalid retry parameters")
            delay = parameters.get("retry_after", 60)
            if type(delay) is not int or delay <= 0:
                raise ValueError("Invalid retry delay")
            delay = max(60, min(86400, delay))
            record.update(
                status="retryable" if record["attempts"] < 3 else "rejected",
                http_status=429,
                retry_at=now() + timedelta(seconds=delay),
            )
        elif 400 <= response.status_code < 500 and body.get("ok") is False:
            record.update(status="rejected", http_status=response.status_code)
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        pass  # Never log a request URL: Telegram embeds its credential in the path.
    store.put(identifier, record, "telegram_notification")
    store.log("telegram_notification", record)
