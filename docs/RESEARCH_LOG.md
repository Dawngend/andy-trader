# Research Log

These notes were in the README until 25 December 2026. Each one describes the project at the time it was
written, so older notes can differ from how things work now.

## What it does

```
collect  ->  observe            append-only OHLCV from keyless public venues
predict  ->  log in advance     one call per predictor, before the outcome exists
settle   ->  resolve blind      price lookup only, never reads the prediction
score    ->  Brier + skill      is this better than the base rate, and by how much
```

## The AI Step Under Seven Rules

The AI is one more predictor, and it is off unless `LLM_MODEL` is set. It calls the `agy` CLI in print mode using Dawn's Argon subscription. Its decision output is a probability for the next hourly close; code handles position size and exits. The default paper pipeline places no real orders; the separate Bybit sender requires explicit opt-in as documented below.

If a batch omits instruments, the AI retries those instruments once when the daily call cap allows it.
By default, a failed `agy` call leaves the prediction neutral. `LLM_FALLBACKS` can optionally list `codex,claude` as CLI fallbacks; it is empty by default.

| Rule | Code that enforces it | How to see its effect |
| --- | --- | --- |
| Fixed exits are set by code | `portfolio.py` stores a 2% stop and 4% target by default and closes at the first touched bracket. | Inspect paper trade reasons for `bracket stop` and `bracket target`. |
| Position size is set by code from volatility | `sizing.py` scales the cash fraction by recent hourly volatility, then applies its floor and cap. | Inspect the position size in the paper portfolio and trade records. |
| The list order is tested | `llm_agent.py` alternates ranked and shuffled lists; `rank_bias.py` compares conviction by displayed position. | Run `python -m andy_trader.rank_bias`. |
| Unused signals are measured by ablation | `ablation.py` removes each saved context section and compares the resulting probabilities. | Run `python -m andy_trader.ablation`. |
| A rule-based check reads every entry | `order_check.py`, called from `portfolio.py`, scores each entry and can halve its size when risk is above the historical 90th percentile. | Run `python -m andy_trader.order_check` to see flagged entries and bracket stops. |
| The ledger keeps what the AI saw | `llm_ledger.py` stores the rendered context, raw response, model, list position and decision with each call. | Inspect the `llm_decisions` table in the project database. |
| Saved decisions are replayed on a cheaper model before any upgrade | `replay.py` reruns saved contexts and compares paired decisions, settled Brier score and usage. | Run `python -m andy_trader.replay --model <cheaper-model>`. |

The same skill gate that blocks every other predictor blocks the AI until it beats the base rate on a real sample. So far, nothing in this project has beaten it.

These rules come from the DX Research Group paper [“What LLM Trading Agents Actually Do in Production”](https://arxiv.org/abs/2609.05663), which itself found no directional edge.

## TradingView market-data source

Andy Trader uses the workshop-authorized
[`Mathieu2301/TradingView-API`](https://github.com/Mathieu2301/TradingView-API) public API client as a
first-class OHLCV source. The Python adapter validates each returned bar before the normal collector
can append it to the evidence store. TradingView observations then pass through the same prediction,
settlement, scoring, freshness, and economic gates as the other venues. The connector uses no account
cookies or credentials and does not create an order path.

The authorization was provided directly to Dawn through the workshop for completing Andy Trader. It
is project-specific context and should be preserved when evaluating the integration even if the
general public documentation has not caught up.

Scheduled collection requests 120 TradingView bars per instrument and interval by default instead
of re-downloading the API maximum on every cycle. Set `TRADINGVIEW_BARS` from 1 to 500 when a deeper
manual backfill is needed. A venue with no successful row in 24 hours is temporarily backed off
after a failed attempt and probed again hourly; explicit `--venues` runs always bypass this throttle.
When Bybit is backed off, its three per-instrument positioning requests are skipped too, while the
independent Fear and Greed signal continues to collect.

```powershell
git clone https://github.com/Mathieu2301/TradingView-API ../TradingView-API
Set-Location ../TradingView-API
# The upstream project was rewritten in December 2026; this is the last version the adapter works with
git fetch origin 5baea86c8c7e576f13464919c86c3b4c4b0ecf4c
git checkout FETCH_HEAD
npm ci --ignore-scripts

Set-Location ../andy-trader
python -m andy_trader.tradingview --symbol BINANCE:BTCUSDT --timeframe 60 --bars 100
python -m andy_trader.collector --venues tradingview --instruments BTC-USD --intervals 1h
```

The newest returned bar is labelled `potentially_open`; like the current bars from other venues, its
changing values are preserved as distinct observations until the candle closes.

## The baselines

Any real model has to beat these out of sample, net of costs. The bar is the best of them, which in
practice is almost always `base_rate`.

| Baseline | What it does |
| --- | --- |
| `coin_flip` | Constant 0.5. The zero-information floor; Brier lands on exactly 0.25 |
| `random` | Uniform random, seeded. Badly calibrated on purpose, so reliability has something to catch |
| `base_rate` | The historical share of up-moves. **The one that is hard to beat** |
| `momentum` | Follows the last move, confidence scaled by its size |
| `ema_crossover_12_26` | Fast over slow EMA |

Baselines are capped at 0.65 confidence. A baseline emitting 1.0 is a strawman that Brier punishes so
hard that beating it proves nothing.

## Data sources

| Venue | open / high / low | close | volume | Notes |
| --- | --- | --- | --- | --- |
| `bybit` | yes | yes | yes | Default lead. Only venue giving full bars at both 1h and 4h. USDT-quoted |
| `coingecko` | **NULL** | yes | yes | 1h fallback. Its request-time quote is folded into the current hourly bucket |
| `coinbase` | yes | yes | yes | 1h only, no 4h granularity |
| `kraken` | yes | yes | yes | Registered, out of the default |

Two traps worth knowing:

**`degraded = 0` means the fetch succeeded, not that the bar is complete.** CoinGecko returns close
and volume only, and its NULL open/high/low is a legitimate partial observation. Any feature built
from highs or lows must filter on `high IS NOT NULL` rather than assuming.

**A failed fetch becomes a degraded row, never a skipped one.** A gap in the data is itself a fact
about what we could observe, and losing it makes a backtest quietly optimistic later.

## Storage

The two core audit tables are append-only in spirit. Supporting tables hold
signals, model-training decisions, and simulated paper-account state.

`crypto_observations` is keyed by a content hash of the bar's values, with `first_seen_at`,
`last_seen_at` and `times_seen`. Re-fetching an unchanged closed candle bumps the counter. A candle
whose values actually changed lands as a **new row**, because that is the honest record: we saw two
different things and kept both.

`crypto_predictions` is an audit record. Rows are written once and only ever have their `settle_*`
columns filled in. Any other update to that table is a bug.

## Status

| Task | State |
| --- | --- |
| CT-01 collectors, append-only observations | done |
| CT-02 prediction log and calibration harness | done |
| CT-03 dumb baselines | done |
| CT-04 walk-forward backtest, fees and slippage | done |
| CT-05 PyTorch predictor | evaluated, did not clear CT-03; remains opt-in |
| Positioning and sentiment predictors | evaluated, none beat the base rate |
| CT-07 walk-forward retraining and promotion gate | built; first candidate rejected |
| CT-08 paper portfolio | built; long, flat or short at 1x, simulated only |
| CT-09 local dashboard | built, read-only on `127.0.0.1:8787` |
| CT-10 risk interlock | built; evaluated every cycle, not only on entry |
| Live-performance demotion | built; a promoted model that stops beating the base rate is pulled |
| Skill gate on paper trading | built; every pair currently blocked |
| Intra-round continuation (1m) | built; collecting, not yet enough evidence to score |
| Unattended paper trading | scheduled every 15m; fast path scheduled every 1m |
| CT-11 complete-set detector | built; fee-aware, depth-aware, paper-only |
| Re-quote shadow trials | built; settled separately and never debits simulated capital |
| Live-money readiness gate | built; currently **NOT READY** and exits nonzero |
| Trend book `trend40` | paper; profit is one market move, no edge shown |
| Copy book | paper; one copy per wallet per token, no edge shown per event |
| Wallet scout | built; rebate label rule removed, `bigggggggg` and `lpgb` paused |
| Daily Opus decisions | paper coins and forex demo; judged forward, too early to say |

## Walk-forward result

Measured on 2026-09-05 using the existing BTC-USD 1h history with a 100-bar minimum expanding window,
1h horizon, 10 bps fee and 5 bps slippage on both entry and exit. This produced
120 genuinely out-of-sample windows. The series uses the same deterministic
one-row-per-open-time venue selection as live prediction; it does not erase the
small Bybit USDT/USD basis.

Calibration scores every forecast window. PnL uses one capital unit and only
compounds non-overlapping positions, so a 4h trade opened from 1h bars must
settle before that equity can enter another trade. This prevents four adjacent
4h forecasts from multiplying the same capital four times.

| Predictor | Brier skill | Reliability | Gross return | Net return | Trades | Max drawdown |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Coin flip | -0.0070 | 0.0017 | 0.00% | 0.00% | 0 | 0.00% |
| Base rate | -0.0075 | 0.0002 | +2.51% | -28.52% | 120 | 28.52% |
| EMA crossover 12/26 | -0.0084 | 0.0012 | -1.01% | -30.98% | 120 | 30.98% |
| Momentum | -0.0349 | 0.0127 | -1.54% | -31.35% | 120 | 31.35% |
| **PyTorch MLP, seed 1729** | **-0.0354** | **0.0143** | **-4.55%** | **-33.45%** | **120** | **33.45%** |
| Random, seed 1729 | -0.4553 | 0.1254 | -7.59% | -35.58% | 120 | 35.58% |

The PyTorch candidate lost honestly. Its 0.0143 reliability term and 0.1079
expected calibration error show material miscalibration despite chronological
temperature scaling; its 40.8% hit rate is not the headline. It trails the
coin flip, base-rate, and EMA baselines on calibration and the no-trade coin
flip after costs. It is therefore available only with `--include-model` for
continued evaluation and is not part of the default backtest or live call.

```bash
python -m andy_trader.backtest --instrument BTC-USD --horizon 1h
python -m andy_trader.backtest --instrument BTC-USD --horizon 1h --include-model
```

The notebook `research/pytorch_mlp_evaluation.ipynb` walks through the PyTorch part step by step.
I build and train a small MLP with PyTorch, temperature scale it on a chronological calibration
slice, and judge it by Brier skill on 362 later test bars. Its Brier score was 0.2505 against 0.2472
for the base rate, a skill of -0.0132. It was right 51.1% of the time, while always calling down
would have been right 55.2% of the time. This agrees with the 120 window walk-forward result above:
no PyTorch model here has beaten the base rate.

## Signal predictor result

Signal predictors use a rolling percentile over their own instrument and abstain
outside the outer quartiles. A signal also abstains when it is missing, has fewer
than 20 historical observations, or is older than its source-specific freshness
limit. These rules were fixed before running the comparisons.

Measured on 2026-09-05, the existing database produced 120 BTC-USD windows and 113 DOGE-USD windows at
the 1h horizon. Ten bps fee and five bps slippage were charged on both entry and
exit.

| Instrument | Signal predictor | Brier skill | Gross return | Net return | Trades |
| --- | --- | ---: | ---: | ---: | ---: |
| BTC-USD | funding_contrarian | -0.0221 | -4.21% | -15.07% | 40 |
| BTC-USD | fear_greed_contrarian | -0.0268 | +1.66% | -5.69% | 25 |
| BTC-USD | crowd_contrarian | -0.0367 | -5.40% | -24.72% | 76 |
| BTC-USD | crowd_momentum | -0.0371 | +5.52% | -16.01% | 76 |
| DOGE-USD | crowd_momentum | -0.0038 | +7.10% | -17.52% | 87 |
| DOGE-USD | funding_contrarian | -0.0113 | -0.06% | -17.55% | 64 |
| DOGE-USD | fear_greed_contrarian | -0.0506 | +2.69% | -4.74% | 25 |
| DOGE-USD | crowd_contrarian | -0.0750 | -6.91% | -28.34% | 87 |

Every signal predictor had negative Brier skill, so none beat the hindsight base
rate used by the calibration report. None beat the zero-trade coin flip net of
costs either. DOGE crowd momentum ranked above its walk-forward base-rate
predictor on Brier skill, but remained below zero skill and lost 17.52% after
costs. The 77.7% DOGE long ratio is therefore not treated as an edge: against
DOGE's own history it carries different information than BTC near 53.2%.

```bash
python -m andy_trader.backtest --instrument BTC-USD --horizon 1h --include-signals
python -m andy_trader.backtest --instrument DOGE-USD --horizon 1h --include-signals
```

## Retraining and promotion result

CT-07 adds a deterministic rolling retraining command, backward as-of joins for
funding, positioning, open interest, and Fear and Greed, a chronological
holdout, and a registry that records every promotion decision. Promotion
requires positive holdout Brier skill and a win over the base-rate predictor on
the identical holdout. A rejected candidate never enters the default live or
paper path.

The first real BTC-USD run used 168 training bars and 24 holdout bars with seed
1729. It scored **-0.0074 holdout Brier skill**, versus **-0.0061** for the
base-rate predictor, and was rejected. Its calibration temperature was 5.9667.
No weights were saved and no model is promoted. The registry records the loss;
the scheduled cycle continues to log only the five baseline predictors.

```bash
python -m andy_trader.training --instrument BTC-USD --horizon 1h
python -m andy_trader.training --instrument BTC-USD --horizon 1h --walk-forward
```

## Paper portfolio and monitor

CT-08 keeps persistent simulated cash, one long-or-flat position per predictor
and instrument, trading costs, immutable trade rows, and an equity curve. It
does not auto-select a predictor and is not part of the unattended cycle. The
current database contains one `baseline:momentum` BTC-USD portfolio at its
$10,000 starting value, flat, with zero trades. That is setup state, not a
performance result.

CT-09 serves the same database on localhost only. The first page (`/`) shows the
forex demo account and the crypto paper books side by side: what each made or
lost, its line over time, and which trades or books it comes from. Slide along
the line to see any earlier moment. `/details` shows collection health,
prices, predictions, calibration, model promotion decisions, and paper equity.
It does not place trades. The score display and CLI exclude, and explicitly
count, predictions whose call-time reference data exceeded the configured
freshness ceiling. Collector health is evaluated against the series the two
scheduled loops currently run, so a retired historical series cannot make the
dashboard red and a configured series that never appears cannot look healthy.

```bash
python -m andy_trader.portfolio --predictor baseline:momentum --instrument BTC-USD --horizon 1h
python -m andy_trader.dashboard
```

## September 5 collection incident

The local network presented an untrusted certificate chain for Bybit,
Coinbase, and Kraken. Certificate verification remains enabled: there is no TLS
bypass, DNS override, or proxy in this project. The unattended cycle now stops
retrying a certificate failure, journals each phase to `.cycle-run.jsonl`, and
uses CoinGecko only for instruments missing a usable 1h primary result.
Every cycle and fast-pass journal entry includes a per-run `run_id` and
monotonic `elapsed_seconds`, so events from overlapping scheduler invocations
can be correlated and slow phases can be identified without an external
telemetry service. The fast runner records `fast_pass_started` before opening
SQLite, which preserves evidence when database connection itself is the
failure.

At 09:32 PHT the real scheduled task completed successfully under that path:
all 16 Bybit requests failed, CoinGecko recovered seven of eight instruments,
70 fresh calls were recorded, LINK-USD abstained, and the task returned 0.
Calls created earlier during the outage include 230 references older than 90
minutes. Those rows remain immutable audit evidence, but the scorer's quality
gate excludes and reports them rather than pretending they were honest 1h/4h
forecasts. Future live and paper decisions also abstain on stale input. Each
network request is capped at one eight-second attempt because the next
15-minute scheduled pass is the retry; this bounds a fully hung cycle below its
cadence instead of compounding retries inside retries.

## The horizon was closed before any model existed

The most useful result here was not about a predictor. It came from asking what
accuracy *any* predictor would need at a given horizon merely to break even:

```
EV per trade = M(2p - 1) - C          break-even  =>  p = 0.5 + C / (2M)
    M = average absolute move over the horizon
    C = round-trip cost (fee + slippage, entry and exit)
```

`C` is a flat ~30 bps whatever you trade. `M` is not: it grows with the horizon.
Measured on this repository's own BTC history:

| Interval | Average move | Cost as share of move | Break-even win rate | |
| --- | --- | --- | --- | --- |
| 1m | 1.4 bps | 2128% | 1114% | impossible |
| 1h | 23.6 bps | 127% | **113%** | impossible |
| 4h | 48.8 bps | 62% | 81% | very hard |
| 1d | 151.7 bps | 20% | 60% | plausible |

**At the 1h horizon this project spent months trading, the cost of a round trip
is larger than the average move being traded.** The break-even win rate is above
100%: a predictor that was right *every single time* would still lose money. No
model, threshold or gate can repair that, because it is not a modelling problem.

Best directional accuracy observed across every predictor here is about 52%.

So the six negative results above were over-determined. Even had one of them
found real signal, the horizon it was pointed at could not have paid for it.
Collection and prediction now include 1d, the shortest horizon where profit is
available at all, at the honest cost that evidence accrues 24x more slowly.

```bash
python -m andy_trader.economics --intervals 1m,1h,4h,1d
```

This is worth running before building a predictor, not after. It is the cheapest
question in the project and it invalidates the most work.

## Trading less often does not rescue it either

The next honest question, once the daily horizon reopened profit in principle:
was every baseline losing simply because it traded on every call, including weak
ones? A predictor with a real but small edge, forced to pay a round trip on
every signal regardless of strength, can lose money net while being genuinely
right more often than not. That is a distinct failure from having no edge at
all, and it deserves a distinct test rather than being waved away.

`run_backtest` now takes a `conviction_threshold`: only trade when probability
exceeds it (long) or falls below its mirror (short), leaving calibration
scoring untouched so a threshold cannot hide a badly calibrated predictor by
simply trading it less. Swept 0.50 through 0.75 on daily BTC-USD:

| Predictor | Net at 0.50 | Best net (any threshold) | Trades at best |
| --- | --- | --- | --- |
| `momentum` | -66.25% | **-53.21%** at 0.55 | 335 of 399 |
| `ema_crossover_12_26` | -71.43% | **-32.29%** at 0.60 | 209 of 399 |
| `random` | -66.54% | -38.29% at 0.65 (non-monotonic, noise) | 272 of 399 |

Gross return actually improved as the bar rose: `momentum` reached **+27.96%**
gross at 0.55, meaning its most confident calls really were more often right.
Net return never got near zero regardless. The edge concentrated in a
predictor's strongest calls is real but too small to survive a single round
trip once isolated, let alone the hundreds this repository's baselines still
take even at a raised threshold.

(Baselines cap confidence at 0.65 by design, which is why every baseline but
`random` shows zero trades above that point; there is no higher-conviction
tier of momentum or EMA-crossover calls left to test.)

```bash
python -m andy_trader.backtest --instrument BTC-USD --interval 1d --horizon 1d \
  --conviction-sweep 0.50,0.55,0.60,0.65,0.70,0.75
```

So this was not overtrading masking a real edge. It was checked, not assumed.

## The skill gate

CT-07 gates machine-learned models hard: a candidate may not serve until it beats
`baseline:base_rate` on a holdout. Paper-trading a *hand-written* baseline was gated by
nothing at all. It was a config string, so any predictor named on the scheduled task began
deploying capital immediately and kept deploying it no matter how it scored.

What that cost: `baseline:momentum` ran eight instruments to -3.28% with zero winners. Its
calibration bins say why, and it is not fees. Over 2,818 settled calls it scored -0.0390
skill with a **47.1% hit rate**, and it was inverted at the extremes: when most confident
price would fall, price rose 56-65% of the time.

`andy_trader/paper_gate.py` now applies the same bar to everything, judged per instrument,
since "works on BTC" is not evidence about DOGE. It blocks entries only and never exits;
trapping a position inside a safety check would be a failure mode invented by the check.

```bash
python -m andy_trader.paper_gate
```

Deliberately **not** included: inverting momentum. A 47% hit rate over one regime is not a
licence to trade 53% the other way. That is fitting the sign to the sample.

## The probe book

The AI batch context shows the last five closed `probe` trades per instrument as a small sample hint.
Those recent results are not evidence for the skill gate.

The skill gate above is why `llm:agent` cannot deploy real-stake paper capital until it has
accumulated 200+ independent settled calls that beat the base rate and cover costs. But it
cannot *accumulate* that record just by being logged in `crypto_predictions` -- a prediction
that is never traded never produces a trade-costed, mark-to-market result either, and that is
exactly the evidence the gate is checking for.

The probe book is the thing that lets evidence start accumulating. Run from `run_cycle.py`
right after the AI batch writes its predictions, it paper-trades the latest `llm:agent` call for
every scheduled instrument automatically, with **no skill gate and no approval step**. It reuses
`andy_trader.portfolio` entirely -- the same sizing, the same 2%/4% stop and target bracket, the
same fees, slippage and 1x leverage -- so its results are directly comparable to a gated book's.
The only differences: its capital is booked under the predictor name `"probe"` instead of
`"llm:agent"`, with its own PHP 1,000 stake per coin (independent of whatever
`CRYPTO_PAPER_STARTING_CASH` the gated books use); the skill gate (`paper_gate.py`) is bypassed
outright; and every trade's `reason` is tagged `ungated`, so the audit trail itself explains why
a trade exists with no settled evidence behind it.

Because the probe book writes to its own book name and never writes new rows to
`crypto_predictions`, it is invisible to `paper_gate.evaluate_paper_eligibility` (which only
scores `crypto_predictions` by predictor name) and to any future real-money evidence bar built
on top of it -- its results can never accidentally count toward either. The dashboard
(`andy_trader/dashboard.py`) shows it in its own "Probe Books (ungated)" panel, separate from the
gated "Paper Portfolios" panel and excluded from that panel's aggregate summary.

A position in the probe book never jumps directly from long to short (or short to long): the
same hysteresis `decide_side` already applies to every book forces it to close to flat first,
then open the new side on the next cycle, so `PortfolioError`'s guard against a direct flip can
never trigger.

The probe book has no standalone CLI; it runs as part of `run_cycle.py`
(`andy_trader/probe_book.py` exposes `probe_trade_once` for that call site and for tests).

Alongside it runs `probe_x10`: the same calls and the same PHP 1,000 stake per coin at ten times
the leverage, so a 2% move is a 20% move on the stake and it carries a liquidation price the 1x
book does not. It exists because "fast 10x trades would compound quicker" is a claim, and the
honest way to answer it is to put identical calls through both books and read the two equity
curves side by side -- leverage multiplies the losses just as faithfully as the wins. It is
**paper only**: simulated money, real prices, no real order anywhere.

## Two measurement corrections (2026-09-28)

Both were found by measuring the store against itself, and both were reviewed adversarially
by a second agent over ten rounds before they reached `main`.

**Overlapping calls were counted as separate evidence.** The scheduler logs a call every 15
minutes for every horizon, so four 1h calls, or 96 daily calls, share one outcome window.
Measured as realized net return per call, `baseline:random` on AVAX-USD at 1d showed +304 bps
per call with a t-statistic of 15, which a coin flip cannot do: its 1,039 "settled calls" were
17 independent days. BTC-USD momentum at 1h had 280 independent calls behind 1,255 logged. The
skill gate now counts, scores and windows only non-overlapping calls, so its 200-call minimum
means 200 separate outcomes, and the scoreboard and dashboard show both numbers. No verdict
changed: every pair was blocked before and after. The honest consequence is that a daily
predictor now needs about 200 days of history before it could trade.

**Settlement often used a price from before the call resolved.** A bar that is still forming
is stored as several snapshots, all seen once, and settlement picked among them arbitrarily.
58% of 1h calls were settled on a price captured before they resolved (median 15, up to 45
minutes early), so many "1h" calls were really scored on 15-45 minute moves, and fast 2m
settlement ran one bar later than the history it was fitted on. Settlement now uses the first
known price at or after the resolve time: a snapshot's capture time, or a completed bar's end.
It waits while a missing bar can still be refetched and only then falls back to the latest
earlier price, saying so in the settlement note. Replayed on the live store, 20% of 1h outcomes,
10% of 4h, 2% of 1d and 2% of fast 2m flip. Re-scored on corrected outcomes, scores move both
ways and no hidden edge appears. Recorded outcomes were not rewritten, so scores before and
after this change are measured slightly differently. The first live cycle on the new rule
settled 81 of 81 due calls, none early (median 0.3 minutes after the resolve time).

The dashboard now defaults to a corrected-settlement-only decision view and keeps the mixed
historical record behind an explicit audit-view selector. Legacy notes, malformed notes,
earlier-price fallbacks and any early captures cannot count toward the paper-capital gate or
live model demotion. This changes no stored row: it draws a conservative evidence boundary
around the append-only record.

## Intra-round continuation, and why a real signal still loses

A widely-shared bot claimed to turn $250 into $13,000 trading Polymarket's 5-minute BTC
market: with two minutes left in a round, if price has already moved, bet the move
continues. Rather than argue about it, it was measured.

On 30 days of 1-minute bars (8,640 clock-aligned rounds) the signal is **real** and
monotone in the size of the move:

| Move at the 2-minutes-left mark | Rounds | Continued |
| --- | --- | --- |
| $20-40 | 1,885 | 82.0% |
| $40-70 | 1,438 | 88.1% |
| $70-100 (the bot's own filter) | 676 | **91.7%** |
| $100-150 | 510 | 96.7% |

The signal was never the problem. Against 400 real resolved Polymarket rounds, the
favourite won 94.16% at an average price of $0.9266, an edge of +1.5 points, which is
**inside its own standard error (±1.59) and smaller than the spread crossed to enter**.

And more decisively: at the source bot's stated 50%-of-bankroll stake, that edge produces
**negative compound growth despite positive expected value**, because 50% is roughly 2.5x
the Kelly-optimal stake and past 2x Kelly growth turns negative by construction. Winning
94% of trades and still reaching zero is the actual failure mode.

`andy_trader/fast_momentum.py` keeps the signal and replaces the sizing with capped
fractional Kelly that stakes nothing without a measured edge and ignores any band with
fewer than 30 samples. `tests/test_fast_momentum.py` encodes the finding as an assertion.

## Complete sets: the gaps were read skew, not arbitrage

CT-11 measures whether equal shares of both outcomes can be bought for less than their
combined $1 face payout. It walks the full ask depth on both legs and applies Polymarket's
current 7% Crypto taker-fee formula per price level. It never places an order.

The September 18 audit began with 1,435 observations across 294 rounds and three distinct UTC
collection days. Forty-four rounds were below $1 before fees; only thirteen survived after
fees. The paper account ultimately settled six historical positions from single quote snapshots
for $1.6521 realized profit. Those are simulated quote fills, not evidence that two real orders
would both have executed.

Every exact post-fee edge in the stored data appeared in only one observation. None remained
net-mispriced at the following one-minute sample. This matters because Polymarket's batch-order
response is not atomic: each order can be accepted or rejected independently. Even two FOK
orders can leave a directional position when one complete leg fills and the other fails.

The paper path now uses Polymarket's official `/books` batch endpoint, so Up and Down are read in one
response instead of from independently timed requests. A batch is rejected if the server timestamps
for its two books differ by more than 250 milliseconds. Each scheduled invocation watches BTC, ETH,
SOL, and XRP together for approximately one scheduled minute: 51 synchronized full-depth batches at
the default half-second cadence. Token discovery is cached per five-minute market and all eight outcome books
share one request per sample. This covers most of each scheduled minute without a new runtime
dependency and remains far below the documented `/books` request limit.

All 51 batches are still evaluated. To prevent routine non-edge half-second quote churn from growing
SQLite by nearly 300,000 rows per day, storage keeps every gross or net edge, every transition in
edge/measurability state, every tenth ordinary sample as a heartbeat, and the final sample.
`--paper-store-every-samples 1` restores full raw persistence for a targeted diagnostic run.
Existing evidence is never deleted or rewritten.

Every post-fee edge in that burst, including edges too small to deploy, gets an append-only attempt
outcome. The learning report separates feed failures, vanished edges, surviving net edges, edges that
retained 0, 50, 100, and 200 basis points, and simulated trades opened. These intermediate thresholds
are diagnostics only; only the unchanged 200-basis-point gate can open a paper trade. The first valid re-quote from each
round also becomes a shadow trial. It is settled against Polymarket's published outcome and reports
the hypothetical profit or loss at the second quote, even when the deployment gate correctly refused
the entry. Shadow trials do not debit the paper account and do not count toward live-money readiness.
Capital still fails closed unless the same edge survives within five seconds and both snapshots
retain at least that 200-basis-point all-in margin. New paper trades record both costs and their
confirmation delay. Historical single-snapshot trades remain labelled as legacy evidence rather
than being silently upgraded. Paper accounting reports cash and marked equity separately, so an
open complete set no longer looks like an immediate loss simply because its cash was reserved.

```bash
python -m andy_trader.complete_set --report --paper
python -m andy_trader.complete_set --paper --assets btc,eth,sol,xrp
python -m andy_trader.live_readiness
```

The readiness command exits nonzero until all blocking evidence exists: execution-host geographic
eligibility, at least fourteen distinct observation days, at least one hundred settled re-quoted
paper trades with no non-profitable settlement, an authenticated execution adapter, and verified
handling for a one-leg-filled / one-leg-failed event. Meeting those minimums would permit a new
review. It would not guarantee profit.

**Where it stands (2026-09-28).** Over 12 collection days and 2,152 rounds, 22 rounds were below
$1 after fees: about 1%. Every one of the nine net edges that reached the re-quote step was gone
when the second synchronized quote arrived 0.8 to 1.2 seconds later; the re-quoted all-in cost was
$1.018 to $1.109 every time, including an edge first seen at $0.806. All nine shadow trials settled
at the re-quoted price lost money (-$3.63 in total). So at this system's roughly one-second
execution latency, the mispricings it can see do not last long enough to be bought, and the
readiness gate's hundred confirmed trades cannot accumulate. Closing that gap would take a
different system (sub-second, co-located execution), not more of this one; the research path is
effectively closed rather than merely waiting for data.

**Why (2026-09-30, [full report](../research/REPORT_2026-09-30_polymarket_edges.md)).** Polymarket's Up
and Down books mirror each other, so in a consistent book the two best asks sum to $1 plus the spread.
The live record shows it: sub-$1 best-ask sums fell from 84 in 6,099 observations (Sep 6 to 19) to 7 in
124,609 (Sep 20 to 29), the day the collector switched to synchronized batches. Replaying 64 hours of
public L2 books (PMXT, 653 BTC 5m rounds) through the unchanged `observe_complete_set` found the rest
are one side's quotes going stale while the other side moves. Separately, 381 million fills across
134,253 Up/Down rounds show late-round prices are calibrated, and "buy the favorite near the close"
loses money at the prices a buyer actually pays.

## Weather buckets: the first edge that survives measurement

Polymarket's daily-high temperature markets settle on an airport weather station, and that station's
public METAR reports reproduce 99.07% of their resolutions. Once the day's running high passes a bucket
by one degree, the bucket is decided hours before the market closes, and 3,892 of 3,893 such early
calls were right. Historically, buying the already-decided side within 5 minutes of the deciding report
would have netted about $3,600 over 15 months across five cities; at 15 minutes about $690, and at an
hour almost nothing. It is real, small, and a race
([results](../research/weather_scoping/RESULTS.md)).

`andy_trader.weather` paper-trades it every minute for London and NYC: it reads METAR, times each
bucket from the report that first decided it, walks the decided side's real order book, and opens at
most one paper trade per bucket when it is still offered below $1 after the market's own fee. It makes
GET requests only and holds its own gate: 200 settled trades, positive net and recent PnL, and a hit
rate above cost break-even.

```bash
python -m andy_trader.weather run --cities london nyc
python -m andy_trader.weather report
```

## Order intents and the dry-run executor

An order intent (`andy_trader/order_intent.py`) is one frozen record per decision: instrument,
side, size, stop, target, the source decision id, a creation time, a short expiry, and the
skill gate's verdict at that moment. It is stored in `order_intents` and never mutated.

`andy_trader/dry_run_executor.py` reads unexpired intents and re-checks each one against the
world as it stands *now* -- a fresh price, a fresh skill-gate read, the single leverage the
sender uses (`REQUIRED_LEVERAGE`, equal to `bybit_sender.LEVERAGE`; anything else is rejected), a max
size per coin, and a max-trades-per-hour limit -- then writes a `would_send` or `rejected` row
to `order_decisions` with the reason. By default it sends nothing. The legacy `send_order`
stub still raises `SendNotImplemented` and is never called. `ALLOW_LIVE_SEND` stays False
and is ignored. The separate Bybit sender is available only through the explicit live seam below.

```bash
python -m andy_trader.dry_run_executor
```

## Bybit Live Sender (Off By Default)

Enabling real execution needs Dawn's explicit go after reviewing the paper evidence in
`research/real_money_evidence_bar.md`. Building this module does not enable it. No source
edit is ever needed to enable or disable it.

Both switches are required for the executor to make any HTTP call:

- The actual process environment has `ANDY_SENDER_LIVE=on`, exactly lowercase, with no spaces.
- The command is `python -m andy_trader.dry_run_executor --live`.

Without either switch, execution is dry run with zero sender HTTP calls. To verify it is
off in PowerShell, remove the switch and run without the flag:

```powershell
Remove-Item Env:ANDY_SENDER_LIVE -ErrorAction SilentlyContinue
python -m andy_trader.dry_run_executor
```

`BYBIT_API_KEY` and `BYBIT_API_SECRET` must be supplied through the process environment.
`POLYMARKET_PRIVATE_KEY`, `POLYMARKET_FUNDER_ADDRESS` and `POLYMARKET_SIGNATURE_TYPE`
also come only from the process environment. The `.env` loader ignores these three names,
both Bybit credentials and both `ANDY_SENDER_*` switches. Credentials
and signatures go only in authentication headers and are redacted from the journal.
Testnet (`https://api-testnet.bybit.com`) is the default. Only the exact process value
`ANDY_SENDER_NET=mainnet` selects real mainnet (`https://api.bybit.com`).

The sender supports USDT linear perpetuals in one-way mode, with **10x leverage and isolated
margin**. Dawn must switch the account to isolated margin herself; the sender never changes
margin mode. An intent must ask for exactly that 10x or the sender refuses it, which is the
same rule the dry-run executor applies. Its absolute paper size scales margin as
`16 * clamp(size / 500, 0.1, 1.0)` USDT, with a **16 USDT margin cap** (about PHP 1,000).
Notional is margin times 10 before quantity rounding. Quantity, stop and target round down
to the exchange steps. Minimum-quantity or minimum-notional failures are refused, never
resized upward. BTCUSDT may exceed this budget and be refused; that is expected.

The sender's own limits apply in addition to the unchanged dry-run checks:

- At most four live order attempts in a rolling hour, globally, to contain a runaway loop.
- At most 8 USDT of worst-case entry-to-stop risk per UTC day, including the candidate:
  `qty * abs(entry_price - rounded_stop)`. Every saved attempt counts regardless of status,
  including rejected, cancelled and manually cleared orders. This is a risk reservation,
  not a realized-P&L calculation or a guarantee against slippage.
- Those database limits (kill switch, four per hour, daily cap, intent expiry) are checked
  *before* the exchange leverage change is signed, and again inside the write transaction, so
  a refused intent never alters the account's leverage.
- Any tripped kill switch for the intent's predictor/instrument blocks entry. Stored prices
  older than 90 minutes, ticker divergence above 3%, and stops wider than 5% are refused.
  At 10x, a stop wider than that can approach liquidation before it can protect the trade.

An OS-held `.sender.lock` serializes sends and releases automatically if the process exits.
The database records a unique intent and deterministic order link before submitting an
entry. A transport failure stays `pending` and is never retried. Existing exchange positions
and non-terminal local rows block stacking. Refusals and dry runs write no `live_orders` row;
they appear in the logging journal. Exchange acknowledgements and confirmation are saved
in `live_orders.exchange_response`, including partial filled quantities. The original order
quantity stays reserved for daily risk even if only part of the order filled.

Confirmation polls realtime then history every two seconds, for at most 15 attempts. Timeout
requests cancellation and reconciles once more. Filled positions get up to three protection
reads; persistently missing stop/target triggers a reduce-only close. A close is recorded as
`error_naked_closed` only after fill confirmation; uncertainty stays blocked for review.

Check Bybit's positions and orders first before clearing any local block:

```powershell
python -m andy_trader.bybit_sender status
python -m andy_trader.bybit_sender clear 123 --reason "Checked Bybit: no remaining position or order"
```

`status` lists non-terminal rows and their age. Only `filled`, `cancelled`, `rejected` and
`cleared_by_dawn` are terminal. Clearing records the reason and UTC time; it does not cancel
anything at Bybit, remove daily/hourly usage, or permit the same intent to be sent again.

## October follow-ups: one lead, one dead end, one logger

Three questions came out of the October losses, each answered with the same rule as everywhere
else here: score it against the real price, and count costs.

**The fast continuation signal against the real order book.** Scored against the actual best ask
(`research/fast_book_vs_asks.ipynb`), `fast:continuation` loses: 1,128 matched bets, 85.1% won,
average ask 0.878, average profit -0.027 per contract. Its edge only exists when the favourite is
cheap. Where the ask was under 0.70 there were 137 bets, 59.1% won, +0.129 per contract (95%
bootstrap interval +0.039 to +0.213, positive in both halves, median 264 shares at the ask). The 0.70
cut was chosen after looking at that data, so it is a hypothesis, not a result.
`andy_trader/cheap_ask_book.py` was the paper forward test. New bets are paused since 25 December 2026:
scored with Polymarket's published results instead of Binance prices, 710 bets lost $328. The first look
above used Binance prices too. The book still scores old decisions with the published results.

**A time-series foundation model.** Kronos (a published pretrained candlestick model) was replayed
on 488 past windows over eight coins (`research/kronos_backtest.ipynb`). Direction hit rate was 0.51
at four hours and 0.49 at one day, and its Brier skill against the base rate was -0.25 and -0.33: it
was confident (said 0.9 when 0.41 happened) and wrong. Only about eight days of unbroken hourly
candles were available, so this is a rough read, not proof. The live `kronos:small` predictor stays
as a free advisory challenger that the normal settle job scores; it is not promoted.

**Funding-rate gaps between exchanges.** A first look found Binance, Bybit and OKX BTC funding rates
differing by about 5.9% a year before costs, which at 15 bps per leg over four legs takes about 37
days to earn back. `andy_trader/funding_gap.py` logs public funding rates from the three venues so
the size and persistence of real gaps can be measured before anyone builds on them.

## Bond Book (Paper Only)

Run `python run_bond_book.py --report` for one public-data pass and a report;
`--database PATH` selects a different local database. Errors are recorded in
`.bond-book.jsonl`. No orders are placed and no schedule is installed.

To review a past cohort without collecting or settling anything, run
`python run_bond_book.py --database PATH --cohort-since YYYY-MM-DD`. It opens an
existing database read-only, includes positions opened on or after that UTC date,
and prints the report without running a pass. Both `--database` and a valid date
are required, and a missing database or table returns an error instead of creating one.

The book buys 100 paper shares of either side of an active binary crypto price
market ending within three days (reach, dip, above, below, or Up or Down).
The full ask fill must average 0.90 through 0.95 inclusive and leave at least
0.015 per share after entry fees. Fees use `taker_fee` at each filled level with
the 0.07 crypto rate. New Up or Down entries are paused; the slice stays in old
results but no longer accepts positions. It holds at most 30 positions, with at
most two per event. A unique market-side key prevents repeat purchases, including
after settlement; database transactions enforce the limits during overlapping runs.
No lock file is used.

Closed markets settle only when Gamma reports one outcome at least 0.99 and the
other at most 0.01. Winners pay 1 per share with no exit fee; unclear results stay
open. Gamma's event `crypto` tag (id 21), market `endDate`, and JSON-encoded
`outcomes`, `clobTokenIds`, and `outcomePrices` were checked with public reads on
2026-10-27.

The report groups settled results by their stored entry band: 0.80 to 0.90,
0.90 to 0.95, and 0.95 to 0.98. Older positions may retain the band label
stored when they were opened.
The cohort report applies the current 0.90 to 0.95 entry rule and leaves out
paused slices, so use the regular report to see old bands.
The win-rate gap above average entry price measures the edge before fees; profit
per share includes fees. Dollar wins, losses, and the loss-to-win ratio show how
many wins a loss erases. Skip counts are daily side checks, so repeat checks count
again. A verdict waits for 100 settlements, states the loss count, and shows
positive edge only if the entire bootstrap 95 percent interval for average profit
per position is above zero. Otherwise it says "no edge shown".

## November 17 checks: where the paper profit comes from

Two paper books were showing a profit, so I checked how many separate bets stood behind each
number. Everything here is paper only.

**The trend book profit is one market move.** `trend40` holds eight coins long or short at $1,000
each on a 40-day rule, once a day. On 2026-11-17 it was up $1,608 on $8,000. The eight coins' daily
returns have an average correlation of 0.875, which is about 1.1 independent bets, not eight. 92%
of the profit came after 2026-11-01, when all eight positions were short and prices fell about
20%. Shorting all eight once at the first fill, with no rule at all, would have made $2,014. The
rule did turn the book short in time, but that is one correct call on one move, not yet an edge
([note](../research/trend_concentration_check.md)).

**The copy book profit is a few large positions.** The copy book copies buys made by a chosen
Polymarket wallet. If the wallet exits before settlement, the paper copy sells only when the
bids cover all its shares, paying the fee at each price. It previously opened 100 paper shares
for each buy. `dromedaryy` showed +$3,193
on 104 settled copies, but those are 13 tokens, and 51 of the copies (+$2,536) are on one esports
game. Counted per event, the bootstrap interval includes zero, and the first copy on each token
adds up to -$71. All of the profit is in later copies on two events, which fits a wallet that adds
to its best ideas and equally fits two results going its way. The copy book now takes one copy
per wallet per token, and the strategy manager counts events, not positions
([note](../research/copy_book_token_concentration.md)).

**The wallet scout made two bad picks and had one wrong label rule.** The scout profiles
leaderboard wallets and labels how each one trades. It picked `bigggggggg` and `lpgb` as
`longshot` wallets, but their recent buys did not match that history: 69% of 162 recent
`bigggggggg` buys were priced 0.80 or higher, and `lpgb` had stopped buying a week before it was
added (two buys in its latest 500 rows, one at 0.985). Both are paused. Separately, 25 of the 35
`market_maker` labels in the newest run came only from the rule "any maker rebate row", and the
rebate count follows how long the activity window is, not market making. That rule is removed
(notes: [bigggggggg](../research/bigggggggg_profile_check.md),
[lpgb](../research/lpgb_profile_check.md), [maker label](../research/scout_maker_label_check.md)).

**What this means.** No strategy here has proven an edge in paper trading yet. The useful part is
the tooling that measures how many independent bets a result rests on.

The December 25 audit found that repeat copies overstated paper profit and that the total left out
Cheap asks and Weather bets. The total now counts only the first copy per wallet and token, includes
both books, and holds their waiting bets at cost. Cheap ask results count only when confirmed by
Polymarket. New copies and early exits use Polymarket's market fee (7% if unavailable). Stored trades
and past snapshots are unchanged.

## Long-term mix

The `mix` rule and its test were fixed before anyone saw the results. Each month, the rule gave
SPY, EFA, IEF and GLD weights inversely proportional to the standard deviation of their last 60
daily returns. It used the last close of the month and traded at the next trading day's close.
From October 2005 to December 2026, with dividends included and 0.10% charged on purchases and
sales, the mix earned 6.9% a year against 1.8% for cash. Its worst fall from a peak was 19%.
It finished ahead in 86% of rolling one-year periods and every rolling five-year period.
These are historical test results, not a promise about the paper account.

## The daily loss stop of the trend books, tested on eight new coins

The trend rule had done better without its 5% daily loss stop on every part of the old history, but those years had been seen
before. On 26 December 2026 the same rule ran on eight coins never used here (February 2021 to December 2026), with the pass
marks fixed first. Without the stop it made 161% instead of 58%, but the difference could be chance (p = 0.16, and only 5 of 8
coins were better). Two of four marks failed, so `trend40` keeps its stop. The stop halves the worst day and barely changes
the worst fall. The same work showed that a book restarted by hand after a 25% fall stopped again on the next pass. The fall
now counts from the restart. The total loss limit still counts from the start.

## Daily Opus decisions

The hourly forex learner showed no edge (a one-year replay lost 13%) and no direction rule for coins was
proven. Since December 2026 Claude Opus 5.6 makes one decision a day instead, and it is judged only on what
happens after each decision is saved.

**The question.** The evidence text holds, for each of the 16 instruments, the last finished daily closes,
returns, volatility, distance to the 60-day high and low, trend, funding or holding cost, the open position
and the last five decisions with the price since. Bars that had not finished are left out. Claude may only
search and read the web: no files, no shell, no MCP servers. `OPUS_CLAUDE_PATH` in `.env` points to the
`claude.exe` to use.

**The answer.** One JSON object with 16 decisions, or nothing is saved that day. A missing or repeated
instrument, a number outside 0 to 1, or an answer from another model refuses everything. Accepted decisions go
into `opus_decisions`: the coins in the crypto database, the forex pairs in `fx_demo.db`. The question, the raw
answer and every failure are in `.opus-book.jsonl`. After a failure the old positions stay.

**The paper book.** Each coin has its own $1,000. The size is 2% divided by the coin's normal daily move, at
most 80%, times the conviction, so all eight coins together stay below 1x. A trade closes at a loss of 2 or a gain
of 4 normal daily moves, fixed when it opens, and the coin then waits for the next decision. The exit counts from the
minute that touched the level, or at that minute's open if the price jumped over it. A decision is traded
once, on its own day. Only a missed close is still done later. A position of the same direction is left alone
unless its size is off by more than half, because a resize pays to close and to open. Trades pay the usual fee
and slippage, and every Bybit funding payment is paid or received. Only prices of
finished bars are used. On the third day in a row without a decision the book goes flat.
`python run_opus_trader.py --book-only` asks nothing. It charges funding, checks the stops and the loss limits,
does what is left of the newest decision, and saves what the book is worth. Run it every hour, so that a stop
does not wait a day. It can run while Claude is thinking.

**Forex.** With `"decided_by": "opus"` the learner takes its target from the newest decision, for at most 30
market hours. After that it keeps open trades with their stops and opens nothing. A close needs no fresh prices, so
it also works in the first hour after a weekend. Sizes, stops, the exposure
cap and the sender are the same as before. The trades are labelled `opus`, and the strategy pick of the same
hour is saved in `fx_learner_shadow` so both can be compared.

**The report.** A probability is scored from the first hourly price after the decision to the first one 5 days
later. The Brier score is set against always saying 50% and against the share that went up. The result of the
paper book is set against a chance test: the same trades, 1,000 times, with a coin flip for each opening day that
decides if that day's trades are reversed. Whole days are flipped because the coins move almost as one. Sizes,
holding times and exits stay the same, so it is not a replay of other books.

The 2021 to 2026 replay estimated that funding cost the trend rule about $5,300 on $8,000. The `trend40`, `trend_vote`, `acct500`, and `trend40_nostop` paper books now share the Opus funding ledger (`paper_funding`). Each payment uses the position held at the time, the exact Bybit hourly open, and the stored Bybit rate. The first run settles available history from each book's first trade, and missing data is picked up when it arrives. The old payments were about 20 dollars over all four books and at most 0.4% of one coin's money, so they are booked like any other payment and cannot reach a loss limit.

## Honest expectations

CT-05 did **not** beat the base rate net of costs, and neither did anything else. That is a real
result and this repository was built to record it rather than to tune until the number looked good.
Most apparent short-horizon edge turns out to be round-trip cost that was never subtracted.

The November paper profits do not change this: see
[November 17 checks](#november-17-checks-where-the-paper-profit-comes-from).

The durable value here is the engineering: scheduled collectors, append-only history, blind
settlement, walk-forward evaluation, and calibrated prediction logging. That survives either outcome,
which is the point of building the measurement before the model.

## Probe Watch

Run the paper-only probe watcher with:

    python run_probe_watch.py

Use --database PATH to override the database. The scheduled task AndyTrader-ProbeWatch runs it every minute. Each pass fetches Binance minute bars, runs risk and bracket exits for probe and probe_x10, marks equity, then requests AI only when LLM_MIN_MINUTES and LLM_DAILY_CALLS allow. Model requests time out after 25 seconds. Prices older than 2.5 minutes are skipped. Each batch can trade once per book. Closed trades (including entry costs) and stale-price skips are recorded in .probe-watch.jsonl. run_cycle.py no longer requests AI batches or trades these books.

Paused books skip risk checks and equity marks for coins without a position. Price collection continues, and any open position still gets risk checks and a mark, including on the pass that closes it.

`PROBE_MIN_HOLD_MINUTES` defaults to 15; probe and probe_x10 ignore signal exits until this age, while stops, targets, liquidation, and the risk interlock still close immediately. Set it to 0 to disable the hold.
Hourly trade-limit `throttled` risk events are recorded once per book and instrument per clock hour.

## Paper Trade Watch

Run `python trade_watch.py` every two minutes. It reads the database without changing it and never places trades. It checks new paper trades for price, fee, size, and open-position brackets, then checks the latest 1m BTC bar, new AI decision statuses, and new risk events. Results go to `.trade-watch.jsonl`; new problems also appear in `research/watch_alert.md`. To launch a repair command for new problems, use `python trade_watch.py --fixer "your command"`. The command is limited to one launch per ten minutes.

The watch also alerts on logged failures from the copy book, trend book, Opus decisions, profit report,
forex loop, 15-minute cycle, and fast pass (at most once per source per six hours). A missed pass is not a failure.
Free space below 5 GB on `C:` or the database drive triggers one alert per six hours.

To get a phone notification for new problems, talk to [@BotFather](https://t.me/BotFather) on Telegram and run `/newbot`, then copy the token it gives you. Send your new bot any message so it can find your chat. Then run `python telegram_setup.py` and follow the prompts; it will ask you to confirm it found the right chat before saving anything. Nothing is sent unless both `ANDY_TELEGRAM_TOKEN` and `ANDY_TELEGRAM_CHAT_ID` are set.

`trade_watch.py` reads those settings from the process environment or, on Windows, from the current user's registry, so an already-running watch picks up a value `telegram_setup.py` just saved without signing out and back in.

The same bot also sends one line for every new paper trade: opens arrive silently, closes with a sound and the profit or loss after fees and slippage. `ANDY_TRADE_NOTIFY` controls it: `all` (default), `closes` (close lines only) or `off`. More than 10 new trades in one pass are sent as a single summary line. Nothing is sent on the first pass of a fresh state file.
