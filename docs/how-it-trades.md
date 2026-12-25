# How the agent decides and trades

Paper money only. This page explains each step and why it exists.

| Step | What happens | Cost |
|---|---|---|
| 1. Screen | Each night, estimate what every stock we do not hold is worth from its last annual report | Free |
| 2. Choose | Holdings first, then the most value for the price. Skip stocks below `research_screen_ratio` | Free |
| 3. Research | Four specialists and a lead investigate one company | Paid, capped |
| 4. Decide | Code buys when the price test below passes, and only then | Free |
| 5. Trade | After the open, place the order at the live price | Free |

## Screen (`trader/valuation_baseline.py`)

Code values each company from its filed facts: operating cash less capital spending and stock
pay, per share. Every company gets the same rules: a 9% required return, ten years, and growth
from three years of reported revenue, capped at 15%. A second case replaces capital spending
with depreciation and caps growth at 5%. The screen uses the higher case, so a stock is skipped
only when it looks expensive either way. Missing or old facts mean no estimate and no research.

Paid research starts from the same valuation and tests it against the filing. The screen never
justifies a purchase. During the session, first-time candidates outside the portfolio reuse
that session’s saved preopen screen when available. This prevents the opening tick from spending
on stocks the free screen already excluded. Holdings, existing theses, study dispatch and cached
execution keep their separate checks. A new paid run requires the full per-run cap available
under both the allocation and the New York daily limit, even if recent runs cost less.

Overnight WATCH and HOLD decisions finish without an order. Older deferred observations need
no execution replay after a software change. New triggers still apply. Actionable plans retain
their original identifiers, workflow verification and live execution checks.

## When paid research runs

- The company has never been researched.
- Its review date has arrived.
- It made an important SEC filing.
- The price moved by `price_trigger`, or crossed the base or bear value.
- A planned trade did not happen, is now out of date, and today's price would allow it.
- An older review ended in a wait, and its own numbers pass today's price test. Asked once per review.

News alone does not trigger it. For a planned trade, news together with a 2% price move does.

## Price test (`trader/purchase.py`)

The most that may be paid is:

> (base value − every deduction) × (1 − `buy_margin_of_safety`)

Doubt lowers the price. It does not block the purchase. Each risk the valuation analyst or the
critic names takes its stated amount off one share. A risk with no figure, and an ownership
claim nobody settled, each take `unquantified_risk_allowance` of base value (5% by default).
Enough doubt pushes the limit below the price, and that is a clear "do not buy".

The analyst and critic must price a joint downside path. Each additional deduction should
explain the remaining value before and after it. If the analyst allowed $2 and the critic
estimates $5 for that same cost, the critic adds $3. For mutually exclusive scenarios use
the larger loss once. An identical issue, claim, amount, basis and evidence set is charged
once. Similar descriptions or a common claim alone cannot establish duplication.

The critic and offline diagnosis compare a cited sensitivity’s base and bear losses when
the saved scenario inputs match and the base difference equals the stated cost. A lower
growth path can change the present value of recurring expenses. A combined value below
the bear case before the safety margin triggers a review note. These comparisons do not
automatically change limits. Economic overlap between differently described risks still
requires judgment.

Only these rule a purchase out at any price:

- No calculated valuation, or no cash-flow review.
- No critique, or one citing evidence the run did not keep.
- The critic states the thesis has already failed (`thesis_broken`).
- The research was saved as unresolved under the earlier rules. It needs fresh research.

Code makes the decision. The lead writes the case and may propose anything, but:

- If the lead proposes a purchase above the limit, code refuses it.
- If the lead proposes to wait while the test passes, code buys anyway. The purchase is one
  order of at most `max_order_equity`, priced at the limit.
- Every purchase is sized to fit the cash, position, sector and position-count limits. With no
  room for one share, no purchase is planned; the saved run says so.
- A limit below $1 cannot be ordered, so it is a wait.
- The lead can stop that purchase one way: `exit_reason = "thesis_invalid"`, for a thesis that
  cited evidence shows has already failed.
- A research-only stock is never bought.

The same rule runs when research ends, when the result is saved, and again just before an order.

### Why it works this way

Under the earlier rule a purchase needed three separate analyst declarations that nothing
material was unresolved. No paid review ever produced all three, including reviews of stocks
priced below their own pessimistic value. Analysts will not declare a proven worst case,
and they should not have to. They are asked for an estimate, and code prices what they leave open.

## Order price (`trader/risk.py`)

The approved limit is the most a purchase may pay, or the least a sale may accept. The order is
priced from the live quote and can only be better than that limit. A purchase is also cut to
`max_quote_participation` of the shares on display, never raised. The free exchange feed often
shows about 40 shares, so a first order may be only a few shares. If the market does not allow
the trade yet, the plan waits and is checked again every `trigger_minutes` until it is
`research_cache_hours` old. A 5% price move or a new filing sends it back to research instead.
A filing blocks every trade. Other market changes never swap a protective exit for more research.

## What this does not promise

The safety margin, risk allowance, growth cap and multiples are engineering choices, not proven
settings. The allowance in particular is a flat stand-in for a risk nobody measured. A
completed valuation is a reasoned estimate. Paper results over a few weeks do not show an edge.
