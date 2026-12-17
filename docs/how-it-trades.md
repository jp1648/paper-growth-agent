# How the agent decides and trades

Paper money only. This page explains each step and why it exists.

| Step | What happens | Cost |
|---|---|---|
| 1. Screen | Each night, estimate what every stock we do not hold is worth from its last annual report | Free |
| 2. Choose | Holdings first, then the most value for the price. Skip stocks below `research_screen_ratio` | Free |
| 3. Research | Four specialists and a lead investigate one company | Paid, capped |
| 4. Decide | A purchase must pass the price test below | Free |
| 5. Trade | After the open, place the order at the live price | Free |

## Screen (`trader/valuation_baseline.py`)

Code values each company from its filed facts: operating cash less capital spending and stock
pay, per share. Every company gets the same rules: a 9% required return, ten years, and growth
from three years of reported revenue, capped at 15%. A second case replaces capital spending
with depreciation and caps growth at 5%. The screen uses the higher case, so a stock is skipped
only when it looks expensive either way. Missing or old facts mean no estimate and no research.

Paid research starts from the same valuation and tests it against the filing. The screen never
justifies a purchase.

## When paid research runs

- The company has never been researched.
- Its review date has arrived.
- It made an important SEC filing.
- The price moved by `price_trigger`, or crossed the base or bear value.
- A planned trade did not happen, is now out of date, and today's price would allow it.

News alone does not trigger it. For a planned trade, news together with a 2% price move does.

## Price test (`trader/purchase.py`)

The most that may be paid is:

> (base value − the worst case of every open item) × (1 − `buy_margin_of_safety`)

Filings rarely settle every accounting question, so each open item must state the most it could
take from one share. An item with no supportable limit blocks the purchase. So do an unread
ownership disclosure, a missing valuation, and an unresolved objection from the adversarial
specialist. The same rule runs when research ends and again just before an order.

## Order price (`trader/risk.py`)

The approved limit is the most a purchase may pay, or the least a sale may accept. The order is
priced from the live quote and can only be better than that limit. If the market does not allow
the trade yet, the plan waits and is checked again every `trigger_minutes` until it is
`research_cache_hours` old. A 5% price move or a new filing sends it back to research instead.
A filing blocks every trade. Other market changes never swap a protective exit for more research.

## What this does not promise

The safety margin, growth cap and multiples are engineering choices, not proven settings. A
completed valuation is a reasoned estimate. Paper results over a few weeks do not show an edge.
