# Andy Trader

A calibrated-forecast harness for short-horizon crypto directional prediction.

The point of this project is not the model. It is the measurement.

## The result

Six strategies. ~2,800 settled out-of-sample predictions across eight instruments.
**Not one of them beat predicting the base rate.**

| Predictor | Brier skill | Verdict |
| --- | --- | --- |
| `baseline:base_rate` | -0.027 | no skill |
| `baseline:coin_flip` | -0.024 | no skill |
| `baseline:momentum` | -0.039 | worse than the base rate |
| `baseline:ema_crossover_12_26` | -0.051 | worse |
| `model:promoted` (PyTorch) | -0.118 | worse, and later demoted |
| `baseline:random` | -0.416 | as designed |

A separate walk-forward backtest reached the same conclusion independently: across 120
out-of-sample windows nothing beat the base rate, everything that traded lost between 28.5%
and 35.6% of its capital after round-trip costs, and `coin_flip` "won" by never trading at all.

That is a negative result, and this repository exists to record one rather than to tune
until the number looks good.

A skill gate keeps a predictor out of the gated paper books until it beats the base rate on a
real sample and wins often enough to cover trading costs. On 25 December 2026 it blocks all 169
predictor, instrument and horizon pairs that have settled calls. Three of them score above the
base rate, but none by enough to pay for the trades. The trend and copy books trade on paper
without this gate on purpose, only to collect results. The probe book did the same, and its last
trade was on 13 November 2026.

The interesting engineering question was never "can it predict crypto." It was **"would I
be able to tell if it couldn't?"** Most of this repository is the machinery required to
answer that honestly: blind settlement, prediction logging that precedes the outcome,
walk-forward evaluation, a promotion gate that rejected its own first candidate, and a
live-performance demotion path that pulled a promoted model back out of service.

## The one design decision that matters

**The evaluation layer was built before any strategy existed.**

Every prediction is written to durable storage *before* its outcome can be known, carrying its
timestamp, the reference price, the probability, and a snapshot of what the predictor saw. A separate
settlement job resolves it later, and that job **never reads the prediction**: it looks up the price
and compares it to the reference. Keeping the outcome computation blind to the call is what stops a
settlement bug from quietly flattering the score.

That ordering cannot be retrofitted. Build a predictor first and measure it later, and you have no
way to prove the calls were not adjusted after the fact. So the harness came first, and the first
predictors it scored were deliberately stupid ones.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env

python -m andy_trader.collector --instruments BTC-USD,ETH-USD --intervals 1h,4h
python -m andy_trader.predict predict
# wait for a horizon to elapse
python -m andy_trader.predict settle
python -m andy_trader.predict score

# Optional research and paper-only monitoring paths
python -m andy_trader.training --instrument BTC-USD --check-schedule
python -m andy_trader.portfolio --predictor baseline:momentum --instrument BTC-USD
python -m andy_trader.dashboard
```

No API keys. Every venue is a keyless public endpoint, and none of the commands above can place an order.

Bybit remains an OHLCV/reference-data venue for the directional prediction harness. It is not an
execution destination: every current Bybit predictor/instrument pair is blocked by the statistical
or economic paper gate. Complete-set monitoring uses Polymarket because complementary outcome shares
and the fixed $1 payout are properties of that venue's market structure.

TradingView is an optional extra data source. Its setup steps are in the
[research log](docs/RESEARCH_LOG.md#tradingview-market-data-source).

## Reading the score

The headline is **Brier skill score**, not accuracy.

A raw Brier of 0.24 sounds respectable and is worthless if predicting the base rate alone scores
0.24. The skill score is the ratio against that baseline: positive means the predictor knows
something the base rate does not, zero means it does not, negative means it is actively worse.

The report also gives Murphy's decomposition, `Brier = reliability - resolution + uncertainty`:

- **reliability**: 0 is perfectly calibrated. When you say 70%, it happens 70% of the time.
- **resolution**: higher is more informative. How far predictions move away from the base rate
  *correctly*. A model can be perfectly calibrated and completely useless by always predicting the
  base rate; resolution is what catches that.
- **uncertainty**: fixed by the data, not the model.

**Hit rate is reported but is not the headline.** It throws away the confidence, so a predictor that
is 51% right while claiming certainty scores the same as one that is 51% right while saying so.

### Degenerate samples

If every settled outcome went the same way, predicting the base rate is already perfect and the skill
ratio divides by zero. The report flags this as `degenerate` rather than returning 0.0, which would
rank a perfect predictor and a useless one identically. With few settled calls, an all-up run is
common, and it means *not enough evidence*, not *no skill*.

## Tests

2,000+ tests. `python -m pytest tests/ -q`. They run offline and take about three minutes.

## Scope

By default this project reads public market data, scores forecasts and trades on paper, which is
arithmetic over a SQLite table. Real orders are off: the live senders in the repository do nothing
until they are switched on by hand with their own credentials and flags. A separate forex loop sends
orders to a MetaTrader 5 demo account only, and stops if the account is not a demo.
If the broker clock differs from the MT5 config, the loop stops collecting bars and opening
positions but still allows exits. Update `server_utc_offset_hours` in the MT5 config named by
`--mt5-config` before resuming; the loop never changes it.

Position sizes are held at a stake the author would genuinely risk rather than a large round number,
because scale-invariant percentage returns hide a real constraint: live venues enforce a minimum
order notional, so a book funded too thinly per instrument produces trades that could never actually
be placed. Simulating a size you would not really trade is a quiet way to get an unexecutable result.

## Research log

Everything else is in [docs/RESEARCH_LOG.md](docs/RESEARCH_LOG.md): the task status table, every
experiment and its numbers, the paper books, the order senders (off by default) and the watchers.
