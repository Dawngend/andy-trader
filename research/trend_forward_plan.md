# Trend rule forward test: the plan, fixed on 2 January 2027

Written before any of the test data exists, so the rules cannot be changed to fit the result. The Git history shows the date.

## Question

Does the 40-day trend rule earn money by changing direction, or did it only catch one market-wide fall?
`trend_concentration_check.md` found that selling all eight coins once and never trading again would have made more
than the rule (+$2,013.54 against +$1,608.03).

## Rules

- **Coins:** the eight in `INSTRUMENTS` in `andy_trader/trend_book.py`, $1,000 each, 1x.
- **Dates:** 1 February to 31 July 2027, UTC daily closes. The signal also needs the 41 closes before 1 February.
- **Rule:** the `trend40` signal without any stop. A signal at one day's close is traded at the next day's close.
- **Comparison:** the same first positions, held to the end without any change.
- **Costs:** the paper books' fee and slippage for every entry and exit, and the funding paid on the size really held.
- **End:** everything is closed at the 31 July close.

## Result

The rule passes only if its total after costs is above zero **and** above the comparison. Anything else is a fail.

- One test, one result, looked at once, after 31 July 2027. No other lookback, coin list or date range may replace it.
- If one coin misses a daily close or a funding payment, there is no result until the gap is filled from the exchange's own history.
- The eight coins move almost as one (about 1.1 independent bets in the earlier check). So a pass is weak evidence from
  one half-year, not proof. It does not allow real money by itself: `real_money_evidence_bar.md` decides that.
