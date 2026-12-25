from __future__ import annotations

import fcntl
from datetime import datetime, time, timedelta
from decimal import InvalidOperation
from zoneinfo import ZoneInfo

from .alpaca import safe_error
from .lifecycle import execution_end
from .models import TERMINAL, Decision, dec, dt, now
from .observability import traced
from .paper_dispatch import funding_gate
from .purchase import price_test, without_earlier_flags
from .reports import daily_report, portfolio_report
from .research import research_input
from .risk import is_protective_exit
from .service import research_price
from .spending import spending_status


class Runner:
    def __init__(self, service, graph):
        self.service, self.graph = service, graph
        self.store, self.cfg = service.store, service.cfg

    def due(self, symbol, phase):
        """Whether this symbol deserves paid research now, and why."""
        thesis = self.store.get(symbol, "thesis")
        if not thesis:
            return True, "first research"
        reviewed, decision = dt(thesis["reviewed_at"]), thesis["decision"]
        if reviewed > now():
            return True, "future-dated thesis requires fresh review"
        before_open = phase in {"preopen", "weekly"}
        if not before_open and now() - reviewed < timedelta(minutes=self.cfg.event_debounce_minutes):
            return False, "debounced"
        # Tonight's research is for tomorrow, so it also covers reviews due during that session.
        if dt(decision["next_review"]) <= now() + timedelta(days=1 if before_open else 0):
            return True, "review deadline"
        if before_open:
            if self.service.filings_since(symbol, self.evidence_at(thesis)):
                return True, "new SEC filing"
            price = self.last_price(symbol)
            if self.unfinished_trade(thesis, price):
                return True, "planned trade did not happen; plan again"
        else:
            quote = self.service.data.quote(symbol)
            age = (now() - quote.timestamp).total_seconds()
            if quote.delayed or not -5 <= age <= self.cfg.quote_max_age_seconds:
                return False, "stale or future-dated quote"
            price = quote.ask
        old = dec(thesis["reference_price"])
        if self.planned_trade(thesis):
            change = self.service.market_change(symbol, self.evidence_at(thesis).isoformat(), old, price)
            return (True, change) if change else (False, "planned trade is waiting")
        if abs(price / old - 1) >= self.cfg.price_trigger:
            return True, "configured price-move threshold crossed"
        for value in (thesis["valuation"].get("base_value"), thesis["valuation"].get("bear_value")):
            try:
                target = dec(value)
            except (InvalidOperation, ValueError, TypeError):
                self.store.log("valuation_threshold_unavailable", {"symbol": symbol, "value": value})
                continue
            if (old < target <= price) or (price <= target < old):
                return True, "valuation threshold crossed"
        if self.passes_now(symbol, thesis, price):
            return True, "earlier research supports a purchase under the current price test"
        snap = self.store.get("snapshot")
        limit = dec(snap["account"]["equity"]) * self.cfg.max_position
        for p in snap["positions"]:
            # Only when the limit is crossed; the last review already knew about an older breach.
            if p["symbol"] == symbol and dec(p["qty"]) * old <= limit < dec(p["market_value"]):
                return True, "entry concentration breached; reassess additions"
        return False, "no material trigger"

    def passes_now(self, symbol, thesis, price):
        """A review saved before code made the purchase decision, whose own numbers now pass it.

        Those reviews all ended in a wait and set their next review weeks away. Fresh research
        records its price test, so this asks for each such review once.
        """
        if (
            "price_test" in thesis
            or thesis["decision"]["action"] not in {"HOLD", "WATCH"}
            or symbol in self.cfg.research_only_universe
        ):
            return False
        try:
            sources = {source["id"] for source in thesis.get("research_sources", [])}
            critique = (thesis.get("team_reports") or {}).get("adversarial")
            reports = without_earlier_flags(thesis["valuation"], critique)
            return price_test(*reports, price, self.cfg, sources)["passes"]
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return False

    def last_price(self, symbol):
        pricing = research_input(self.service, symbol, deferred=True)
        return dec(research_price(pricing))

    def unfinished_trade(self, thesis, price):
        """An approved trade that did not happen, is now out of date, and could happen at this price.

        Waiting for the plan to expire and the price to allow it keeps an impossible trade from
        being researched again every night.
        """
        decision = thesis["decision"]
        if decision["action"] in {"HOLD", "WATCH"} or self.plan_is_fresh(thesis):
            return False
        if decision["action"] in {"BUY", "ADD"} and price > dec(decision["limit_price"]):
            return False
        execution = thesis.get("execution") or {}
        if execution.get("status") in {"deferred", "rejected"}:
            return True
        order = self.store.get(execution.get("client_order_id", ""), "order")
        return bool(order and order["status"] in TERMINAL and dec(order["filled_qty"]) == 0)

    def plan_is_fresh(self, thesis):
        return now() - dt(thesis["reviewed_at"]) < timedelta(hours=self.cfg.research_cache_hours)

    @traced("runner.tick")
    def tick(self, event=False):
        service = self.service
        service.require_experiment()
        path = self.store.control_path(self.cfg.control_dir, service.account_id, ".run.lock")
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "another finite run is active"}
            return self._tick(event)

    @traced("runner.maintain")
    def maintain(self):
        self.service.require_experiment()
        previous = self.store.get("heartbeat")
        current = now()
        if previous and current - dt(previous["at"]) > timedelta(seconds=self.cfg.poll_seconds * 3):
            self.store.log(
                "interruption",
                {
                    "last_seen": previous["at"],
                    "resumed_at": current,
                    "note": "No monitoring or trades are claimed for this gap",
                },
            )
        self.store.put("heartbeat", {"at": current})
        previous_limit = self.store.get("loss_limit") or {}
        already_blocked = previous_limit.get("latched") or not previous_limit.get("daily", {}).get(
            "valid", True
        )
        self.service.cancel_expired()
        snapshot = self.service.reconcile()
        limit = self.store.get("loss_limit") or {}
        if not already_blocked and (limit.get("latched") or not limit.get("daily", {}).get("valid", True)):
            self.service.cancel_expired()
            snapshot = self.service.reconcile()
        issues = self.service.position_review_issues(snapshot.positions, now())
        previous_review = self.store.get("position_review")
        if previous_review is None or previous_review.get("issues") != issues:
            self.store.log("position_review_changed", {"issues": issues})
        self.store.put("position_review", {"at": now(), "issues": issues})
        self.store.backup()
        from . import notifications
        from .discovery import notify_discovery

        alerts = [
            (notifications.notify_fills, self.store),
            (notifications.notify_status, self.service),
            (notifications.notify_research, self.store),
        ]
        if self.cfg.market_discovery:
            alerts.append((notify_discovery, self.store))
        if self.cfg.robinhood_intraday:
            from .intraday import notify_intraday

            alerts.append((notify_intraday, self.store))
        for notify, subject in alerts:
            try:
                notify(subject)
            except Exception as error:  # noqa: BLE001 - notification failure must not stop monitoring
                self.store.log("telegram_notification_failed", {"error_type": type(error).__name__})
        # Dashboard export is optional and cannot interrupt cancellation/reconciliation.
        try:
            from .dashboard import publish_snapshot

            publish_snapshot(self.service)
        except Exception as error:  # noqa: BLE001 - telemetry must not change trading behavior
            self.store.log("dashboard_export_failed", {"error": safe_error(error)})
        return {"status": "reconciled", "at": now()}

    @staticmethod
    def planned_trade(thesis):
        return (thesis.get("execution") or {}).get("status") == "deferred" and thesis["decision"][
            "action"
        ] not in {"HOLD", "WATCH"}

    def evidence_at(self, thesis):
        """When the evidence behind a thesis was collected; execution checks news from that moment."""
        if self.planned_trade(thesis):
            fetched = ((self.store.get(thesis["run_key"], "research_result") or {}).get("evidence", {})).get(
                "fetched_at"
            )
            if fetched:
                return min(dt(fetched), dt(thesis["reviewed_at"]))
        return dt(thesis["reviewed_at"])

    def overnight_session(self, local, days):
        """Date of the session whose opening plan may be researched now, or None."""
        hour = self.cfg.overnight_research_hour
        if hour is None:
            return None
        date = local.date().isoformat()
        if days and local.time() < time.fromisoformat(days[0]["open"]):
            return date
        if local.hour < hour:
            return None
        if days and (self.store.get(date + ":postclose", "job") or {}).get("status") != "complete":
            return None  # Today's report comes first.
        tomorrow = (local.date() + timedelta(days=1)).isoformat()
        return tomorrow if self.service.broker.calendar(tomorrow, tomorrow) else None

    def overnight_research(self, session, local):
        slot = session + ":preopen"
        if (self.store.get(slot, "job") or {}).get("status") == "complete":
            return {"status": "cadence already handled"}
        # A run's spending authority belongs to the New York day it starts on.
        if (local + timedelta(seconds=self.cfg.research_max_seconds)).date() != local.date():
            return {"status": "overnight research resumes after midnight"}
        result = self.research_batch(slot, "preopen")
        unfunded = any(
            str(outcome.get("status", "")).startswith(("research funding unavailable", "daily model budget"))
            for outcome in result["outcomes"]
        )
        if unfunded and local.date().isoformat() != session:
            return result  # The daily allowance renews at midnight, before the session.
        if not result.get("pending"):
            self.store.put(slot, {"status": "complete", "at": now()}, "job")
        return result

    def _tick(self, event):
        self.maintain()
        pending = self.resume_pending_research()
        if pending is not None:
            return pending
        current = now()
        clock = self.service.broker.clock()
        local = current.astimezone(ZoneInfo("America/New_York"))
        date = local.date().isoformat()
        days = self.service.broker.calendar(date, date)
        study = self.store.get("active", "paper_study")
        if study is not None and any(
            item.get("status") in {"starting", "pending"} for item in self.store.items("paper_slot_pending")
        ):
            from .paper_dispatch import dispatch

            return dispatch(self, study, clock, days[0] if days else None)
        if (
            study is None
            and not self.service.kill_path.exists()
            and current < dt(execution_end(self.store, self.cfg))
        ):
            session = self.overnight_session(local, days)
            if session is not None:
                return self.overnight_research(session, local)
        if not days:
            return {"status": "non-trading day; reconciled"}
        day = days[0]
        opening = datetime.fromisoformat(date + "T" + day["open"]).replace(tzinfo=local.tzinfo)
        closing = datetime.fromisoformat(date + "T" + day["close"]).replace(tzinfo=local.tzinfo)
        phase = None
        if opening - timedelta(minutes=self.cfg.preopen_minutes) <= local < opening:
            phase = "preopen"
        elif clock["is_open"] and opening <= local < closing:
            phase = "intraday"
        elif local >= closing + timedelta(minutes=16):
            phase = "postclose"
        if current >= dt(execution_end(self.store, self.cfg)):
            for order in self.store.active_orders():
                self.service.request_cancel(order)
            if phase == "postclose":
                return daily_report(self.service)
            return {
                "status": "experiment ended; positions remain open",
                "report": portfolio_report(self.service),
            }
        if study is not None:
            from .paper_dispatch import dispatch

            result = dispatch(self, study, clock, day)
            if phase == "postclose":
                result["daily_report"] = daily_report(self.service)
            return result
        if not phase:
            return {"status": "reconciled; outside research cadence"}
        if self.service.kill_path.exists() and phase != "postclose":
            return {"status": "paused; reconciliation continues"}
        slot = f"{date}:{phase}"
        if phase == "intraday":
            slot += ":" + str(int(current.timestamp()) // (self.cfg.trigger_minutes * 60))
        job = self.store.get(slot, "job")
        if job and job["status"] == "complete" and not (event and phase == "intraday"):
            return {"status": "cadence already handled"}
        if phase == "postclose":
            report = daily_report(self.service)
            if local.weekday() == 4 and not self.service.kill_path.exists():
                # Overnight research already reviews every symbol before Monday's open.
                weekly = (
                    self.research_batch(date + ":weekly", "weekly")
                    if self.cfg.overnight_research_hour is None
                    else {}
                )
                if weekly.get("pending"):
                    return {"status": "weekly research pending", "report": report, "research": weekly}
                self.store.log(
                    "weekly_strategy_review",
                    {
                        "report": report,
                        "note": "Review behavior separately from returns; no automatic parameter optimization",
                    },
                )
            self.store.put(slot, {"status": "complete", "at": now()}, "job")
            return report
        result = self.research_batch(slot, phase)
        if not result.get("pending"):
            self.store.put(slot, {"status": "complete", "at": now()}, "job")
        return result

    def close_stopped_research(self, job, stopped):
        """Close a run that cannot continue so it does not stop all later research."""
        receipt = self.graph.research_client.close_stopped(stopped.reference)
        key = job["key"]
        result = {
            "run_key": key,
            "charged_usd": receipt["settlement_usd"],
            "unknown_total": receipt["unknown_total"],
        }
        self.store.put(
            key,
            {
                "status": "failed",
                "at": now(),
                "key": key,
                "closed_symbol": job["state"]["symbol"],
                "charged_usd": receipt["settlement_usd"],
                "unknown_total": receipt["unknown_total"],
                "reason": f"research stopped at {stopped.stage or stopped.state}; closed",
            },
            "job",
        )
        self.store.log("research_stopped_closed", {**result, "stage": stopped.stage, "state": stopped.state})
        return {"status": "stopped research closed", **result}

    def stopped_today(self):
        # Its model calls already retried inside the run, so the symbol waits for the next market day.
        zone = ZoneInfo("America/New_York")
        today = now().astimezone(zone).date()
        return {
            job["closed_symbol"]
            for job in self.store.items("job")
            if job.get("closed_symbol") and dt(job["at"]).astimezone(zone).date() == today
        }

    def resume_pending_research(self):
        """Poll one saved invocation before opening another research admission."""
        from .research_client import STOPPED_STATES, ResearchPending

        pending = sorted(
            (
                job
                for job in self.store.items("job")
                if job.get("status") in {"running", "pending"} and isinstance(job.get("state"), dict)
            ),
            key=lambda job: job.get("at", ""),
        )
        if not pending:
            return None
        job = pending[0]
        key, payload = job["key"], job["state"]
        try:
            try:
                state = self.graph.invoke(payload)
            except ResearchPending as stopped:
                if stopped.state not in STOPPED_STATES:
                    raise
                return self.close_stopped_research(job, stopped)
        except ResearchPending as pending_result:
            return {
                "status": "research pending",
                "run_key": pending_result.reference["run_key"],
                "stage": pending_result.stage,
            }
        except Exception as error:  # noqa: BLE001 - preserve the frozen claim for operator review
            self.store.log("error", {"run_key": key, "error": safe_error(error)})
            return {"status": "research pending; review required", "run_key": key}
        self.store.put(key, {"status": "complete", "at": now(), "key": key}, "job")
        return {"status": "pending research completed", "run_key": key, "result": state}

    def screen(self, slot, symbols):
        """Free value estimates for stocks we do not hold, made once for each night's research."""
        if self.cfg.research_screen_ratio is None:
            return {}
        saved = self.store.get(slot, "screen")
        if saved is None:
            saved = {}
            for symbol in sorted(symbols):
                try:
                    saved[symbol] = self.service.baseline(symbol, self.last_price(symbol))
                except Exception as error:  # noqa: BLE001 - one company's data must not stop the rest
                    saved[symbol] = {"available": False, "reason": safe_error(error)}
            self.store.put(slot, saved, "screen")
            self.store.log("research_screen", {"slot": slot, "results": saved})
        return saved

    def screened_out(self, estimate):
        if estimate is None:
            return None
        if not estimate["available"]:
            return "not researched: " + estimate["reason"]
        if dec(estimate["value_to_price"]) < self.cfg.research_screen_ratio:
            return f"not researched: estimated value is {estimate['value_to_price']} times the price"
        return None

    @traced("runner.research_batch")
    def research_batch(self, slot, phase, symbols=None, study_id=None):
        from .research_client import ResearchPending

        snap = self.store.get("snapshot")
        pick = {}
        if symbols is None:
            if (
                phase == "preopen"
                and self.cfg.market_discovery
                and not study_id
                and not self.store.get("active", "paper_study")
            ):
                from .discovery import choose

                pick = choose(self.store, self.cfg, slot, now())
            symbols = set(self.cfg.research_universe) | {p["symbol"] for p in snap["positions"]}
        symbols = set(symbols)
        outcomes = []
        held = {p["symbol"] for p in snap["positions"]}
        stopped = self.stopped_today()
        screen = self.screen(slot, symbols - held) if phase == "preopen" else {}
        if phase == "intraday" and not study_id and self.cfg.research_screen_ratio is not None:
            # First coverage should not bypass last night's free screen at the opening bell.
            # Never filter a held position, a triggered review or an existing plan this way.
            saved = self.store.get(slot.split(":")[0] + ":preopen", "screen") or {}
            screen = {
                symbol: saved[symbol]
                for symbol in (symbols - held) & saved.keys()
                if not self.store.get(symbol, "thesis")
            }

        if pick:
            symbols.add(pick["symbol"])

        def priority(symbol):
            attempted = self.store.get(symbol, "research_attempt") or {}
            # Holdings first, then one discovery slot, then screened configured stocks.
            return (
                symbol not in held,
                symbol != pick.get("symbol"),
                symbol in self.cfg.research_only_universe,
                -dec(screen.get(symbol, {}).get("value_to_price", 0)),
                attempted.get("at", ""),
                symbol,
            )

        for symbol in sorted(symbols, key=priority):
            key = slot + ":" + symbol
            job = self.store.get(key, "job")
            if job and job["status"] == "complete":
                continue
            if job and job["status"] == "pending":
                outcomes.append({"symbol": symbol, "status": "pending"})
                break
            try:
                thesis = self.store.get(symbol, "thesis")
                deferred = (
                    phase == "intraday"
                    and thesis
                    and (thesis.get("execution") or {}).get("status") == "deferred"
                    and self.plan_is_fresh(thesis)
                )
                if deferred and is_protective_exit(Decision.model_validate(thesis["decision"])):
                    due, reason = False, "protective exit is waiting"  # Never traded for more research.
                else:
                    due, reason = self.due(symbol, phase)
                pending = deferred and not due
                if (
                    pending
                    and thesis["decision"]["action"] in {"WATCH", "HOLD"}
                    and (job or {}).get("status") != "running"
                ):
                    # Older releases deferred even non-trades. A completed observation has
                    # nothing to execute. Never reopen its frozen workflow after an upgrade.
                    outcomes.append({"symbol": symbol, "status": "no order planned"})
                    continue
                if pending and self.planned_trade(thesis):
                    # Executing uses up the plan, even when refused. Wait out wide opening
                    # spreads or a price beyond the limit while the research is still fresh.
                    waiting = self.service.evaluate(thesis["decision"])[0]
                    if waiting:
                        outcomes.append(
                            {"symbol": symbol, "status": "planned trade waiting: " + "; ".join(waiting)}
                        )
                        continue
                run_key = thesis["run_key"] if pending else key
                cached = self.store.get(run_key, "research_result")
                if not cached:
                    if not due:
                        outcomes.append({"symbol": symbol, "status": reason})
                        continue
                    refused = self.screened_out(screen.get(symbol))
                    if refused:
                        outcomes.append({"symbol": symbol, "status": refused})
                        continue
                    if symbol in stopped or (job or {}).get("closed_symbol"):
                        outcomes.append(
                            {"symbol": symbol, "status": "research stopped earlier today; not retried"}
                        )
                        continue
                    spending = spending_status(self.store, self.cfg.research_daily_cost_usd)
                    if spending["unbounded_unknown_runs"]:
                        outcomes.append({"symbol": symbol, "status": "unbounded model usage unresolved"})
                        continue
                    if spending["unknown_usage_runs"]:
                        outcomes.append({"symbol": symbol, "status": "unknown model usage unresolved"})
                        continue
                    if spending["unresolved_testing_runs"]:
                        outcomes.append({"symbol": symbol, "status": "explicit testing usage unresolved"})
                        continue
                    if spending["ordinary_remaining_usd"] <= 0:
                        outcomes.append({"symbol": symbol, "status": "daily model budget exhausted"})
                        continue
                if (
                    job
                    and job["status"] == "failed"
                    and now() - dt(job["at"]) < timedelta(minutes=self.cfg.event_debounce_minutes)
                ):
                    outcomes.append({"symbol": symbol, "status": "failed research cooldown"})
                    continue
                if pending:
                    due, reason = True, "evaluate deferred decision with fresh execution data"
                if job and job["status"] == "running":
                    self.store.log(
                        "interruption", {"run_key": key, "note": "Recovering interrupted finite graph"}
                    )
                elif not cached and getattr(self.graph, "research_client", None) is not None:
                    # The first durable stage applies this same gate. Starting a run it would
                    # refuse leaves a blocked workflow and a pending job that stops later research.
                    refusal = funding_gate(self.store, self.cfg, now())
                    if refusal:
                        outcomes.append(
                            {"symbol": symbol, "status": "research funding unavailable: " + refusal}
                        )
                        continue
                payload = {
                    "symbol": symbol,
                    "run_key": run_key,
                    "research_only": phase in {"preopen", "weekly"} or symbol not in self.cfg.universe,
                    **({"discovery": pick} if symbol == pick.get("symbol") else {}),
                    "trigger": (
                        f"Discovery {pick['strategy']} on {pick['day']}. Independently verify the screen, latest filings and any deal terms and break risk. Research only."
                        if symbol == pick.get("symbol")
                        else reason
                    ),
                    "fresh": not cached,
                    **({"study_id": study_id, "study_stratum": "safety"} if study_id else {}),
                }
                running = {"status": "running", "at": now()}
                if getattr(self.graph, "research_client", None) is not None:
                    running.update(key=key, state=payload)
                self.store.put(key, running, "job")
                if not cached:
                    self.store.put(symbol, {"at": now()}, "research_attempt")
                state = self.graph.invoke(payload)
                self.store.put(key, {"status": "complete", "at": now()}, "job")
                d = state["decision"]
                outcomes.append(
                    {
                        "symbol": symbol,
                        "action": d["action"],
                        "confidence": d["confidence"],
                        "execution": state["execution"]["status"],
                        "trigger": payload["trigger"],
                    }
                )
            except ResearchPending as pending_result:
                self.store.put(
                    key,
                    {"status": "pending", "at": now(), "key": key, "state": payload},
                    "job",
                )
                outcomes.append({"symbol": symbol, "status": "pending", "stage": pending_result.stage})
                break
            except Exception as error:  # noqa: BLE001 - persist failure at the execution boundary
                self.store.put(key, {"status": "failed", "at": now()}, "job")
                self.store.log("error", {"run_key": key, "error": safe_error(error)})
                outcomes.append({"symbol": symbol, "error": safe_error(error)})
        # Ranking is an explicit qualitative model score, not a promise of expected return.
        outcomes.sort(key=lambda x: dec(x.get("confidence", "0")), reverse=True)
        self.store.log("opportunity_ranking", {"slot": slot, "outcomes": outcomes})
        return {
            "slot": slot,
            "outcomes": outcomes,
            "pending": any(o.get("status") == "pending" for o in outcomes),
        }
