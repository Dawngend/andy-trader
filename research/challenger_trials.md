# Challenger trial log

Paper only: these trials compare paper books.

Dawn's rule is to remove losing books and improve winning ones. To improve a winner, write the trial down before it
starts and keep the original book running beside the variant.

## Rules

1. One change per trial.
2. The incumbent keeps running unchanged.
3. Failed trials stay in this log.

## Trials

| Trial | Book (incumbent) | Challenger | The one change | Start date | Window | Costs counted | Pass rule | Result | Decision |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `trend40` | `trend_vote` | The signal. `trend40` goes long or short on the sign of the 40-day close change. `trend_vote` takes the majority of the signs of the 20, 40 and 60-day close changes. | Challenger added 2026-11-15 (git commit date). Incumbent added 2026-10-23. | not recorded | 10 bps fee and 5 bps slippage per leg, charged by the paper fills | Strategy manager promotion rule: at least 100 settled positions and the 95% bootstrap interval low above zero. The trend books have no settled positions, so no trial-specific rule is recorded. | Open. On 2026-11-17, `trend40` was +$1,608.03 and `trend_vote` was -$310.18, each on $8,000 ([check](trend_concentration_check.md)). | not recorded |

Notes on row 1:

- Both books hold the same eight coins, once a day, at 1x leverage, with $1,000 per coin.
- `trend_vote` needs 61 completed daily closes. `trend40` needs 41.
- The trial was not written down before it started. The start date is from git, not from a plan.
- The `trend40` profit is one market move, so the result so far does not show an edge for either book.
