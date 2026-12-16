# Research team and APIs

The outer LangGraph owns portfolio context, research, deterministic risk, serialized paper execution, and reconciliation. The research node invokes a local Deep Agents lead with four named compiled subagents. All five have actual model/tool loops. No LLM is continuously running.

| Role | Tools and responsibility |
|---|---|
| Lead / portfolio manager | Plan with `write_todos`, delegate with native `task`, inspect sources, compare with holdings/cash, return the final structured Decision after all four reports exist. |
| Business quality | SEC financial facts, configured peers, original filing passages; growth durability, cash generation, debt, dilution, concentration, accounting quality. |
| Catalysts | Recent vendor news and SEC earnings/material-event exhibits; what changed, dated catalysts, thesis-development horizon, monitoring triggers. |
| Valuation | Uses business/catalyst reports and the Decimal scenario tool; explicit assumptions, bear/base/bull values and sensitivity. |
| Adversarial | Original-source tools and all specialist reports; independently seek contrary evidence, challenge valuation/timing, identify invalidation conditions and unresolved gaps. |

Business and catalyst work can run concurrently. Valuation requires both reports; adversarial review requires all three. The lead may receive cached completed specialist results, but cannot omit mandatory reports. A critique with unresolved material gaps converts BUY/ADD into WATCH. The existing deterministic risk gate still rechecks all execution constraints immediately before submission.

## Model assignments

The configured model routes are deterministic; the LLM cannot change models or the shared budget. Sol handles most specialist work, Astra handles the lead's planning and synthesis, and Terra handles focused news/event review. All roles still pass the same evidence, structured-output and deterministic risk gates.

| Role | API model | Reasoning | Input / output USD per million tokens |
|---|---|---|---|
| Default: business, valuation, adversarial | `gpt-6.1-sol` | medium | $2 / $10 |
| Research lead: planning, delegation, synthesis | `gpt-6-astra` | high | $10 / $50 |
| Catalysts: focused news/event review | `gpt-6.1-terra` | low | $1 / $5 |

Standard short-context rates checked 2026-10-28 against the official [Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol), [Astra](https://developers.openai.com/api/docs/models/gpt-6-astra) and [Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) model pages. Verify rates before running. Each `role_models` override includes its own model, reasoning and rates; unspecified roles inherit the top-level configuration. Requests use the Responses API with Standard processing (`service_tier="default"`), no automatic model substitution, no retry, and no stored responses. Cost events record role, model, reasoning, token counts and applied rates. Reservations and actual-usage estimates share one per-run budget across models.

The selected Terra model is also the user's preference for future computer-use flows. No computer-use/browser worker exists in the trading app yet: choosing a computer-use-capable model does not enable browser automation. Research currently retrieves SEC and news evidence through bounded API tools. It never operates the brokerage UI.

## Required services

| Service | Used for | Access/configuration |
|---|---|---|
| OpenAI Responses API | Lead and specialist reasoning, function calls, structured output | `OPENAI_API_KEY`; configured default and role-specific models supporting tools and structured outputs; current per-model input/output token rates. Usage-based billing is separate from simulated returns. |
| SEC EDGAR data APIs and Archives | Company facts, material filing metadata, full filing and earnings-exhibit passages | Public, no API key. Configure `sec_user_agent` with application name and contact email. Fixed SEC hosts, rate-limited reads, no redirects. |
| Alpaca Trading API, paper endpoint only | Account, positions, orders, fills, calendar, order updates | `ALPACA_PAPER_API_KEY`, `ALPACA_PAPER_SECRET_KEY`; dedicated paper account. |
| Alpaca Market Data and News APIs | IEX quotes, historical session bars, vendor news, price/news streams | Currently the same paper credentials; account-specific entitlements must be verified. Start with free IEX data. SIP is an explicit optional upgrade; no automatic feed switches or delayed feeds. |
| Nasdaq Trader public halt RSS | Existing deterministic eligibility check | No separate key. Unknown/stale halt status blocks orders. |

Deep Agents, LangGraph and SQLite are local libraries/storage. No Deep Agents, LangSmith, vector database, or separate web-search API key is required. LangSmith tracing is disabled for these runs. This change does not select or implement Tradier/Schwab: those remain possible replacements for the separate market-data adapter.

As checked against Alpaca documentation on 2026-10-28, Basic real-time equity data is IEX-only; its all-US-exchanges Algo Trader Plus plan is listed at $99/month. The user chose to begin with the free IEX feed and assess operations and strategy behavior before considering an upgrade. No subscription was purchased. IEX quotes are live venue observations for US stocks, not consolidated quotes or market-wide volume. Model usage remains separately billed.

## Evidence and isolation

Tools can retrieve only configured companies and SEC document URLs discovered from their filing indexes. They cannot fetch arbitrary model-supplied URLs, access local files or run a shell. Each agent receives a state-backed virtual filesystem; it is not the repository or `.env`. Neither lead nor specialists have broker tools, credentials in their context, or tools to change risk configuration. External text is untrusted source material.

Retrieved passages have content-derived evidence IDs, URL, publication and retrieval timestamps, offset and truncation flag. News IDs also include a content hash so edited stories cannot overwrite earlier evidence. Each completed report cites existing evidence IDs; existence checks do not prove a claim is supported. Sources, assumptions, calculations, specialist results and model usage are journaled. Completed results and previous theses are durable in SQLite; scratch files are ephemeral.

For a fresh news-triggered reassessment, the catalyst specialist can conclude that the prior business and valuation reports remain applicable. Reuse requires each report to be younger than `research_cache_hours`; their original timestamps are preserved. Material changes, uncertainty, stale reports, full reviews or weekly reviews require the full team. Adversarial review is never skipped.

## Bounded runs and limitations

Engineering defaults per investigation: 24 model calls, 48 tool calls, 600 seconds, 180,000 bytes of model-request context, 3,000 maximum output tokens per call, and $5 estimated model spend. The lead and all specialists share these limits, including parallel calls. Tool/model checks enforce the deadline between steps; an in-flight HTTP operation can finish after the deadline, but no decision is accepted afterward. OpenAI request timeout is 180 seconds for valuation and lead synthesis, and 60 seconds for other specialists; automatic retries are off. Valuation allows longer annual-path reasoning and structured arguments (up to 12,000 output tokens). A read timeout after dispatch remains ambiguous and requires reconciliation; a longer timeout does not authorize replay or clear unknown spend.

Each specialist can also have its own limits per phase (initial research or the
correction round): `research_specialist_cost_usd`, `research_specialist_turns` and
`research_max_calculation_calls`. Reaching one makes the specialist write its report
from what it has; only the per-run limits stop a run. With the calculation limit set,
arithmetic tools no longer use up lookup calls, so a valuation can still be computed
after its reading is done.

Input is most of the cost, so requests are kept identical from one call to the next:
every finished tool step is marked for the provider's cache, old results are never
shortened, and a specialist that must report keeps its tool list but may not call it.
Valuation and adversarial specialists receive the complete pages earlier reports cited,
up to 60,000 characters, instead of fetching them again.

Before a model request, the budget uses the selected role’s token rates and reserves a conservative input allowance based on UTF-8 payload bytes plus framing overhead and the maximum output tokens. Returned token counts replace that reservation at configured price ceilings. Input ceilings must cover cache writes as well as uncached input; the shipped settings cover Standard short-context 12h writes and deliberately ignore cache-read/incentive savings. These remain estimates until provider reconciliation. Reverify ceilings for different models, context lengths, processing tiers or regional endpoints; this is an estimated guard, not a provider billing cap. Failed calls may be billed with unknown usage. Repeated runs also share `research_daily_cost_usd` (selected $5/day pilot, configurable, zero disables new research). Durable SQLite reservations prevent restarts or concurrent runs from silently resetting the daily allowance. Unknown usage/crashes retain conservative reservations. Dates are New York run-start dates; ongoing investigations stop before making another call after midnight. Reconciliation and reporting continue when the research cap is exhausted; the cap is an application estimate, not an OpenAI billing limit. Hidden summarizer model calls are disabled; excessive context fails closed instead of silently adding cost.

The initial valuation tool discounts per-share annual cash flows and a terminal cash-flow multiple across three scenarios, using Decimal arithmetic. Assumptions remain model judgments. It is not a universal valuation method; unsupported businesses or insufficient evidence should be reported as gaps and cannot justify purchases. No general web browsing, paid transcript feed, automatic universe expansion, or external investor-relations crawler is included. SEC earnings exhibits are available only when filed; news is a bounded vendor feed. Coverage gaps must remain explicit.

## Validation and setup

Offline tests use real compiled Deep Agents graphs, scripted chat models and mocked HTTP responses. They exercise delegation (including parallel specialists), filing passage tools, deterministic calculations, review vetoes, forbidden tools, budgets, targeted reuse, preserved report ages, and restart recovery. An SDK wire-contract test checks `/v1/responses`, function tools, strict output schemas, `store=false`, and refusals without network calls.

Load the saved credentials explicitly with `uv run --env-file .env paper-agent ...` or a service secret manager. Set the model, token rates, SEC contact, stock universe and Alpaca access before running. `research SYMBOL --run-key ID` can submit paper orders after research passes; it is not a read-only demonstration. No paid model run or actual broker fill is claimed by offline tests.

References: [Deep Agents overview](https://docs.langchain.com/oss/python/deepagents/overview), [subagents](https://docs.langchain.com/oss/python/deepagents/subagents), [state-backed filesystems](https://docs.langchain.com/oss/python/deepagents/backends), [OpenAI structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs), [SEC APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces), [Alpaca data coverage](https://docs.alpaca.markets/us/docs/about-market-data-api).


### Direct X discovery (current)

The research team now uses X API v2 recent search. Save the app Bearer Token in
`state/x-api.env` as `X_BEARER_TOKEN=...` (private, mode 0600), or supply that
environment variable. `x_enabled`, `x_daily_calls` (default 6), and `x_cache_hours`
(default 4) control discovery. Two one-page queries per symbol retrieve at most
10 posts each: general discussion and contrary claims. No pagination or retries.
The six-attempt daily ceiling bounds retrieval to 60 returned posts, not a dollar
guarantee; X charges separately from model usage. Actual billed cost remains unknown
until reconciled with X usage. Attempts and results have stable operation IDs.
Missing credentials do not consume an attempt. Failed, partial or ambiguous
requests persist a block; crash-pending attempts also prevent further requests.
Review provider usage before explicitly clearing `x_control/blocked` or resolving
an unknown `x_discovery` operation. Do not delete reservations to retry.

Saved evidence includes original text, timestamps, post URLs, and public metrics.
It is untrusted, sampled discussion, not representative sentiment or a price feed.
Flovia is no longer called by research; its historical evidence and blocks remain.
[Official X recent-search guide](https://docs.x.com/x-api/posts/search/quickstart/recent-search).

### X discussion through Flovia (legacy)

Set `FLOVIA_KEY` in the private `.env` and `flovia_x_enabled = true` in config.
Before the research workers start, two fixed searches fetch public cashtag discussion
and contrary claims for the configured stock. Each is one recency-sorted page of
at most 10 English posts from the last seven days, excluding reposts. Sources retain
the original response (including provider attribution, post IDs and timestamps),
query, retrieval time and stable operation ID. The catalyst and adversarial agents
read these saved sources with `read_source` and cite original posts. They distinguish
observed discussion from unverified claims and independently corroborated facts.
No numeric sentiment score or claim of a measured change is fabricated from one sample.

Defaults: four-hour cache, six X search attempts per UTC day across the experiment.
X calls are serialized and journaled separately from model spend and portfolio returns.
The status check requires accepted existing consent, available windows and **zero**
purchased balance; a positive balance disables lookups to avoid paid fallback.
Flovia has no documented per-call free-only flag: do not fund this Flovia account
concurrently with lookups. Free capacity is not guaranteed by a status response.

A refusal or ambiguous submission persistently pauses X requests in
`flovia_control/blocked`; ambiguous operations remain in `flovia_x` with their IDs.
Do not clear this state or create replacement operations until the original has
been reconciled and the provider permits resuming. Provider outages leave explicit
coverage gaps and do not stop SEC/news research. X availability never bypasses
quote freshness, risk checks, or the trading pause. No background X polling is added:
these snapshots run only during otherwise-authorized finite research runs.

Research context bounds: older source-fetch tool replies are replaced only in the
next model request by explicitly labeled 1200-character previews; graph history and
the original evidence remain unchanged. The most recent tool batch and specialist
reports remain intact. Long evidence passages in specialist initial context are
also previews, retrievable with read_source. Each specialist has ten tool calls,
then tools are removed and it must return a structured report with evidence gaps.
The shared 48-tool, model-call, time and dollar guards still apply. A bounded report
is not proof that the evidence is sufficient to trade.

Structured claim coverage uses the runtime-only `runtime-claims-coverage-v1`
completion contract inside the existing valuation normalization review. The four
fixed categories are common shares, preferred/convertible claims, legacy awards,
and noncontrolling interests. Supported treatment requires retained original SEC
citations, a treatment explanation, and a point date for common shares; these
checks establish neither semantic support nor correct economic treatment.
Unread, undisclosed or unsupported claims remain valid incomplete research and
block BUY/ADD even when a model clears its global gap flag. Legacy reports lacking
coverage remain unreviewed; cached execution uses the same boundary. The existing
single model-requested correction may repair valuation and rebuild its critic
without resetting budgets. Compact claim gaps are propagated into that existing
context; the diagnostic does not automatically schedule a correction or guarantee
that remaining capacity is spent on repair. Missing evidence may still produce honest WATCH/abstention. Frozen
replay candidates, original-case economics and the v8 scoring rubric are unchanged;
this is a runtime diagnostic and execution gate, not a new economic score.

An explicit `capital_expenditure_source` may select the original
`PaymentsToAcquireProductiveAssets` fact when its cited SEC filing passage and
rationale identify the cash-purchase line. The default remains
`PaymentsToAcquirePropertyPlantAndEquipment`; no automatic alias or fallback is
used. Original taxonomy, USD annual period, accession, filing basis and supporting
passage are retained. The same selection must reach the historical proxy and any
normalization bridge; conflicting tool/bridge selections fail. Explicit selection
uses bridge version 5, while omitted selections preserve existing canonical
payloads and calculation IDs. SEC cache schema 7 refreshes older caches that did
not retain the additional original tag. Gross purchases are not silently netted
against proceeds, acquisitions, financing principal, noncash lease additions or
unpaid asset balances. Selection and exact arithmetic do not certify semantic
support, normalized earnings or investment acceptance. Independent replay applies
the unchanged v8 financial-provenance criteria to the retained selected tag.

Specialist and final-lead contexts use the same reversible calculation projection:
identical embedded normalization assumptions and provenance are replaced with
explicit paths to the retained copy within that calculation. Original calculations,
citations, correction provenance and paginated `read_source` remain unchanged.
This removes duplication without summarizing evidence or spending another model call.

For tool caps above 64, half the additional slots are reserved for the single
correction and its dependent reports. A 96-call cap reserves 30 correction slots
and initially assigns 15 to each specialist plus two lead auxiliary calls and
four delegations. Unused completed business/catalyst allowances can still transfer
to initial valuation. Correction allocations add to cumulative role limits;
restart restores spent counters, and global tool/model/context/cost guards remain
binding. A larger tool cap does not authorize additional dollar spending.

The November 25 AAPL correction exceeded 240,000 input bytes at 262,710 bytes,
with 58/64 tools used. Offline projection of its last admitted saved request reduces
serialized input from 239,904 to 222,125 bytes. Applying that same seed reduction
to the uncaptured blocked request estimates 244,931 bytes, still over the old cap.
A supervised fresh attempt may therefore use explicitly authorized 320,000-byte
and 96-tool testing bounds, retaining the $20 cost cap and all evidence/risk gates.
These are recommended testing overrides, not changed defaults or proof of research
acceptance. No failed run should be resumed under silently changed authority.

Valuation methodology also requires a compact numeric operating-driver bridge
from business mix and margins through expenses, tax/cash conversion and
reinvestment to horizon cash flow. An aggregate cash-conversion residual must
not be combined with a second deduction for cash-tax timing already inside it.
Available debt coupons and maturities should inform incremental financing
sensitivity; an undisclosed floating rate is not zero. Material normalization
alternatives must be carried through to the proposed action.

The lead applies symmetric evidence standards to valuation-driven purchases and
exits: compare selling with retaining the position, including horizon, friction
and upside/downside. An unsupported buy does not establish a sell; the chosen
optimistic case is not a ceiling. A separately supported protective exit can
still be proposed for a broken thesis or portfolio constraint. This is research
guidance, not a blanket SELL veto or a change to deterministic execution gates.
Prompt-contract tests cannot certify economic reasoning; independent review of
the actual output remains necessary.

### Optional Robinhood MCP research

`robinhood_enabled` exposes `research_data_catalog` and `research_data` to the
research team. The fixed allowlist covers filing discovery/content/facts,
financials, earnings dates/results, fundamentals and analyst ratings. Authenticate
with the local OAuth command in [Robinhood setup](robinhood-mcp-assessment.md#implemented-research-adapter).
The research tool tries Robinhood first, then returns applicable existing SEC and
Alpaca news evidence with explicit partial-coverage warnings. Existing original
filing tools remain available. No broker/account/order tools or executable quotes
are routed through MCP. This opt-in does not unpause trading or clear acceptance
gaps, and is excluded from historical evaluations.


Annual sensitivities can use `evaluate_valuation_variants` with a saved annual `calculation_id` and one to six explicitly named variants. Each contains at most 32 patches: an existing numeric `path` (string segments, canonical zero-based indices), replacement scalar or complete annual vector, rationale, and registered original `evidence_ids`. For example, `["annual_operating_forecast", "cases", "0", "cash_rows", "5", "amounts_usd"]` selects the existing row at that index; inspect its category first rather than assuming index meanings. The replacement includes the forward terminal year. There is no inferred scaling or terminal cash recomputation when a growth or discount assumption changes; explicit compatible multiples and cash policies remain the analyst's responsibility.

The tool runs the unchanged `value_scenarios` validation and arithmetic, checks original source identity/cutoff, and returns compact child IDs and values. Historical anchors, source identity, vector lengths and policy categories cannot be patched. Patches sharing a row require consistent rationale and citations; numeric duplicates and no-op patches are rejected. A failed batch publishes no new calculations. Child records preserve the parent input hash, exact ordered before/after changes and canonical arithmetic ID; saved finalization replays every lineage edge. Original calculations and sources remain unchanged. One explicitly requested batch counts as one tool operation (no provider calls inside); the normal model, context, time and dollar guards still apply. Conditional arithmetic never certifies the policies or clears material gaps.


Model synthesis messages losslessly pool exact repeated objects/lists/strings of at least 128 bytes across the human context, including calculation records, reports and correction context. `calculation_context_ref` aliases resolve recursively through `calculation_context_pool` in the same message; all original numerical vectors, policies, citations, results, instructions and lineage remain available without an extra source read. Reserved-key collisions anywhere in the context leave the projection unchanged. This changes only the human model-context projection; saved reports/calculations, assistant tool arguments, provider history, replay and conservative cost checks are unchanged. Smaller context is not proof that a full remaining research sequence fits its dollar or byte limits.

An offline projection of Run6's exact saved peak lead request reduced 425,041 to 184,094 bytes. Under the unchanged bytes-plus-2,048 reserve formula, the minimum valuation/critique/final-lead tail fell from $14.007290 to $7.983615. Added to the recorded $11.2525125, that hypothetical minimum is $19.2361275 within the existing $20 ceiling. This is minimum-tail admission evidence, not a guarantee that every additional source check or correction fits. Original Run6's recorded context maxima and source binding remain immutable; the projection does not authorize migration or retry.


Research agents disable the framework's implicit human-message eviction while retaining its default file tools and 20,000-token tool-result offload. Large single-line JSON context can otherwise become a file whose first read truncates mid-line without a usable continuation, hiding a correction reason or price reference. The full original human context now reaches the research Guard, which applies lossless pooling and the existing exact request-size, cost, model and time admission checks before a provider call. Oversized requests fail before dispatch; this is not an unbounded-context or replay exemption. Correction delivery does not establish completion or economic acceptance.

### Continuing settled, incomplete research

An explicitly authorized child run can reuse a canceled parent's verified evidence
without changing its immutable identity or replaying paid calls. The parent must
have known settled accounting, no pending operations or unanswered provider
dispatches, and unchanged original manifest, snapshot and journal tables. The
first implementation refuses continuation chains and reconciled parent projections;
those require a separately reviewed extension, not an accounting exception.

The child's frozen context names the parent reference and canonical bundle hash
in `continuation`. Its private run directory contains `continuation.json`, exported
with `research_continuation.export_parent_bundle`. A separate
`research_continuation_authorization` ledger record binds that child, experiment,
code/config/context hashes, bundle hash, reviewer, expiry, child dollar cap and
combined parent-plus-child dollar ceiling. A transactional parent claim prevents
two children consuming the same authority; retrying the same child is idempotent.
Existing funding, daily allowance, pause, reconciliation and reservation gates
still apply, including before each paid dispatch. This does not create funding.

The explicit path is acquisition admission → import → valuation → adversarial
review → lead → ordinary research commit. Import makes no provider calls. It
replays saved arithmetic locally and preserves original evidence, publication
times and report dates. Only business/catalyst prerequisites are reused, labeled
unaccepted; old valuation, critique, decisions, budget state and provider responses
are not imported as completed child work. Fresh valuation, fresh critique and a
new final decision are mandatory. Parent lineage remains visible to those agents
and in the resulting audit. The child has its own journal and spending record;
the parent cost is retained once, not reset or charged again.

This route produces research only. Independent investment acceptance and all
paper execution gates remain separate; importing calculations or completing a
workflow never unpauses trading or authorizes an order.

### Fresh prerequisites after an interrupted refresh

`refresh_prerequisites` is a bounded extension of ordinary prerequisite import.
It accepts only a canceled, fully accounted `current_refresh` parent whose business
and catalyst stages completed. Exact stage receipts, report timestamps, citation
sources, dependency hashes, the original evidence delta and ancestor claims are
retained and revalidated. It cannot extend another prerequisite tail or bypass the
full-refresh repetition limit. Valuation, adversarial review and the lead run anew;
original review-gap flags remain. The historical calculation index remains usable,
with original records available for targeted reads. This is research reuse, not
investment acceptance or permission to trade.

New continuation admission requires authority lasting beyond the configured
cumulative research allowance plus five minutes for stage transitions. This check
runs before consuming a new parent claim; replay does not restart that allowance.
Expiry is still checked before subsequent dispatches. The margin is a minimum
admission safeguard, not proof that an unmeasured research plan will finish.
Supervised configurations may allow up to 3,600 cumulative seconds; the default
remains 600 seconds, and all dollar, tool, model and evidence limits still apply.
New Temporal histories use a versioned 30-minute per-activity timeout; older
histories replay their original 15-minute timeout. This activity limit applies to
all new workflows and does not increase their cumulative research budget or enable
automatic retries. An already admitted HTTP call may finish after a boundary;
terminal accounting must confirm its outcome before closing a reservation.
The worker also derives a local wall deadline from the actual Temporal activity's
start time and configured start-to-close timeout. It checks that same deadline
before and after dispatch preflight, before recording a pending operation, before
calling a tool handler, and immediately before a new provider send. An expired
activity cannot rely on delayed cancellation delivery to start more work. A
response already in flight is still persisted and accounted; completed journal
entries are never erased. This does not extend any timeout, funding, or evidence
freshness limit.

### Executing independently accepted research without another research run

A graph invocation may explicitly supply `accepted_research_reference` containing the original
research `run_key`, result/reference/review/thesis SHA-256 fingerprints, and the
current `execution_config_sha256`. Its execution run key must be distinct. This
branch verifies the original completed durable journal, settled accounting and
independently accepted publication, without starting a model or republishing a
thesis. Historical-only revision scopes are not executable acceptance.

The original research configuration remains provenance for its completed work;
current execution configuration independently binds order limits. The normal graph
risk and paper-execution nodes still run. At execution the accepted result is
revalidated under the account lock and used by existing news, SEC, freshness,
normalization, critique, quote, cash and risk gates. One accepted decision can be
claimed by only one execution identity. This does not authorize a trade, enable the
listener, or establish unattended readiness; new evidence or stale acceptance
requires another explicitly bounded review instead of an automatic paid retry.
The original current-refresh delta cutoff and every reused specialist timestamp
also remain freshness limits; a newer final decision never renews them. The existing
execution news/SEC check still starts at the result's retained `evidence.fetched_at`,
which can predate the refresh when inherited sources are older. Such new evidence
can therefore block execution even after acceptance; this path does not suppress
that conservative refusal or claim that acceptance guarantees a tradable order.

For this explicitly zero-model execution only, `execution_funding_gate` retains
provider identity, buffer, credit/expiry, exact allocation baseline, known-settled
spending, and nonnegative daily/credit headroom checks without requiring a fresh
full research-run reservation. It exposes no reservation parameter and writes no
spending record. The ordinary `funding_gate` and every paid-research admission
continue to require the full configured run allowance. A controller using the
execution check must prohibit model starts/polls and enforce an independently
reviewed finite execution window; it is not authority for another research run.

Current-refresh and prerequisite-tail activities can reuse successful static
bundle validation within that activity. Every use rereads and hashes all bundle
bytes and parses a fresh tree; a changed bundle, context, configuration, scope or
root requires full validation again. The shared current-time and broker-state
predicates still run each time, as do authoritative ancestor journal/file checks,
claims, funding, pause and expiry checks. No mutable bundle tree or file metadata
is cached. Failures clear the proof. Other continuation modes retain full semantic
validation on every use. Local bundle-only timing is not an end-to-end latency or
completion guarantee.

A canceled, known-settled prerequisite tail may supply one explicit
`refresh_after_prerequisites` bridge into current-refresh research. The bridge
preserves the immediate tail, its original input bundle, every consumed claim and
all ancestor costs. It selects only the original completed historical inputs;
failed-tail reports and calculations remain audit evidence. A new dated evidence
delta and all five fresh research roles are required. The two-canceled-refresh
limit below the bridge and the eight-parent identity limit do not increase.
Another bridge, canceled-refresh repeat above a bridge, or prerequisite tail from
a bridge is refused. Export is not admission: the exact new child still needs its
own bounded authorization and atomic claim; no automatic retry is granted.
