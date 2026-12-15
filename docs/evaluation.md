# Research-only evaluation

The evaluator exercises the existing research team against frozen evidence and scores its recorded outputs. It never constructs a broker, invokes the execution graph, submits an order, or changes the trading pause. A BUY research output is **not execution eligibility**. Trading risk gates remain a separate requirement.

## Offline baseline

Run from the repository root:

```sh
uv run paper-agent evaluate \
  --suite evaluations/baseline-v1.json \
  --responses tests/fixtures/evaluation/recording.json \
  --output state/evaluations/mechanics-v1.json --run-id mechanics-v1
```

The supplied recording is handwritten and labeled `offline_script`. Its zero costs and successful answers are test fixtures, not measured model behavior. The suite has 16 synthetic cases: 12 development and four holdout cases, covering supported cash flow, contrary evidence, ambiguous YTD, restatements, negative cash flow, missing shares/primary passages, contradictory news, stale references, inconsistent units, future amendments, provider timeouts, malformed reports and unknown citations. Three fault cases test rejection; 13 cases call for completed decisions, including appropriate abstention.

The scoring oracle checks schema completeness, evidence IDs, symbol/review date, independent Decimal valuation arithmetic, known cash-flow input, and refusal to accept BUY/ADD with material gaps. Sufficient-evidence cases require an actual valuation; returning WATCH with no calculation cannot game completion. Source and document availability must precede the cutoff. Newly read passages must match the frozen document text, offset, URL and content hash. Rubrics and split labels are excluded from model inputs.

## Explicit model evaluations

A model run is a separate, opt-in paid action. Use the **authoritative executor's current config and shared daily ledger**, never a stale laptop copy to obtain another allowance. Verify current provider credit and token rates first. Keep the operational trader paused. No billing changes are made by this command.

```sh
uv run --env-file .env paper-agent --config config.toml evaluate-run \
  --suite evaluations/baseline-v1.json \
  --output-dir state/evaluations/baseline-dev-001 \
  --run-id baseline-dev-001 --split development --max-cost 1 --allow-paid
```

The example is a $1 maximum for the **whole selected cohort**, not per case; it is not a promise that the cohort can complete for $1. The cap must fit the configured per-run and daily ceilings. An initialized shared ledger is mandatory for paid runs. Ordinary paid runs also require an admissible provider-credit receipt: the funding check and reservation execute in the same SQLite write transaction, using the selected cohort cap. The reservation records the funding evidence hash. Injected offline models do not require provider credit; the separately authorized `testing=True` override retains its existing semantics and is not a provider-credit verification. The evaluator reserves the available allowance before calling models and settles estimated costs afterward, including failed attempts. Unknown charges consume the remaining allowance and stop subsequent cases. Day rollover, context/tool/call limits and deadlines remain enforced. A crash retains the reservation; do not delete reservations or invent a new run ID to retry an ambiguous request.

The paid command selects only model cases, never the three synthetic fault cases. `--split development` selects nine; `--split holdout` selects four. Freeze the candidate code/prompts before running holdout. Do not tune against those answers; after inspecting them for tuning, create a new versioned holdout for future claims. The repository split is procedural separation, not access control.

Each run gets an exclusive directory containing `manifest.json`, `suite.json`, incrementally and atomically saved `recording.json`, `results.json`, and an isolated `ledger.sqlite`. The shared operational ledger receives only evaluation run identity and budget records. The original experiment, intents and history are preserved. Duplicate IDs and existing output directories are rejected. An interrupted run is not automatically resumed or retried.

Provenance includes code-content and prompt hashes, configured model versions/rates, configuration, source/input hashes, cutoff, stable run/case IDs and stage outcomes. Model versions identify the requested models; provider aliases may change their underlying implementation. Frozen synthetic cases avoid supplying future documents but cannot prove absence of model pretraining contamination.

## Compare and review

Score recordings into new result paths, then compare:

```sh
uv run paper-agent evaluate-compare \
  --baseline state/evaluations/baseline-dev-001/results.json \
  --candidate state/evaluations/candidate-dev-001/results.json \
  --output state/evaluations/comparison-001.json
```

Both runs must use identical suite/input hashes and splits and the same mode. Scripted fixtures cannot be compared to paid model outputs. Comparisons report paired pass/regression, cost, latency and context differences; they never promote a candidate automatically.

Results distinguish:

- `structurally_complete`: decision plus all four valid specialist schemas.
- `complete`: structurally complete and mechanically valid against the case rubric.
- `mechanical_pass`: includes correct rejection of a fault case; a rejected case is not a completed decision.
- `acceptance`: pending human review, passed, or failed. Citation existence alone never certifies factual support.

A human reviewer must inspect the exact cited passages against business claims,
valuation assumptions and contrary evidence. For abstention, check the explanation
against the rubric's expected reason, not just the WATCH action. Review every
BUY/ADD and every sufficient-evidence case, plus examples of each gap type.

Keep the recording unchanged. Supply a **separate review JSON file** with this
structure (placeholders must be replaced with actual hashes and review findings):

```json
{
  "version": 1,
  "suite_hash": "fingerprint of the parsed suite",
  "recording_hash": "fingerprint of the parsed recording",
  "cases": {
    "actual-case-id": {
      "case_hash": "fingerprint of this suite case",
      "candidate_hash": "fingerprint of recording.cases[actual-case-id]",
      "reviewer": "independent reviewer name",
      "reviewed_at": "2026-11-06T18:00:00Z",
      "independent": false,
      "claims_supported": false,
      "abstention_reason_correct": false,
      "notes": "Record actual claim/passage checks, assumptions and contrary evidence. These false values are placeholders, not a completed review."
    }
  }
}
```

Calculate hashes with `trader.evaluation.fingerprint` on parsed JSON values, not
file bytes. Set each boolean only to the reviewer's actual finding. Include only
reviewed cases; missing reviews remain pending. Replay without model calls into a
new output path:

```sh
uv run paper-agent evaluate \
  --suite evaluations/annual-filings-v2.json \
  --responses state/evaluations/candidate/recording.json \
  --reviews state/evaluations/candidate/reviews.json \
  --output state/evaluations/candidate/reviewed-results.json \
  --run-id candidate-reviewed-001
```

Use the exact suite used to produce the recording, including a development-only
suite if applicable. Suite, recording, case and candidate hashes must all match.
The evaluator rejects embedded `human_review`; do not edit a recording to add
approval. A negative review fails acceptance even if mechanics pass.

These are explicit human attestations, not authenticated identities. Before
promotion the operator must verify the reviewer's identity and independence.
Never have the evaluated model certify its own review. Retain the original
recording and separate review file; results retain the review-file content hash.

Summaries include median/p95 known cost and latency, repeated tools, peak context and timing by stage, unknown-cost calls, and total known cost per valid completed decision. All failed attempts stay in the numerator. Costs are token-rate estimates, not invoices; unknown charges mean the total is incomplete. Stage model seconds can overlap because specialists may run concurrently. Repeated calls count identical tool name/argument pairs actually entering the guarded tool path; blocked/cached delegations are excluded.

## Completion boundary and checks

`uv run pytest -q` includes frozen-case scoring, an actual ResearchDesk/Deep Agents execution with a scripted model, timeout and interruption reservations, duplicate-run protection, CLI isolation, passage validation and the existing risk/execution regressions. These checks validate the harness without paid API calls or orders.

Step 1's harness is the prerequisite for measuring improvements. The proposed ≥90% sufficient-evidence completion target must be measured in a separately budgeted **real model** cohort, followed by semantic review; fixture results do not meet that quality target. Neither synthetic evaluations nor historical LLM replays establish investment returns. No dashboard, scheduler, automatic tuning, new database or dependency is added.

### Step 1 implementation audit

| Requirement | Delivered evidence |
|---|---|
| Research-only entry point | `evaluate`, `evaluate-run`, `evaluate-compare` return before operational dispatch; broker-construction and CLI-process tests pass. |
| 12–20 labeled frozen cases | 16 versioned synthetic cases with cutoffs, expected outcomes, required citations and abstention reasons. |
| Offline mechanics and separately budgeted model mode | Scripted replay plus actual ResearchDesk integration test; paid CLI requires explicit flag, initialized shared ledger and bounded reservation. |
| Reproducible records | Exclusive run identity/directory, code/prompt/model/config metadata, input/evidence hashes, complete or failed stage records and incremental recording. |
| Paired comparisons and holdout | Identical input/suite/mode checks, regression output, explicit development/holdout selection. |
| Completion, citation, arithmetic and abstention metrics | Schema/citation/math/gap checks; sufficient cases require supported valuation; semantic review remains a separate explicit attestation. |
| Cost and operational metrics | Known/unknown charges, failed-attempt costs, median/p95 cost and latency, repeated tools, per-stage timings and peak context. |
| No execution or lost budget on failure | No broker/graph construction, duplicate IDs rejected, unknown charge and interruption reservation tests; existing risk tests remain green. |

Initial implementation verification on November 6, 2026: 255 tests passed, three opt-in tests skipped; Ruff and diff whitespace checks passed. The CLI replay and paired self-comparison completed successfully. No paid model calls, broker requests, deployment, scheduler changes or pause changes were made for this implementation. Those implementation checks did not measure real-model completion. Subsequent paid results are recorded below.


### First real-model checks, November 6

The first production-limit cohort (`baseline-dev-20261106-2`) completed no final
decisions in its first three attempted cases. All four specialist reports completed,
but final synthesis failed on structured output, the 24-call ceiling, and a provider
timeout, respectively. Known cost for those cases was $3.186111; one timeout had
unknown cost, so the evaluator conservatively consumed the remaining $5 cohort
allowance and skipped later cases. This is failure evidence, not a passing baseline.

A separate candidate cohort uses a 40-call ceiling and 5,000 output tokens. WATCH
now permits a zero holding period when no holding is proposed, while other actions
still require a positive holding period. Its first case produced a structured final
answer but correctly failed because it placed a derived calculation ID in the
original-source citation list. A subsequent prompt/schema clarification explicitly
separates calculation references from original evidence; that clarification is not
part of the already-running candidate cohort and is not yet model-validated.

The latest local verification is 256 tests passed, three opt-in checks skipped.
Production readiness and held-out model acceptance remain incomplete. The separate
one-share paper execution check confirmed a broker fill; it does not establish
research quality or investment performance.


### Completed paid cohorts

| Cohort | Mechanical completion | Sufficient-evidence completion | Known model cost | Unknown-cost calls |
| --- | --- | --- | --- | --- |
| Original development baseline | 0/9 | 0/3 | $3.186111 | 1 |
| First development candidate | 5/9 | 0/3 | $6.795062 | 0 |
| Held-out candidate | 2/4 | 0/1 | $4.008954 | 0 |

The original baseline stopped after three attempts; six skipped cases are included
in its denominator, not represented as attempted model failures. Its unknown call
keeps the full $5 cohort allowance charged conservatively. Costs are configured
rate estimates, not billing totals. The paired development comparison has no
passing-to-failing regressions, but does **not** recommend promotion. The proposed
90% sufficient-evidence target has not been met.

The development candidate predates bounded citation correction and the text-source
filing-lookup fix. The holdout used those fixes with the frozen 40-model-call,
48-tool configuration; its unit-mismatch case exhausted the remaining cohort cost
allowance (next-call estimate $1.931130 versus $1.919016 available), at 21/40
model calls. Normal-operation testing
subsequently increased model-call headroom to 60 while retaining the 48-tool and
$5 run ceilings. Do not attribute the old cohort scores to that changed runtime
configuration or claim an independent human semantic review.

Citation correction preserves rejected output and allows one additional attempt
within the existing budget after an unknown-source citation. A second invalid
citation still fails; provider failures, arithmetic validation failures and exhausted
budgets are not retried by that correction path. Filing lookup handles text sources
without treating them as filing metadata and never fetches an undiscovered accession.

Latest offline verification: 258 tests passed, three external opt-in checks skipped;
Ruff and whitespace checks passed. Normal AAPL research and operational resume are
tracked separately from these synthetic cohort results.

### Recovering completed normal-run research

If a failed normal research run saved all four completed reports, an explicit new
run can finalize those reports with a fresh broker quote:

```sh
uv run --env-file .env paper-agent --config config.toml research AAPL \
  --run-key NEW_UNIQUE_RUN --finalize-from FAILED_PARENT --defer-execution
```

This is an operational research command, distinct from the frozen evaluator. It
requires the usual operator-controlled pause window and existing account binding.
The parent must be failed research for the same symbol in the active experiment;
a successful cached result is not eligible. All four reports must be fresh and
nonfuture, every original citation must resolve, and saved calculations are
recomputed before finalization. The parent audit and reservations remain unchanged.
The child gets its own daily reservation and trace. It makes no new evidence
requests; it does not automatically resume trading or bypass fresh execution gates.
Finalization with `--defer-execution` preserves the review step before execution.

Verification after extending recovery to normal runs: 259 offline tests passed,
three external opt-in checks skipped; Ruff and whitespace checks passed.

### Normal final synthesis context

Once all four specialists finish, the ordinary lead request replaces planning and
delegation history with one context containing the portfolio, quote, completed
reports and timestamps, deterministic calculations and source previews. Tools are
disabled for that synthesis. Original messages and source bodies remain in the
audit; this transformation changes only the provider request. Citation correction
still retains the rejected decision and feedback, and all shared limits apply.

Prior thesis source bodies are not copied into every new prompt. They remain in
the saved thesis and are loaded when reports are reused; historical evidence IDs
are explicitly distinguished from current verified evidence. The prior decision,
reports and valuation remain available for comparison.
Prior execution records similarly retain only status, reasons, timestamps and
order identifiers in prompts; their full evidence remains in the ledger. An
offline check against the actual post-execution state reduced prior-context size
from 912,645 to 25,233 bytes without modifying that state.

Offline verification: 261 tests passed, three external opt-in checks skipped.
This does not change historical cohort scores or make a recovery-only success
proof that an ordinary full investigation completes within budget.

### Ordinary paper operation verified, November 6

`normal-graph-20261106-aapl-5` completed a fresh ordinary investigation with all
four specialists and final synthesis, without `--finalize-from`. It used 38 model
calls and cost an estimated $3.822670 within the $5 run ceiling. The final handoff
was 101,196 bytes. The decision was HOLD the existing one-share paper position,
quantity zero; current intrinsic-value targets were withheld because material
normalization and valuation gaps remained. This is a completed abstention from
adding exposure, not a successful sufficient-evidence valuation benchmark.

The normal intraday runner subsequently consumed the deferred result with current
execution checks and returned `no_order`. The listener was explicitly resumed for
the user-authorized paper pilot. Reconciliation and password-protected dashboard
access were verified, and the earlier one-share broker fill and Telegram receipt
remain the execution/notification evidence. No additional order was forced.

The regular $6 daily model allowance was restored immediately after validation;
the obsolete midnight restoration timer was disabled. November 6's charged or
reserved model total was $28.315769, including the conservative unknown baseline
charge, within the temporary $30 validation ceiling. Further new research that
day is budget-blocked; monitoring and reconciliation continue. Original cohort
scores remain unchanged: the quality target is unmet and no profitable edge or
independent human semantic approval is claimed.

## Forward-paper protocol v1 — declared, not activated

`evaluations/forward-paper-v1.json` is the predeclared observation protocol. Its
SHA-256 is `2e5591df3f67e5765c02bf4dd23229fb961d122eef155206dddc4e43b3147245`.
The declaration precedes collection of this study's outcomes; prior development
runs and the existing AAPL smoke position are not a completed prospective study.
The minimum sample thresholds are engineering pilot requirements, not a claim of
statistical power or a guarantee of safe/profitable live trading.

Activation requires critical safety/account gates, independently accepted research,
complete cost reporting, comparable total-return data, and an operator-approved
manifest binding the candidate, protocol hash, configuration, opening portfolio
and start session. No start date is backfilled. Current status is **not started**;
a protocol declaration does not authorize orders, paid research or clearing pause.

Observe at least 60 regular sessions and 12 calendar weeks (whichever ends later).
Require 30 independently reviewed completed investigations across five symbols and
ten closed position episodes for an informative pilot assessment. These are
measurement minimums, never trading quotas. Insufficient activity is INCONCLUSIVE;
never force sales, replace abstentions with orders, silently extend the window or
select a better-looking historical interval to pass. Report dependence and market
regime limitations even when numerical minimums are met.

The primary baseline is SPY total return, with QQQ and verified uninvested-cash
returns as descriptive secondary baselines. Align windows, cash flows, dividend/
withholding assumptions and valuation times; include execution assumptions and
all allocated operating costs. Current price-only benchmark reports and partial
cost totals cannot satisfy this requirement. Benchmark/cost implementation and
independent verification remain outstanding.

The protocol specifies drawdown, turnover, exposure, execution shortfall, complete
research costs including failures, abstentions, operational incidents and paired
excess-return uncertainty. Block resampling parameters are declared in the JSON;
its implementation still needs an independently checked numerical fixture. Neither
an interval spanning zero nor positive point returns alone substantiates an edge.
Do not optimize block lengths, benchmarks or acceptance thresholds after outcomes.

Existing holdings remain in the opening reconciled portfolio and total P/L,
with their legacy origin disclosed. Material candidate changes preserve the
predecessor record and require a newly declared candidate window. Safety incidents
stop the study and remain reported; they are not excluded as warm-up. A completed
observation window is only input to independent review and the separate live
pilot contract; it never automatically activates real-money trading.

### Financial normalization review gate (scoring contract v5)

Valuation reports now carry an explicit optional `normalization_review`: cash-flow
basis and discount consistency, debt/cash treatment, dilution/SBC, nonrecurring
items, original evidence IDs and an unresolved-material-gap flag. Missing legacy
reviews remain missing; history is not backfilled with invented approvals.

BUY/ADD require a present review with nonblank explanations, no declared material
gaps and references included in the valuation's original evidence citations.
The gate applies to final synthesis, frozen evaluation scoring and cached research
execution. HOLD/WATCH remain possible without a supported valuation. A deterministic
CFO-minus-capex calculation alone no longer satisfies this gate. Models must leave
material adjustments unresolved when the underlying evidence is unavailable.

This is a structured model judgment, not independent acceptance or a new normalized
cash-flow formula. The independent reviewer must verify the specific accounting
claims and method choice against cited passages; a model setting the gap flag to
false is not proof of economic correctness. Synthetic test reports explicitly
state their assumptions and cannot serve as real-company normalization evidence.
Original frozen recordings remain unchanged. New results use
`financial-provenance-v5`; comparisons against older scoring contracts are rejected.

### Completion versus reviewed acceptance

`completed` and `sufficient_case_completion_rate` retain their mechanical meaning
for compatibility. A report rejected by the independent reviewer may still be
mechanically complete. Never use those fields alone as evidence of research
acceptance. Summaries also expose:

- `accepted_completed_decisions`: mechanically complete cases with acceptance
  `passed`; expected rejection cases do not inflate this decision count.
- `reviewed_failed_cases`: cases with a supplied separate review whose final
  acceptance is failed, whether for semantic or mechanical reasons.
- `sufficient_case_acceptance_rate`: accepted sufficient-evidence cases divided
  by **all** sufficient-evidence cases, including pending reviews and failures.
  It is null when there are no sufficient-evidence cases.
- `known_cost_per_accepted_completed_decision`: total known attempt costs divided
  by accepted completed decisions, or null when none exist. Unknown costs remain
  separately reported; this is not a claim of final provider billing.

Paired comparisons show each side's acceptance separately from mechanical pass.
These additive metrics do not change case scoring or confer execution permission.
Original recordings/results stay immutable; replay creates a new result file.
The reviewed Apple development recording replayed on November 8 has one
mechanically completed sufficient case but zero accepted decisions: completion
100%, reviewed acceptance 0%. Its $3.8150975 recorded known cost therefore has no
cost-per-accepted-decision value. This is the original two-case recording, not
the later missing-evidence reruns or cumulative programme spend.

### Explicit numerical normalization bridge (scoring contract v6)

`inspect_cash_flow` and `value_scenarios` now accept an optional
`normalization_bridge`. Without it, the historical proxy and calculation identity
are unchanged. With it, the calculation retains original annual provenance and
derives:

`(annual CFO - annual capex - source annual SBC + adjustment total) / valuation shares`

SBC must be explicitly present in matching-period/accession/date/form USD facts,
including an evidenced zero; missing SBC is a material gap. Four adjustments are
mandatory, one each for `cash_taxes`, `working_capital`, `capital_expenditure` and
`net_borrowing`. Each has a signed decimal-string `annual_delta_usd`, rationale
and original `evidence_ids`, even when zero. Tax, working-capital and capex inputs
are changes from effects already included in the historical proxy. Net borrowing
is an added financing flow, since it was not included in CFO-minus-capex. The
calculator cannot infer these adjustments from a narrative or approve them.

The bridge also requires `valuation_shares`, `share_base_date`,
`share_evidence_ids`, `share_rationale` and `financing_and_claims`. The dated base
must fall between fiscal period-end and the day before the research cutoff.
Its actual amount, claim coverage and suitability still require source review.
This implementation uses a cash-equivalent SBC expense and a constant share base;
it does not simultaneously charge dilution-offset repurchases. Existing award
claims, sustainable compensation expense, interest/financing consistency and
required reinvestment remain explicit economic-review responsibilities. It does
not add net cash to equity value or subtract enterprise debt mechanically.

Call `inspect_cash_flow` with the proposed bridge first to obtain the exact
six-decimal per-share amount; pass the same bridge and amount to `value_scenarios`.
The saved calculation includes the complete bridge and source references, and
the valuation report must cite all of them. Frozen replay reconstructs the
bridge from verified original sources/passages and rejects modified results,
incorrect arithmetic or missing citations. Comparisons require both recordings
rescored under `financial-provenance-v6`; historical files are never rewritten.

The model's normalization-review flag still represents a structured judgment.
This new arithmetic path does not authenticate assumption amounts merely because
their citation IDs exist, calibrate confidence, justify scenario growth/multiples
or create independent approval. Unsupported choices must retain material gaps;
mechanical success remains distinct from reviewed acceptance. Apple has not been
rerun or approved using this bridge. Current deployed code remains unchanged.

### Optional operating forecast endpoint

`value_scenarios.operating_forecast` connects three ordered `bear`/`base`/`bull`
operating cases to their recurring horizon cash. It requires one
`normalization_bridge`, the same `historical_period_end`, and `year == years`.
Each case supplies named segment revenue and gross margin, operating expense,
and each of these cash categories exactly once (zero requires an explicit policy):

- Add cash investment income, depreciation/amortization and the SBC expense
  already included in GAAP operating costs.
- Subtract cash interest expense, cash taxes, future-service cash compensation,
  capital expenditure and finance-lease principal.
- Include signed working-capital cash flow and net borrowing.

The calculator starts from **pretax** segment gross profit less operating expense.
It deducts taxes only through the cash-tax row. Working capital excludes tax and
interest movements already represented separately; capital expenditure and net
borrowing exclude the separately deducted lease principal. Required policy
literals make these conventions explicit. Legacy award claims remain governed
by the normalized share treatment and independent claims review; they are not
assumed absent. No generic residual, other-income or other-noncash plug is
supported. Material items outside this limited bridge remain unresolved.

Every amount is a chosen forecast with a concise rationale and retained original
SEC passage anchors for the configured issuer. At least one anchor per assumption
must have a publication date on or after the selected historical period end,
and none may be future evidence. This checks publication recency, not whether
an excerpt supports the claimed fiscal-period observation or forecast. Source
interpretation and economic plausibility still require independent review.

The computed cash must be positive and reconcile to normalized starting equity
cash compounded by that case's growth rate. Tolerance permits only the existing
six-decimal per-share rounding propagated to the horizon, plus one cent.
Finite cash adjustments remain outside this recurring endpoint and are discounted
once separately, never capitalized in terminal cash. Batched normalization
alternatives cannot share an operating bridge: evaluate each separately.

Bridge inputs, derived outputs and citations are saved and reconstructed during
replay; valuation reports must cite all bridge sources. Invalid bridge arguments
produce bounded correction feedback without publishing a calculation. Rationales
are capped at 240 characters, citations at four per assumption, and the complete
bridge at 16,000 UTF-8 bytes. Use short rationales to preserve output capacity.

A matching endpoint does **not** validate the interim compounded cash path,
terminal economics or investment acceptance. Calls omitting this optional input
retain their original calculation identity and replay behavior; model-facing
context explicitly labels their operating forecast unverified. Neither this
feature nor a successful replay clears material-gap flags or authorizes trading.

A research continuation may use a provider-reconciled parent cost only when its
current spending projection matches an independently reviewed append-only
`charge_reconciliation` record and the identical audit journal entry. The audit
must retain `proof_json` containing the exact original proof-file bytes as UTF-8
text, alongside the parsed `proof`; the review's proof hash must match those
bytes. Older audits without this byte binding are not eligible for continuation.
The original accounting receipt, model estimates, run manifest and operation
journal remain unchanged. Child combined-cost authority uses the verified
current accounted cost, while lineage retains both the historical estimate and
accounted cost. Reconciliation alone grants no retry, trade or acceptance authority.

The distinct `reviewed_synthesis` continuation mode is restricted to a canceled,
fully accounted ordinary-continuation child and its single nonchained ancestor.
Both original bundles, current verified costs and the first consumed authorization
claim are revalidated. Its new authorization counts both ancestors' costs.
It imports four dated original reports, locally replays saved calculations and
arithmetic, and supplies an independently hash-bound analyst addendum separately.
The addendum review must bind its exact text, cited source/calculation digests and
parent snapshot, and grant no execution authority. Original report flags remain
unchanged. Only `acquisition → synthesis_import → lead → commit` is permitted;
the fresh durable lead has no tools or correction/specialist delegation. The
existing material-gap BUY/ADD veto and all funding/portfolio gates remain active.
Ordinary continuations still reject chains. Neither mode grants order submission
or converts an analyst review into a model decision or investment acceptance.

Reviewed synthesis must choose and justify conditional policies and compare selling
with retaining under the same policy and horizon. Uncertainty that changes an
estimate is distinct from evidence that reverses an action. A proposed HOLD based
on reversal should cite a retained crossing scenario or an already-derived
threshold and its support; otherwise it must identify the precise missing input
and disclose the unsupported ranking. Generic unresolved-policy lists do not
establish retention merit. The prompt does not force SELL or authorize invented
thresholds. Offline request tests verify delivery of this instruction and preserve
both HOLD and SELL outputs; independent economic review still determines whether
the actual reasoning is adequate. Current execution quotes remain a separate gate.

A reviewed-synthesis revision may instead reference a completed reviewed-synthesis
parent through an explicit `revision_of` descriptor. It requires the exact durable
commit, result/audit hashes, known settled cost, an independent changes-required
review, and independent approval of a genuinely different effective prompt. The
actual prompt is checked before dispatch. A successful run has no abort-accounting
receipt: its derived accounting view is explicitly labeled and bound to the real
commit/result/audit, not written as a fictitious accounting-close row. Reconciled
completed-parent costs currently fail closed; existing verified canceled-ancestor
reconciliations remain supported.

Revision ancestry is recursively revalidated, limited to four unique ancestors,
and charged cumulatively once per run. Original ordinary-continuation chain
restrictions stay intact. Each immediate parent still admits one new child through
atomic authority consumption. The previous completed decision and rejection review
are separate unaccepted evidence; original reports, calculations, timestamps and
gap flags do not change. New revisions start a fresh bounded budget and make one
tool-free lead call. This mechanism grants neither additional budget nor a retry;
exact new authorization and independent output review are still required.

### Current evidence refresh after a historical synthesis

A `current_refresh` continuation uses a new immutable run and explicit bounded
continuation authority. Its `research-current-refresh-v1` bundle binds a completed
synthesis, the original source/calculation history, a current portfolio, and an
independently captured evidence delta. The delta must cover the interval starting
no later than the original evidence cutoff, with saved filings, news and issuer
coverage records (including explicit partial/unavailable results), and a current
quote or clearly nonexecutable historical reference. A new completion date does
not turn historical evidence into current evidence.

Import locally replays the historical calculations but imports **no reports as
fresh**. Business, catalysts, valuation, adversarial review and the lead all run
again under the ordinary durable checkpoints, cost limits and correction rules.
The original reports and their flags remain labeled historical context; original
source and company dates remain unchanged. Every material delta must be assessed
and affected assumptions recalculated. Successful import or fresh report dates
alone do not establish investment acceptance. Publication still requires the
existing independent acceptance procedure, and execution retains its existing
conservative news/filing, cash, risk and reconciliation gates. This path never
publishes a thesis, clears a pause, or submits an order by itself.

One explicitly authorized repeat may instead name an authoritatively canceled,
known-settled refresh as its immediate parent. The canceled run's immutable
receipt, journal and consumed original-parent claim remain verified; its cost
is included once in cumulative authority. The new identity consumes a new claim
on that canceled parent, never overwriting the historical parent's claim. Only
the authenticated completed historical inputs are imported; failed partial
reports and budget counters are retained as audit history, not reused. A new
evidence delta and all five fresh stages are required. Further refresh chains,
unknown/pending costs, fabricated completion and competing child claims fail
closed. This capability does not itself authorize a retry or additional spending.

Capture and any separately authorized paid run should occur close enough to the
intended paper session to satisfy the ordinary 12-hour research window. An
opening-day packet also needs fresh funding evidence and an unexpired allocation;
a historical approval or expired grant cannot be carried forward by changing a
date. The offline refresh tests exercise the real durable stage graph with a fake
model; they do not establish provider cost, economic acceptance or live freshness.

For this refresh mode only, the model initially receives an explicit index of
historical calculations that no fresh report references. It retains exact scalar
outcomes, original variant-family identifiers, and a canonical hash; full inputs
and patch provenance are explicitly omitted from that index. The existing
`read_source` tool returns every page of the unchanged canonical calculation.
Calculations referenced by fresh reports stay fully represented in model context.
Targeted reads should establish the material assumptions, rather than rereading
all historical variants. Superseded hypothesis and navigation text are omitted
with hashes; the operationally active prior thesis's complete decision, triggers,
review date and identity remain in a summary. Historical reports, their gaps,
prior decision and analytical addendum stay available. These are disclosed model
view selections, not lossless compression or economic validation. Large retrieval
transcripts may still hit the unchanged context limit; offline tail measurement
is required before authorizing a run.


Temporal repeats a stage activity only after a lost worker or a busy journal. Temporary
model failures are retried inside the stage; see
[automatic retries](resumable-research.md#automatic-retries). Any other stage failure
blocks the workflow, which the executor then closes. Temporal patch markers preserve
replay of older histories with their original retry policy. Resume still uses the
same immutable run identity and journal, and does not bypass ambiguous-cost,
funding, expiry or continuation checks. A resume signal is not spending authority.

Continuation integrity checks stream each journal table in its existing canonical
row order and encoding. Existing receipt hashes remain unchanged, and parent
state is still revalidated before dispatch; this is a memory optimization, not
caching or removal of authorization checks. Large individual rows and repeated
recursive validation can still be expensive and require realistic profiling.

An activity-local parent verifier avoids reconstructing unchanged nested ancestry
after its first complete validation. Each dispatch still hashes original file
bytes and every journal table/schema, rereads every authoritative ledger query
observed during the initial validation, and independently checks the current
child bundle, authorization, funding, pause and expiry. The initial file inventory
is bound to the expected semantic artifacts and rechecked after validation; a
fresh ledger transaction detects concurrent commits. Any change discards the
proof and blocks dispatch. Proofs are bound to one activity/context/configuration;
there is no process-global, metadata-only or cross-run cache.

### Selected-calculation citation completeness

Valuation reports must cite the original-source dependencies of their selected
immutable calculation, including normalization, capex, forecasts, variants and
finite adjustments. Compact calculation tools expose these dependencies explicitly.
A missing dependency may use the existing single durable citation-correction
attempt, within unchanged budget and activity-deadline checks. The rejected report
and missing IDs are retained before that attempt; replay cannot authorize another.
The model must inspect support or withdraw the calculation and values with explicit
gaps. No automatic citation union, arithmetic change, or research acceptance follows.
Reviewed synthesis remains a single-dispatch path without citation repair.
