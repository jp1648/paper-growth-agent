# Operations and recovery

## Account authority and persistence

Keep the SQLite database, its WAL during backups, and `control_dir` on persistent local storage. Use a SQLite-consistent backup or stop the service before copying all database files. Do not delete them to recover an error. They contain experiment identities, evidence at decision time, activities, durable order IDs, decisions, costs and interruptions.

One host and OS user must own execution for an account. Account-specific POSIX locks serialize reconciliation/gate/submission and prevent overlapping scheduled runs. An account-to-ledger binding rejects a second database for the same account. This is not a distributed lock; do not deploy multiple hosts or change the control directory to bypass it.

Stop schedulers/listeners before changing experiments or credentials. `init --new-experiment` is the only reset operation. Prepare a fresh dedicated paper account and set its new paper keys; initialization verifies no holdings/orders and cash/equity equal configured initial capital. A new UUID scopes all subsequent records; previous experiment records remain in the same database. The app never resets brokerage balances or losses automatically. Alpaca account creation/reset is an explicit operator action in its dashboard.

## Startup and reconciliation

Startup, reconnect, every minute tick and every submission reconcile the account, positions, open/tracked orders and paginated activities. Account snapshots are not atomic: fills and activities can become visible at different moments. Any quantity/cash/order-fill mismatch pauses new execution until subsequent snapshots agree. A two-cent cash tolerance allows broker rounding; it does not allow spending beyond observed cash.

No open-order event directly debits cash or creates holdings. Only confirmed execution activities enter the audit replay, keyed by immutable broker activity ID. Broker holdings and average cost are reported directly; a separate average-cost realized-P/L audit can differ from Alpaca's basis convention. Activity revisions, missing fills, unknown positions, negative cash, shorts and unexplained corporate actions fail closed.

A failed report can show the last successful snapshot with its timestamp and `reconciliation.ok=false`; that is not a current account claim. Inspect the journal and actual broker account before resuming. Reconciliation retries naturally on subsequent scheduler ticks; the same failure is never silently marked successful.

## Submission uncertainty and order lifecycle

An approved intent is committed before POST and has a deterministic client order ID. Retry with the **same** run/intent key. On an ambiguous timeout/5xx/duplicate response, the app looks up that ID. If absent or the lookup fails, its reservation remains and new trading pauses. Subsequent reconciliation resolves an eventually visible order without issuing another POST.

A process crash between durable preparation and POST is also deliberately ambiguous. A missing broker order cannot prove the POST did not arrive. The first version has no automatic abandonment/retry timer. Investigate with Alpaca; do not hand-edit the database, change the intent key to evade the pause, or claim execution. If the broker can never resolve the ambiguity, stop the old experiment and explicitly create a new dedicated paper account/experiment while preserving its history and canceling any old account orders through the broker.

Partial fills retain only the unfilled-buy reservation plus its fee buffer. Canceled/expired/rejected orders release the unfilled remainder. `pending_cancel`, `pending_replace`, `suspended`, `done_for_day` and unrecognized nonterminal states remain reserved until terminal confirmation. A subsequent confirmed fill after cancellation is still reconciled. Stale order snapshots cannot reduce cumulative filled quantity or resurrect a terminal order.

There is no discretionary reasoning in the execution node. Every attempted trade uses fresh quote/halt/asset/calendar checks and re-fetches account state immediately before the final deterministic gate. Same-symbol outstanding orders block new conflicting intents. The risk gate never uses pending sale proceeds, leveraged buying power or anticipated fills.

## Halts, feeds and downtime

Quotes carry source, feed, coverage, timestamp and delay flags. The initial experiment uses free real-time IEX quotes for US stocks, including NYSE- and Nasdaq-listed companies; coverage is IEX only. Configuration also accepts an explicit `sip` upgrade with the appropriate entitlement. Delayed feeds and quotes from an unexpected feed are rejected. Staleness, halt, limit-price and cash checks apply equally to both feeds. Entitlement failures never trigger a feed switch; they block execution until access is available. The data feed does not direct orders to a particular venue: paper execution remains simulated by Alpaca against NBBO.

Basic quote streaming is limited to 30 symbols. Keep the initial universe within that limit; subscription failures are recorded and bounded REST polling remains the fallback. IEX can have sparse quotes/bars: stale quotes still block orders and missing session marks still fail the benchmark report. Do not relax freshness rules to hide missing data. Review these failures and execution outcomes before upgrading; retain the recorded feed on historical decisions and daily samples.

The public Nasdaq Trader trading-halt bulletin is polled, its publication timestamp and item count checked, and active/scheduled resumptions parsed in New York time. Unknown/stale halt status blocks orders. Bulletin publication latency means this is not a guarantee that a just-announced halt is visible instantaneously; the broker remains the ultimate execution venue gate. A fresh quote alone is never treated as proof that trading is not halted.

Streams connect only to the paper order channel and Alpaca data/news channels. Reconnect backoff is bounded at 60 seconds. REST polling continues if streams fail or news entitlement is unavailable; absent required research/news evidence prevents the affected research run. Quote ticks are coalesced, not sent to an LLM. The fixed polling cadence and account locks bound execution wakeups. A separate `maintain` subprocess reconciles and requests cancellations while finite research runs are in flight; model latency does not block account maintenance. Order events wake maintenance, news events can wake research, and periodic wakeups respect the normal research cadence. Child processes are terminated on timeout/shutdown, with forced termination after a bounded grace period.

Missed monitoring is recorded when heartbeat gaps exceed three polling intervals. Missed daily sessions are listed in later reports, not synthesized. The system cannot know events while the entire host is offline; reconciliation on return discovers broker fills that occurred during the interruption. Use an external service supervisor/alerting system to detect an offline host.

## Pause, cancellation and liquidation

`kill --reason ...` writes the persistent pause flag before waiting for the execution lock and requests cancellation of broker open orders even when reconciliation failed. Subsequent ticks continue cancellation/reconciliation. A POST already in flight can still be accepted, and a cancellation request can still fill. Inspect broker-confirmed terminal status. The flag survives restart.

`resume` clears the pause only after reconciliation succeeds. It does not change risk limits. Liquidation is separate: create a SELL decision and run `execute ... --intent-key ...`, Broker-interface trades are outside the approved-intent ledger and pause automated execution; do not treat them as a transparent substitute for an approved SELL. Whole-share rules, market eligibility, freshness, cooldown and turnover limits still apply to agent SELLs. There is no unconditional emergency market-liquidation API in this version.

## Deposits, withdrawals and corporate actions

Capital movements must be explicit. When a recorded CSD/CSW activity pauses reconciliation, acknowledge its exact signed amount and reason:

```json
{"id":"actual-broker-activity-id","cash":"1000.00","reason":"Explicit additional experimental capital"}
```

```sh
uv run paper-agent acknowledge-adjustment contribution.json
```

Fees/dividends with supported cash activity codes are automatically journaled and replayed. Unsupported corporate actions are recorded and pause trading. Use a broker-verified adjustment referencing that activity, never a fabricated fill:

```json
{
  "id": "actual-split-activity-id",
  "cash": "0",
  "reason": "Broker-confirmed 2-for-1 split; 10 shares become 20, total basis unchanged",
  "positions": {"AAPL": {"quantity_delta": "10", "basis_delta": "0"}}
}
```

The adjustment is logged and must reconcile with broker positions/cash before trading resumes. A corporate action creating fractional holdings may need explicit broker handling; the agent does not submit fractional orders. Keep original activity and adjustment provenance for audit.

## Experiment end and evaluation

At the configured end timestamp, all new execution stops and pending orders are canceled; positions are not liquidated. Reporting/reconciliation can continue. Use the first post-close report at/after the end as the completed regular-session valuation, and retain the end timestamp in the report.

Operational success means correct identity/endpoint enforcement, idempotent lifecycle recovery, coherent reconciliation, useful evidence/decisions and visible failures. Investment performance is a separate observation. Short paper experiments cannot establish reliable long-term alpha; paper fills are not real liquidity or slippage evidence.

Benchmark comparisons require regular-session data for the portfolio and both ETFs on matching dates. When missing, the daily benchmark report fails explicitly. Final-minute closes can differ from official auction closing prices. Daily comparison marks use the same configured feed (initially IEX) for portfolio and benchmarks and identify its coverage; broker-reported equity remains separate. IEX marks are venue observations, not official consolidated closes.

Record data costs with `record-data-cost 25.00 --reason 'Monthly data subscription allocation'`. Set model token rates before research; the Deep Agents team requires them to enforce estimated spend limits. Failed calls with unknown billed usage are reported as unknown costs, never zero. Costs are not deducted from simulated portfolio equity.


## Research team recovery

See [research architecture and APIs](research.md). Each finite run shares model/tool/cost/time budgets across the lead and specialists. Failures produce an audit record and stop before execution. Completed research is saved under the stable run key before submission; retries restore it without repeating model calls and complete any interrupted journal/thesis writes. Interrupted, incomplete research can be investigated again; that may incur additional model cost, and the prior audit events remain. Scratch files are virtual and ephemeral, not a resumable host filesystem.

For targeted news reviews, the catalyst analyst runs first. Fresh business and valuation reports can be reused only if it finds no need for deeper reassessment. Their original timestamps remain unchanged, so repeated news checks cannot extend their freshness. Adversarial review always runs. Full/weekly/deadline reviews rerun all specialists. Do not reuse an old run key for a genuinely new review.

Model/tool/deadline exhaustion, missing specialists, malformed outputs, unknown source IDs, or mismatched calculated valuations prevent new orders. Automatic summarizer calls are disabled so they cannot bypass spend accounting; oversized context stops the run. Limits are engineering defaults, not research-quality or portfolio-performance guarantees. Per-investigation limits are supplemented by `research_daily_cost_usd`, a durable aggregate estimate across symbols, restarts and experiments in the same ledger. A transaction reserves up to the per-run ceiling (or remaining daily allowance) before API work. Completed runs replace reservations with estimated usage; unknown usage and crashed runs retain conservative allowances. Runs are charged to their New York start date. Calls already in flight can finish after midnight, but the investigation cannot initiate further calls on yesterday’s reservation. A fresh date restores that day’s allowance; never delete reservations to recover spend. The cap covers only this service’s configured model usage, not unrelated uses of the API key, subscriptions or tools added later. Actual provider billing can differ. Zero disables new paid research while monitoring/reconciliation/reporting continue. Previously approved deferred decisions can still pass fresh execution checks; use `kill` to disable all new orders.

## Find out why nothing was bought, without AI

`paper-agent diagnose` explains the latest saved run for every company. It checks each step in order: evidence, filing pages, starting valuation, repeated arithmetic, analyst reports, chosen value, price against value, the most we may pay (with every deduction), stops, the price test, decision, execution and cost. It names the first problem and ends with `buy`, `sell`, `do not buy`, `stopped`, `would buy now` or `unfinished`. It recomputes the price test with the current rule, so an older run shows what it would decide today; `would buy now` marks an older or research-only run whose numbers pass. It makes no model, broker or network call and opens the ledger read-only, so it is safe on the live system. Use `--symbol PG` or `--run-key KEY` for one run, `--json` for full detail, and `--export FILE` to save runs for `--input FILE` elsewhere. Exports hold private research; do not commit them.

`uv run pytest -q tests/test_rehearsal.py` runs the whole product offline in seconds: SEC response, code valuation, reports, gates, overnight plan, next open and order. It uses filed numbers for five companies with scripted filing pages, analysts, prices and broker. The scripted analysts behave like the real ones did: they leave risks without a figure and the lead always proposes to wait. Every purchase and every refusal therefore comes from code.

Before any model is paid, code reads five key sections of the latest 10-K and the latest 10-Q cash-flow statement, then builds a starting valuation from filed facts (`trader/valuation_baseline.py`). Its rules are a 9% required return, ten years, growth from three years of reported revenue capped at 15%, and a second case with spending equal to depreciation and growth capped at 5%. Analysts test and adjust that starting point. Missing facts or unfamiliar filing layouts are recorded as gaps and never guessed. The values are arithmetic under stated rules, not advice or approval. The same valuation ranks the nightly stock screen. BUY and ADD must also meet the [price test](how-it-trades.md).

## Container operation

See the README Docker commands. State and account locks are persistent bind mounts, credentials are a runtime secret, no ports or Docker socket are exposed, and the container runs as the host UID/GID with a read-only root filesystem. Only one container/host execution owner is supported. Keep the Mac awake, connected, and Docker running. Container health checks cover recent monitoring and reconciliation; they do not certify investment quality, every feed’s availability, or model credentials. Docker restart policies act on exit, not an unhealthy status. Push alerts and an external host-offline watchdog are not configured.


## Review hardening and backup recovery

Maintenance attempts expiry/end-of-experiment cancellation before replay, so a reconciliation discrepancy cannot prevent risk-reducing cancellation. Cancellation verifies the broker account identity. Broker order identity, symbol, side, quantity, limit, session eligibility and replacement metadata must match the approved intent. Fills without a matching approved order pause trading. Accounting sorts timezone-aware execution instants, not timestamp strings.

With `overnight_research_hour` set (New York time, 18–23), research runs the evening before each trading day instead of in the last `preopen_minutes`, tradable symbols first, and anything unfinished continues after midnight until the open. A run never starts if it could cross midnight, because its spending authority belongs to the day it starts on. Friday's separate weekly research is skipped. After the open the saved plan is carried out through the risk, market-change, filing and `research_cache_hours` freshness checks. A planned trade that the market does not yet allow (for example a wide spread or a price past its limit) waits and is checked again each `trigger_minutes` while the research is fresh. See [how the agent decides and trades](how-it-trades.md) for what triggers paid research.

Premarket/weekly runs save a deferred decision without submitting an order. During a regular session the same immutable research can be reused without another model charge only within its cache/review window and while neither price nor filings have changed enough to need a new review. Execution still checks fresh quotes, halts, account state and all limits; the order is priced from the live quote and never worse than the approved limit. `research SYMBOL --run-key KEY --defer-execution` uses this deferred path. Failed runs have a debounce interval, held stocks have priority, and other stocks rotate by least recent research attempt to reduce budget starvation.

For an authorized bounded test beyond the normal daily budget, use `paper-agent --config /run/config.toml research AAPL --run-key held-aapl-20261110-7fec6cc-1 --defer-execution --testing --max-cost 5`. Testing requires deferred execution and an explicit per-run USD cap; prior charges stay counted, unsettled costs and active studies block admission, and model/tool/context/time limits remain enforced. The cap changes only the in-memory run settings. Closed-market deferred research uses a separate non-executable historical reference from the last validated regular-session minute bar near the latest completed session close, with session bounds, retrieval time, feed and source recorded; it does not create a bid/ask quote or replace execution-time quote checks. For a paused held-position review, run under listener exclusion and the durable acceptance pause guard: temporarily unpause, then restore the exact pause before restarting the listener; the command does not provide that supervision itself.

The pause flag also blocks direct CLI research, but daily reports and maintenance continue. A successful daily report is immutable. Mixing market-data feeds within a benchmark history requires explicit rebaselining; the app refuses to silently compare unlike feeds. Returns through nonpositive comparison equity are null. SQLite reports are read under the account lock. Quote-stream persistence is limited to one update per second per symbol; order hints remain immediate.

Maintenance creates a SQLite-consistent backup once per UTC date under `state/backups/ledger-YYYY-MM-DD.sqlite`. `paper-agent backup` ensures that day's backup exists; it does not overwrite it or promise a current-minute snapshot. Backups include committed WAL data, use private file permissions and pass integrity and experiment-identity checks before publication and on reuse. Symlinks, corrupt files and mismatched experiments fail without overwriting the evidence. Publication flushes the closed database before rename and the containing directory afterward; a flush error is a failure, even if the renamed file already exists. They are local disaster-recovery copies, not protection against loss of the host. Copy backups and the account control directory to operator-managed protected storage. Keep them private: they contain portfolio and research history. No automatic retention/deletion is enabled.

Before each order POST, the executor also publishes a private `backups/intent-<hash>.sqlite` checkpoint containing the exact prepared intent and prior ledger history. Publication and verification must succeed before submission. Disk failure rejects the intent without a POST; a fresh risk check after disk work prevents submitting stale inputs. Checkpoints are immutable per experiment/intent and are not automatically deleted.

For cloud execution, configure `checkpoint_bucket` to require off-host replication before every POST. The GCE service identity needs object create/get access to a private bucket with public access prevention and uniform bucket-level access. No static storage key is used. Uploads use `ifGenerationMatch=0`; existing or ambiguously uploaded objects must pass identity, size and exact-generation SHA-256 read-back verification. No second upload is attempted after a timeout. Storage failure rejects the order, including exits; an operator must address the failure, never bypass it. Without this setting, only the local checkpoint is required, which is insufficient for a live release. Full-ledger checkpoints consume storage/network per order; monitor growth and storage costs separately from model spend. Administrator access and disaster recovery of the cloud project remain separate risks.

`executor_fence = true` additionally requires every broker mutation to match the GCE instance ID, project number and full metadata zone in `executor-owner.json` in the same bucket. Reads remain available when ownership cannot be verified. The object must have integer `version: 1` and string `instance_id`, `project_number`, and `zone` fields. Only the trusted operator may replace this record; the executor's create/read IAM cannot overwrite the existing object. There is no expiry or automatic takeover. Before a generation-conditional ownership transfer, stop the old VM and independently verify its exact instance ID is TERMINATED, restore/reconcile the new ledger while paused, then assign the new VM. A registry update alone does not fence an already-authorized in-flight request. Cross-host fault drills remain a pending deployment prerequisite. The submission callback reruns shared risk checks after ownership I/O, immediately before the broker POST; rejection or check failure produces a rejected intent without a broker request.

Use `uv run python deploy/transfer-executor.py --bucket BUCKET --project PROJECT --zone ZONE --name TARGET_VM` to prepare a read-only ownership plan. The existing owner object must include `project_id` and `instance_name` in addition to its metadata identity. For a different target, the plan requires the exact pinned source VM to be TERMINATED and the target RUNNING. Applying requires both `--apply` and `--expected-generation GENERATION` from the reviewed plan. The command rechecks source shutdown before a conditional object write, retains the previous identity/generation in the new record and verifies read-back. A conflict, timeout or changed identity is a failure, never permission to retry blindly. It does not stop/start VMs, restore state, clear pause or certify target ledger readiness. Coordinate administrators so nobody restarts the old host during transfer; reconcile any in-flight broker calls before resuming.

To recover, stop the container and any other account process. Preserve the damaged database and its WAL/SHM files for investigation. Restore the verified backup/checkpoint to the **original absolute database path**, with the original control-directory account binding and pause flag, and do not run `init`. Start paused; reconcile with the broker before `resume`. A daily backup can predate an in-flight intent: an unknown external order/fill must pause the restored account. Use the newest verified checkpoint/journal containing the approved intent; never submit another trade to compensate for a missing record. A checkpoint may have been written before a POST that never happened. If its prepared intent has no broker order, reconciliation deliberately stays blocked for investigation; the file alone is not permission to retry or release a reservation.

The container has CPU, memory and process limits. The CLI prevents a second listener for the same account/control directory on the same OS. Health remains an operational reconciliation check, not a certificate that OpenAI, research quality, or all data feeds are ready. Unknown-cost API failures retain their reserved daily allowance; a budget reservation is not a confirmed provider charge.

## Telegram research, summaries and fill alerts

After activation, maintenance delivers one brief per completed paper review, including WATCH,
HOLD and research-only companies, even when no order follows. Each brief uses the original
decision and reference price, describes both sides of the case, and links up to two cited SEC
filings when available. An alert is a research snapshot. Only the separate broker fill message
confirms a fill. Free screens are summarized separately.

The first maintenance pass records the current journal position so old reviews are skipped.
Subsequent passes handle one queued decision at a time in commit order, with a stable
`research-decision:` identifier per run. Rate limits use the existing bounded retry policy.
Unknown deliveries require manual resolution. The cursor advances past an unknown delivery
so it cannot repeatedly block later reports.

Daily summaries cover the interval since the last successful summary, up to seven days.
They show the latest free screen, distinct symbols delayed by the daily budget, remaining
daily allowance and the amount required to start another run. The total approved allocation
is tracked separately. Costs are ledger estimates. Error counts include repeated failures.
Manifest mismatches identify affected configured symbols without forwarding raw exceptions.
A decision with a saved price test shows its reference price, base value, buy limit, largest
deduction and any warning that combined stresses fell below bear value before the margin.
When scenario weighting is enabled, the summary includes expected equity value before the
safety margin. The downside risk total describes the stress path and must not be subtracted
again from weighted value. Reference prices can be historical. A limit is not an order or
evidence of a fill.

Set `TELEGRAM_BOT_TOKEN` and numeric `TELEGRAM_CHAT_ID` in the executor's private
runtime environment. Create the bot with Telegram's BotFather and start its
private chat before linking it. Never put either value in tracked configuration.
The optional notifier activates on the first maintenance cycle with both values
present and sends fill alerts only for broker `FILL` activities timestamped after activation.
Each partial fill has its own activity ID and alert; an alert does not imply the
whole order completed. Alerts identify paper trading explicitly.

The existing ledger records `telegram_notification` delivery status by fill ID,
including returned message IDs. Reconciliation and risk checks run before the
notifier. Notification failures cannot authorize or submit trades.

Delivery favors avoiding duplicate alerts: the attempt is durably recorded before
sending. A timeout or process interruption leaves `unknown`; an explicit API
failure leaves `rejected`. Neither is automatically resent because Telegram's
`sendMessage` endpoint has no idempotency key. Review these journal events when
troubleshooting missed alerts. Repeated reconciliation never resends a recorded
fill. Telegram credentials are redacted from telemetry; raw request URLs and
provider error bodies are never journaled.

### Budget warnings and daily summary

The same chat also receives:

- **Budget warnings**, once per approved budget and level: low (less than two
  full runs left), used (less than one full run, so new research is refused),
  expiring within three days, and expired. Money held for a run in progress is
  not counted as spent.
- **One summary per market day**, after the close and any weekly research, or at
  8 pm New York time if research is still running. It lists trades, each research
  decision with its first stated reason, any order outcome, cost and remaining
  budget. Each summary covers the time since the last one delivered, so work
  that finishes late appears the next day. The reasons are the model's own words.

Both use the delivery rules above: an uncertain send is never repeated.

## Missing-monitor heartbeat drill

Run only while trading is paused and the executor itself is healthy. Confirm
that the existing missing-heartbeat policy is enabled and that its notification
channel is the intended operator. Preserve the policy threshold; do not lower it
to manufacture a passing result. Record the last actual metric timestamp and
existing incidents before starting.

Before stopping `always-on-health.timer` and its oneshot service, install and
verify a separate transient systemd restoration timer (for example, twelve
minutes) that starts `always-on-health.timer`. If the restoration timer cannot
be confirmed active, do not stop publishing. Keep the executor and its internal
maintenance running; this isolates metric-publisher failure, not whole-host loss.

Observe Cloud Monitoring until its normal absence duration plus evaluation
latency elapses. Match a newly opened missing-heartbeat incident to an actually
received notification, recording timestamps and identity privately. A configured
channel, an empty incident query, or a successful metric POST is not proof of
notification delivery. Check the returned API field names when filtering.

Restore the health timer and run its service once, even when the drill fails.
Verify a fresh cloud metric and subsequent incident resolution. Remove the
transient restoration timer only after publishing has recovered. Preserve the
original pause, broker ledger and positions. If interrupted, inspect the actual
systemd timer/service and incident states before doing anything else; do not
restart the drill from a remembered status. A whole-host/zone outage still needs
separate evidence.


### Verified whole-host alert/restart drill

On November 7, 2026 UTC, a controlled stop of the paused paper executor proved
independent missing-heartbeat detection and same-host recovery. Preflight required
fresh reconciliation, no working orders and the existing pause. A separate local
watchdog bounded restart to twelve minutes; the normal observation loop restarted
the VM when the incident opened. Do not rely on a timer on the stopped host.

Observed timings: last heartbeat00:29:14, VM TERMINATED00:30:31, alert00:36:27,
VM RUNNING00:36:53, recovered healthy metric00:40:08, automatic closure00:44:01.
Both opening and recovery emails matched the cloud incident and passed Gmail
DKIM/SPF/DMARC checks. The three-minute monitor boot delay contributes to recovery
notification latency. These timings are measurements, not delivery guarantees.

After restart, check the original VM identity, deployed artifact, active executor
and monitor timer, external pause, fresh broker reconciliation, working orders and
unchanged ledger/history. Temporary `/tmp` scripts may be removed by boot; restore
only the diagnostic script, never an old operational ledger. External ephemeral
IP addresses can change; use IAP/instance identity rather than a remembered IP.
This drill retained the existing one-share paper position. It does not prove
replacement-host failover, an in-flight broker request, disk loss or zone recovery.

## US market discovery

Set `market_discovery = true` on both executor and worker. Install the matching
`deploy/trader-discovery.service` and `deploy/trader-discovery.timer` systemd units on
the executor host, reload systemd and enable the timer. The timer runs at 18:30 and
20:30 New York time on weekdays. The second pass skips a completed session. To
catch up, start the service once. It runs `python -m trader.discovery --config CONFIG`
in the executor container with its normal environment. This command uses read-only
market APIs and writes to the active ledger. It never calls a model or submits orders.
Requires an initialized account, SEC contact, Alpaca historical SIP access and a
running, unpaused experiment outside a controlled study. Disable the timer and setting
between runs to stop discovery. Preserve the ledger and original decision artifacts.

The scanner joins active Alpaca US equities to unambiguous SEC exchange tickers.
It requires a tradable listing, a simple one-to-five-letter ticker, common-stock
name filters, a completed session close of at least $5 and $2M of price times
volume. This excludes OTC, many share classes, funds, foreign receipts and illiquid
names. Exchange and name filters are heuristics. New listings and missing or
nonstandard filings can be absent. Historical SIP bars never replace execution quotes.

- Deep value ranks the lower of earnings and free cash flow yields, both at least 8%.
- Growth at a reasonable price requires 10–100% annual sales growth, 4% earnings
  yield and 3% cash yield. Growth is capped at 30% for ranking.
- Quality requires 15% cash margin, 10% net margin, cash from operations covering
  income, and 4% cash yield. Rank uses margin times yield capped at 12%.
- Special situations rank the latest eligible definitive merger proxy or tender
  response per issuer over 60 days. Possible cash spreads rank by offer divided
  by the historical close less one, from above zero through 30%. Ambiguous terms,
  amendments and unparsed documents remain filing leads. Always verify current deal
  status, approvals, timing, financing, costs and potential losses on failure.
  The feed does not establish a hedged, executable or risk-free trade.

Financial rankings require aligned annual SEC frames (same period and accession),
positive earnings and cash after reported PP&E purchases, and exclude financial
SICs 6000–6799 and multi-ticker issuers. Estimated capitalization uses annual diluted
average shares times session close. Check splits, one-time items and share changes
before relying on any ratio. These are screening inputs, separate from the normalized
scenario valuation. Up to five names per strategy are retained in `market_discovery`
and three shown per strategy in Telegram, with missing-source warnings. Failed
coverage checks leave the previous report intact. Inspect systemd exit status and
the report date before relying on it.

The ordinary preopen runner prioritizes holdings, then at most one outside name
from a screen no older than five days, then existing configured coverage. A nine-day
rotation favors value and cash deals (three slots each), with one each for growth,
quality and other filings. Empty categories fall back to value then deals and the
other strategies. Existing theses, recently attempted names and changed CIKs are
skipped. A frozen session pick and scoped issuer identity bind the research manifest.
No extra funding is granted. The regular budget, pause, workflow and execution
controls remain in force. Outside symbols cannot place orders or create deferred
trade plans. A screen or ranking is not a completed analyst review.

## Intraday Robinhood screens

Enable `robinhood_intraday` with the same configuration on both services. This is
independent of model access through `robinhood_enabled`. Keep evening discovery
enabled for merger inputs. Use the existing private Robinhood OAuth connection.
The intraday client admits only `preview_scan`, `get_earnings_calendar` and
`get_equity_quotes`. It cannot edit saved scans, inspect accounts or trade.
A rejected catalog initialization may refresh OAuth once under the token lock.
A tool call with an uncertain result stays blocked until reconciled.

Install the matching `deploy/trader-intraday.service` and `deploy/trader-intraday.timer`.
Replace the root, home and control placeholders with the executor's absolute
paths. Match its service UID and GID. Set `TRADER_INTRADAY_IMAGE` in a root-only
`/etc/trader-intraday.env` to the pinned image digest. The root's .env must be
systemd compatible. Only Telegram and OpenAI variables pass to the container.
Reload systemd and enable the timer. This job needs Docker, the existing ledger,
controls and Robinhood authorization. It runs independently of the broker process.

At 10:30 and 14:30 New York time, allow 15 minutes to start on scheduled NYSE
sessions. Skip the afternoon on early closes. The calendar cannot detect
unscheduled halts. Pauses, controlled studies and ended experiments block
acquisition. Each window uses up to six requests against the shared daily
ceiling of 12. Catalog lookups are separate.

With `--evening-brief`, 19:05 and 20:55 checks also drain pending research
notifications and prepare at most one research-only note per session. Prefer
same-day Robinhood results, then same-day evening discovery. Confirm issuer
identity with SEC submissions. When authorized by the shared funding and
spend gates, use one OpenAI Terra request with at most one hosted web search.
Reserve the run allowance first. Estimate $0.01 per search plus token ceilings.
Keep uncertain usage reserved and never retry a paid request for the same day.
Without funding or cited analysis, label coverage gaps and provide available
screen and filing evidence. Inspect `research_brief`, `brief_evidence` and
`telegram_notification` in the private ledger. Removing the flag disables the
evening brief. These notes never authorize trades. Portfolio reviews, historical
market discovery and paper execution retain their existing broker checks.

Robinhood returns at most 200 preview rows per screen. Screen leads require
equities above $5 and $1B capitalization, with at least $1M in price times
reported volume. Rank only the returned sample. Scanner prices lack individual
trade timestamps. Check quotations independently before making decisions.

- Value uses P/E between 3 and 12, lowest first.
- Oversold quality uses 14-day RSI below 35 and net margin above 10%.
- Growth uses positive PEG from 0.1 to 1.5 with P/E from 5 to 30.
- Unusual volume requires more than twice 10-day relative volume and at least
  a 3% absolute move.
- Earnings uses up to 15 recent EPS surprises of at least 10% over three calendar
  days, a minimum absolute estimate of $0.10, and an absolute price move of 3%.
- Cash merger leads reprice up to five prior SEC candidates from a screen at most
  five days old. Only positive gross spreads through 30% qualify. Terms can change.

The last two screens share a batch of active quotes at least $5 and no more than
ten minutes old. Prices are research observations. They cannot authorize execution.
Telegram shows up to three leads per group. After a confirmed morning send, the
afternoon digest highlights new symbols, price changes of at least 1% and new
coverage gaps. No empty digest is sent. Inspect the timer, service exit status,
`intraday_screen` records, source operation IDs and Telegram delivery records.
Disable the timer and setting to stop these checks without affecting evening scans.

## Overnight loss monitoring

The daily loss check uses the prior trading session from the broker calendar,
including across weekends and holidays. A 13:00 New York close with a 09:30 open
is supported alongside the usual 16:00 close. The session close determines the
cash movement cutoff. A movement exactly at that cutoff remains ambiguous. The
first verified baseline freezes date, equity and close for the day. Earlier
records without a close were verified against 16:00.

From midnight until 04:00 New York time on the calendar day after a session,
the prior broker balance can still be rolling forward. The monitor recognizes
this only when its date and value match yesterday's frozen baseline, the date
is the preceding session in the broker calendar, and no new baseline has been
frozen today. The ledger marks this as daily.rollover_pending with daily.valid
false. The health command reports the wait without firing the general outage
alert. Purchases and manual resume stay blocked. Existing buy cancellation,
protective exits and the cumulative loss latch retain their usual rules.

At 04:00 the exception expires even if no new poll has run. Missing or changed
data, unsupported sessions, stale monitoring, failed reconciliation, a loss
breach or position review problems still fail health. Investigate those alerts
using the current ledger and broker evidence. Do not manually substitute a
balance or clear a latch to resolve a delayed update.
