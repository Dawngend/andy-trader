# Forex Stage 1 Audit of Crypto Assumptions

This report audits every module in `andy_trader/` for hardcoded crypto, 24/7, 1x-spot, and Polymarket assumptions before adding paper-only forex and gold (direction, volatility/spread forecasting, leveraged margin trading, and model-priced paper options).

---

## Module-by-Module Audit

### Core Storage, Collection, and Settlement

#### 1. `andy_trader/store.py`
1. **Functions/Constants**: `DEFAULT_DB_FILENAME`, `_HORIZON_DELTAS`, `FAST_HORIZONS`, `Candle`, `Prediction`, `initialize_database`, `record_observations`, `SETTLEMENT_REFETCH_BARS`, `DEFAULT_SETTLEMENT_REFETCH_BARS`, `SETTLEMENT_MAX_GRACE`, `settlement_fallback_grace`, `price_moments`, `close_price_at`, `settle_due_predictions`, `has_valid_corrected_settlement`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - `DEFAULT_DB_FILENAME = "crypto_observations.db"` and tables `crypto_observations` and `crypto_predictions` assume crypto-only series.
   - `Candle` stores only single `open`, `high`, `low`, `close`, `volume` with no `bid`, `ask`, or `spread`, and `close_price_at` returns a single `close` price.
   - `_HORIZON_DELTAS`, `close_price_at` (`tolerance_minutes=90`), `SETTLEMENT_MAX_GRACE` (`timedelta(hours=200)`), and `settle_due_predictions` assume continuous 24/7 wall-clock bars; a call whose grace or resolution spans a scheduled FX close stalls or triggers `"latest price before"` fallback instead of distinguishing scheduled closures from missing in-session bars.
   - `settle_due_predictions` scores only binary `outcome_up = 1 if price > reference_price else 0` from one close price, with no bid/ask fill side and no realized volatility or spread outcomes.
   - `Prediction` only accepts binary `probability_up` in `[0, 1]`.
4. **What forex needs**: Add bid/ask (or mid + spread) columns, pause `settlement_fallback_grace` across scheduled market closures, settle `resolves_at` targets (computed via `market_calendar.resolve_horizon`) on the first valid quote moment at or after `resolves_at`, and store continuous volatility/spread forecasts and outcomes.
5. **Size**: large

#### 2. `andy_trader/collector.py`
1. **Functions/Constants**: `DEFAULT_INSTRUMENTS`, `_KRAKEN_PAIRS`, `_COINGECKO_IDS`, `_BINANCE_SYMBOLS`, `_BYBIT_SYMBOLS`, `_TRADINGVIEW_SYMBOLS`, `_TRADINGVIEW_TIMEFRAMES`, `fetch_coinbase`, `fetch_kraken`, `fetch_coingecko`, `fetch_bybit`, `fetch_binance`, `fetch_tradingview`, `VENUES`, `DEFAULT_VENUES`, `collect`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - Hardcoded crypto symbol maps (`DEFAULT_INSTRUMENTS = ("BTC-USD", "ETH-USD")`, `_BYBIT_SYMBOLS`, `_BINANCE_SYMBOLS`, `_COINGECKO_IDS`, `_KRAKEN_PAIRS`, `_TRADINGVIEW_SYMBOLS` mapping to `BINANCE:*USDT`).
   - `fetch_bybit` and `fetch_binance` query USDT-quoted spot klines (`BTCUSDT`); `fetch_coingecko` hardcodes `vs_currency=usd`.
   - All fetchers construct single-close `Candle` objects with no bid/ask spread.
   - `collect` assumes 24/7 market hours and records any empty/unreachable weekend fetch as `degraded=True` instead of separating scheduled closures from in-session outages.
4. **What forex needs**: Registry-driven FX/gold venue adapters (where feed-specific swap, gold session, and pip/contract rules are verified once a paper feed is chosen) that collect bid/ask quotes and skip scheduled market closures while still flagging missing in-session bars as `degraded=True`.
5. **Size**: large

#### 3. `andy_trader/tradingview.py`
1. **Functions/Constants**: `SYMBOL_PATTERN`, `ALLOWED_TIMEFRAMES`, `_validate_bar`, `collect_snapshot`, `build_parser`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - Default `symbol="BINANCE:BTCUSDT"` in `collect_snapshot` and `build_parser`.
   - `_validate_bar` validates only single `open/high/low/close/volume` (rejects missing `volume`, though `volume == 0` is permitted).
4. **What forex needs**: Parameterize default symbols for FX/gold feeds (e.g. `OANDA:EURUSD`, `OANDA:XAUUSD`) and pass through session/currency metadata from the bridge.
5. **Size**: small

#### 4. `andy_trader/_tradingview_bridge.js`
1. **Functions/Constants**: `chart.onUpdate`, `chart.setMarket`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - Returns only single-price OHLCV `chart.periods` (no bid/ask spread) and omits `chart.infos.timezone`, `session`, and `pricescale` needed for forex sessions and pip scales.
4. **What forex needs**: Expose `chart.infos` timezone/session/pip-scale fields in the JSON `market` object alongside OHLCV bars.
5. **Size**: small

#### 5. `andy_trader/__init__.py`
1. **Functions/Constants**: Module docstring, `__version__`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Docstring describes the package as a "calibrated-forecast harness for crypto directional prediction."
4. **What forex needs**: Nothing functional; optional wording update later.
5. **Size**: small

#### 6. `andy_trader/env.py`
1. **Functions/Constants**: `REPO_ROOT`, `load_env_file`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: `load_env_file` hardcodes a skip-list of Bybit and Polymarket credential keys (`BYBIT_API_KEY`, `BYBIT_API_SECRET`, `POLYMARKET_PRIVATE_KEY`, etc.).
4. **What forex needs**: Nothing for paper-only forex; extend the skip-list only if live broker credentials are ever added.
5. **Size**: small

---

### Forecasting, Features, Training, Calibration, and Backtesting

#### 7. `andy_trader/calibration.py`
1. **Functions/Constants**: `DEFAULT_BINS`, `CalibrationReport`, `brier_score`, `evaluate`, `format_report`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: None; `evaluate` scores generic binary `[0, 1]` probabilities against `{0, 1}` outcomes. (It does not handle continuous volatility/spread error metrics, which belong in a companion regression scorer.)
4. **What forex needs**: Keep as-is for directional binary calls; add a separate continuous-forecast evaluation helper for volatility and spread models.
5. **Size**: small

#### 8. `andy_trader/baselines.py`
1. **Functions/Constants**: `MAX_CONFIDENCE`, `MIN_CONFIDENCE`, `PredictionContext`, `Predictor`, `base_rate`, `momentum`, `make_ema_crossover`, `default_baselines`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `momentum` saturates at `change / 0.01` (1% single-bar move) and `make_ema_crossover` saturates at `spread / 0.02` (2% EMA spread), which are crypto-sized moves (~10x wider than typical 1h FX moves).
   - `base_rate` counts `current > previous` across consecutive rows without applying the market-calendar horizon rule across scheduled closures.
4. **What forex needs**: Scale `momentum` and `make_ema_crossover` saturation thresholds by recent realized volatility or instrument class, and apply the same calendar horizon rule as `predict.py` / `backtest.py` in `base_rate`.
5. **Size**: small

#### 9. `andy_trader/predict.py`
1. **Functions/Constants**: `DEFAULT_HISTORY_BARS`, `DEFAULT_MAX_DATA_AGE_MINUTES`, `load_closes`, `predict_once`, `score_all`, `main`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `load_closes` filters `venue != 'coingecko'` and returns single `close` prices without bid/ask or FX-venue priority.
   - `predict_once` enforces wall-clock `DEFAULT_MAX_DATA_AGE_MINUTES = 90.0` and sets `resolves_at = now + horizon_delta(horizon)`, which blocks predictions at Sunday open using wall-clock age and schedules resolutions inside weekend closes.
   - `main` defaults to `CRYPTO_INSTRUMENTS = ("BTC-USD", "ETH-USD")` and `CRYPTO_HORIZONS = ("1h", "4h")`.
   - `score_all` delegates overlap thinning to `paper_gate.independent_calls` per `(instrument, horizon)` and sums those per-pair counts into `independent_counts[predictor]` while pooling all instruments into one `CalibrationReport`.
4. **What forex needs**: Apply the unified market-calendar horizon rule in `predict_once`, require an open session with a fresh current-session bid/ask quote (abstaining at reopen until a new quote arrives), apply bounded currency-time weighting in `score_all`, and allow scoring/predicting volatility and spread tracks.
5. **Size**: medium

#### 10. `andy_trader/features.py`
1. **Functions/Constants**: `SIGNAL_MAX_AGE`, `MULTIMODAL_FEATURE_NAMES`, `load_signals_for_series`, `as_of_signal_lookup`, `engineer_multimodal_features`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - `MULTIMODAL_FEATURE_NAMES` and `engineer_multimodal_features` hardcode crypto perp and sentiment features (`FUNDING_RATE`, `LONG_RATIO`, `OPEN_INTEREST`, `FEAR_GREED`) with crypto clamps (`[-0.01, 0.01]`) and wall-clock `SIGNAL_MAX_AGE` (`2h`, `12h`, `36h`).
   - Computes `return_1`, `return_3`, `return_6`, and `return_volatility` across adjacent `history` rows assuming 24/7 continuity without session/gap flags, spread width, or news proximity.
4. **What forex needs**: Replace crypto perp features with forex/gold features (bid-ask spread, NY session/day-of-week, carry/swap, news-window proximity, cross-pair/DXY context) and guard return lookbacks across scheduled closures.
5. **Size**: large

#### 11. `andy_trader/model.py`
1. **Functions/Constants**: `DEFAULT_LOOKBACK`, `FEATURE_NAMES`, `engineer_features`, `TorchPredictor`, `record_live_prediction`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `TorchPredictor.fit` builds binary next-bar targets `closes[row.close_index + 1] > closes[row.close_index]` from single closes assuming contiguous 24/7 bars.
   - `record_live_prediction` computes `resolves_at = now + horizon_delta(horizon)` in wall-clock time without checking market closures.
4. **What forex needs**: Apply the shared calendar horizon rule to both `TorchPredictor.fit` targets and `record_live_prediction` (`skip` vs post-reopen `add_trading_time`), and support regression heads for volatility/spread forecasting.
5. **Size**: medium

#### 12. `andy_trader/training.py`
1. **Functions/Constants**: `DEFAULT_TRAIN_BARS`, `DEFAULT_HOLDOUT_BARS`, `DEFAULT_RETRAIN_INTERVAL_BARS`, `MultimodalTorchPredictor`, `should_retrain`, `run_retrain_window`, `load_promoted_model`, `predict_with_promoted_model`, `check_live_performance_and_demote`, `run_walk_forward_retraining`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `DEFAULT_TRAIN_BARS = 168` ("7 days of 1h bars") and `DEFAULT_HOLDOUT_BARS = 24` ("24 hours holdout") assume 168 trading hours/week (forex has ~120).
   - `run_retrain_window` and `run_walk_forward_retraining` index settle prices via `total_history[k + step]` (`_step_bars`), which crosses weekend gaps silently.
   - `predict_with_promoted_model` computes wall-clock `resolves_at = now + horizon_delta(horizon)` without checking market closures and forces binary `probability_up`.
   - `MultimodalTorchPredictor` is coupled to crypto `MULTIMODAL_FEATURE_NAMES`.
4. **What forex needs**: Apply the shared calendar horizon rule to `run_retrain_window`, `run_walk_forward_retraining`, and `predict_with_promoted_model` (timestamp-resolved targets instead of `k + step`), tune bar counts for ~120h FX weeks, and allow non-directional volatility/spread model training.
5. **Size**: medium

#### 13. `andy_trader/promotion.py`
1. **Functions/Constants**: `DEFAULT_MINIMUM_HOLDOUT_BARS`, `PromotionDecision`, `evaluate_promotion_gate`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `DEFAULT_MINIMUM_HOLDOUT_BARS = 24` assumes 24h continuous bars.
   - `evaluate_promotion_gate` only checks binary `CalibrationReport` (`brier_skill_score` and `brier` vs `baseline:base_rate`).
4. **What forex needs**: Add a promotion path for continuous volatility and spread forecasts (e.g., holdout QLIKE/RMSE vs persistence/EWMA baseline) alongside the binary gate.
5. **Size**: small

#### 14. `andy_trader/registry.py`
1. **Functions/Constants**: `ModelRegistryEntry`, `initialize_registry`, `initialize_demotions`, `record_registry_entry`, `record_demotion`, `fetch_latest_promoted_model`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `model_registry` and `model_demotions` schemas hardcode Brier-specific columns (`holdout_brier`, `holdout_brier_reference`, `holdout_brier_skill`, `base_rate_brier_skill`, `live_skill`) with no `track` or `metric_name` column.
4. **What forex needs**: Add `track` (`direction`, `volatility`, `spread`) and generic holdout/baseline score columns so non-directional models can be promoted and demoted.
5. **Size**: small

#### 15. `andy_trader/backtest.py`
1. **Functions/Constants**: `_step_bars`, `run_backtest`, `main`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - `run_backtest` sets `settle_price = closes[current_index + step]` using contiguous bar indexing across weekend closes and holidays.
   - `cost = 2.0 * (fee_bps + slippage_bps) / 10_000.0` (`fee_bps=10.0`, `slippage_bps=5.0`) models symmetric crypto spot fees instead of bid/ask spread fills and overnight rollover swaps.
   - Treats single `close` as both entry and exit fill price (`asset_return = (settle_price - reference_price) / reference_price`).
   - Compounds equity at 1x (`gross_equity *= 1.0 + direction * asset_return`) with no leverage, margin, stop/target/liquidation checks, or gap risk.
4. **What forex needs**: Simulate bid/ask fills, follow the shared calendar horizon rule (`skip` intraday pre-close or timestamp-resolved post-reopen targets with gap risk), accrue NY 17:00 rollover swaps (triple-swap day/convention venue-dependent, unclear until feed chosen), and model leveraged margin/stop/liquidation equity curves.
5. **Size**: large

#### 16. `andy_trader/economics.py`
1. **Functions/Constants**: `DEFAULT_ROUND_TRIP_BPS`, `MINIMUM_BARS`, `HorizonEconomics`, `average_absolute_move_bps`, `evaluate_horizon`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `DEFAULT_ROUND_TRIP_BPS = 30.0` assumes 10 bps fee + 5 bps slippage per leg on retail crypto spot.
   - `average_absolute_move_bps` computes bar-to-bar moves across every consecutive `crypto_observations` row, mixing 48h weekend gaps into 1h/4h move averages.
4. **What forex needs**: Compute round-trip cost from instrument bid/ask spread (plus expected swap for multi-day horizons) and filter intervals using the exact same market-calendar horizon rule as prediction/backtesting.
5. **Size**: small

#### 17. `andy_trader/analysis.py`
1. **Functions/Constants**: `DEFAULT_ROUND_TRIP`, `MINIMUM_BARS`, `VolatilityProfile`, `returns`, `profile_closes`, `profile_instruments`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `DEFAULT_ROUND_TRIP = 0.0030` (30 bps crypto spot fee + slippage).
   - `returns` computes consecutive close-to-close returns from `load_closes` without applying calendar-closure filtering.
4. **What forex needs**: Pass per-instrument spread costs into `profile_instruments` and exclude cross-closure intervals consistently with the calendar horizon rule.
5. **Size**: small

---

### Portfolio, Sizing, Risk, Gates, and Execution

#### 18. `andy_trader/portfolio.py`
1. **Functions/Constants**: `DEFAULT_STARTING_CASH`, `DEFAULT_STOP_PCT`, `DEFAULT_TARGET_PCT`, `_bracket_prices`, `DEFAULT_LEVERAGE`, `LIQUIDATION_MARGIN_FRACTION`, `MAX_LEVERAGE`, `liquidation_price`, `DEFAULT_FEE_BPS`, `DEFAULT_SLIPPAGE_BPS`, `DEFAULT_LONG_THRESHOLD`, `DEFAULT_FLAT_THRESHOLD`, `PortfolioState`, `initialize_portfolio`, `execute_paper_trade`, `check_bracket`, `mark_to_market`, `run_paper_cycle`, `paper_trade_once`, `portfolio_summary`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - Mid/close treated as fill price: `execute_paper_trade` and `paper_trade_once` execute longs and shorts at the single `latest_price` from `load_closes` with `DEFAULT_FEE_BPS = 10.0` and `DEFAULT_SLIPPAGE_BPS = 5.0`, no bid/ask spread, and no overnight swap accrual.
   - `MAX_LEVERAGE = 10.0` in `_validate_leverage` blocks the planned 10x–100x forex leverage.
   - `_bracket_prices` hardcodes percentage distances (`DEFAULT_STOP_PCT = 2.0`, `DEFAULT_TARGET_PCT = 4.0`) and fails if `stop_pct >= 90 / leverage`, which triggers whenever `leverage >= 45x` (`1.8%` at 50x, `0.9%` at 100x).
   - Spot-style cash accounting (`cash - notional` for longs, `cash + proceeds` for shorts) instead of margin accounting (`used_margin`, `free_margin`, `margin_level`, unrealized P&L, and stop-out liquidation).
   - `check_bracket` evaluates stops/targets on single `high`/`low` without bid/ask spread (shorts stop out on ask, not mid/bid).
   - `run_paper_cycle` computes 7-day vol using `timedelta(days=7)` assuming 24/7 bars; `paper_trade_once` rejects `data_age_minutes > 90.0` across weekend closes; `portfolio_summary` assumes one shared account currency.
4. **What forex needs**: Margin-account accounting supporting 10x–100x leverage and margin stop-out, bid/ask fills and bracket checks, daily NY 17:00 swap accrual, pip/ATR brackets, quote-to-account currency conversion, and open-session current-session bid/ask quote validity checks.
5. **Size**: large

#### 19. `andy_trader/sizing.py`
1. **Functions/Constants**: `realized_volatility`, `size_fraction`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - `realized_volatility` takes `closes[-24:]` assuming 24 continuous hourly bars per day.
   - `size_fraction` reads `CRYPTO_TARGET_VOL` (default `0.01`) and clamps `min(cap, max(floor, target_vol / volatility))` with `cap = 1.0`, outputting a 1x cash fraction with no pip size, pip value, contract size, lot rounding, stop distance, or account-currency conversion.
4. **What forex needs**: Compute lot/unit size from risk budget, stop distance in pips, pip value in account currency, contract/lot step rules, and leverage margin bounds.
5. **Size**: medium

#### 20. `andy_trader/risk.py`
1. **Functions/Constants**: `DEFAULT_MAX_DAILY_LOSS_PCT`, `DEFAULT_MAX_DRAWDOWN_PCT`, `DEFAULT_MAX_TOTAL_LOSS_PCT`, `DEFAULT_MAX_TRADES_PER_HOUR`, `RiskLimits`, `RiskDecision`, `initialize_risk`, `_day_start_iso`, `check_and_enforce`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `_day_start_iso` resets daily loss at `00:00 UTC` instead of forex rollover (`17:00 America/New_York`).
   - `check_and_enforce` tracks risk strictly per `(predictor, instrument)` with no portfolio-wide net currency exposure cap (e.g. shared USD exposure), no aggregate margin-level check, and no scheduled news-event blackout hook.
4. **What forex needs**: Parameterize daily reset to NY 17:00 rollover, and add news-blackout and aggregate currency-exposure / margin guards in `check_and_enforce`.
5. **Size**: medium

#### 21. `andy_trader/order_check.py`
1. **Functions/Constants**: `risk_score`, `check_order`, `recent_stopouts`, `catch_report`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `risk_score` scales `data_age_minutes / 60` and `24h / 7d` volatility ratio without excluding weekend closures.
   - `recent_stopouts` filters `reason = 'bracket stop'` exactly, missing `'liquidated'` or prefixed reasons.
   - Ignores bid-ask spread spikes and upcoming news events.
4. **What forex needs**: Include spread-widening and news-proximity terms in `risk_score`, require a fresh current-session quote before opening trades, and match all stop/liquidation exit reasons.
5. **Size**: small

#### 22. `andy_trader/paper_gate.py`
1. **Functions/Constants**: `MINIMUM_SETTLED_CALLS`, `DEFAULT_RECENT_WINDOW`, `_observation_interval_for`, `independent_calls`, `evaluate_paper_eligibility`, `_judge`, `final_check`, `_propose`.
2. **Verdict**: `rewrite`
3. **Crypto assumptions**:
   - `independent_calls` removes time-overlapping calls within one `(predictor, instrument, horizon)` group, and `evaluate_paper_eligibility` / `_judge` checks `MINIMUM_SETTLED_CALLS = 200` per pair. However, `final_check` sums `v.sample_size` across all pairs (`independent = sum(v.sample_size for v in verdicts)`) and `_propose` ranks and selects `wanted` per-pair slots (`ranked[:wanted]`) without grouping pairs that share USD/EUR/JPY legs.
   - `_judge` checks `evaluate_horizon(..., round_trip_bps=DEFAULT_ROUND_TRIP_BPS)` (`30.0` bps crypto spot fees) and ignores forex spread, swap, and non-1:1 stop/target payoffs.
   - Only gates directional binary `crypto_predictions`; has no gate for volatility or spread forecasts.
4. **What forex needs**: Keep per-pair gating while adding bounded currency-time bucketing/weighting in `final_check`, `_propose`, and cross-pair deployment checks, use per-instrument spread+swap break-even economics, and add gating for the volatility/spread forecast track.
5. **Size**: large

#### 23. `andy_trader/survival.py`
1. **Functions/Constants**: `DEFAULT_RUIN_FRACTION`, `DEFAULT_STARTING_BANKROLL`, `DEFAULT_GRACE_TRADES`, `ResolvedTrade`, `run_survival`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `run_survival` charges flat `cost = 2.0 * (fee_bps + slippage_bps) / 10_000.0` (10/5 bps) on 1x `stake_fraction = 0.10` using single `reference_price`/`settle_price`, ignoring leverage, spread, and swap.
4. **What forex needs**: Parameterize spread, swap, and leverage in `ResolvedTrade`/`run_survival` so survival stress-tests reflect leveraged FX returns.
5. **Size**: small

#### 24. `andy_trader/scaling_replay.py`
1. **Functions/Constants**: `load_calls`, `replay`, `compare`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `load_calls` queries 1h `crypto_observations` with `created_at - timedelta(hours=1)` assuming 24/7 bars, and `replay` applies `DEFAULT_FEE_BPS + DEFAULT_SLIPPAGE_BPS` at 1x leverage (`min(1.0, call.fraction * multiplier)`).
4. **What forex needs**: Parameterize spread/swap cost, leverage, and calendar-aware lookback in `load_calls`.
5. **Size**: small

#### 25. `andy_trader/order_intent.py`
1. **Functions/Constants**: `DEFAULT_EXPIRY_SECONDS`, `DEFAULT_INTENT_LEVERAGE`, `OrderIntent`, `new_intent`, `initialize_order_intents`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `DEFAULT_INTENT_LEVERAGE = 10.0` is tied to `bybit_sender.LEVERAGE` and `dry_run_executor.REQUIRED_LEVERAGE`.
   - `size` has no unit/lot semantics (`lots` vs base units vs quote notional) and no `asset_class` field.
4. **What forex needs**: Allow instrument-configured leverage (10x–100x for paper FX) and explicit lot/unit metadata on `OrderIntent`.
5. **Size**: small

#### 26. `andy_trader/dry_run_executor.py`
1. **Functions/Constants**: `REQUIRED_LEVERAGE`, `DEFAULT_MAX_SIZE_PER_COIN`, `DEFAULT_MAX_TRADES_PER_HOUR`, `latest_price`, `evaluate_intent`, `run_dry_run`, `main`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - Hardcodes `REQUIRED_LEVERAGE = 10.0`, `DEFAULT_MAX_SIZE_PER_COIN = 500.0`, single-close `latest_price(..., interval="1h")`, and imports `bybit_sender.send_live` directly in `main`.
4. **What forex needs**: Check market-open state, read bid/ask prices, validate leverage/size against instrument registry limits, and route dry-run forex intents without `bybit_sender`.
5. **Size**: medium

#### 27. `andy_trader/bybit_sender.py`
1. **Functions/Constants**: `LEVERAGE`, `MAX_MARGIN_USDT`, `MAX_DAILY_RISK_USDT`, `_BYBIT_SYMBOLS`, `send_live`, `_send_locked`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Hardcoded to Bybit V5 `LinearPerpetual` `USDT` contracts (`LEVERAGE = 10`, `MAX_MARGIN_USDT = 16`, `_BYBIT_SYMBOLS`).
4. **What forex needs**: Leave untouched for Bybit crypto; forex is paper-only in this build.
5. **Size**: small

#### 28. `andy_trader/live_readiness.py`
1. **Functions/Constants**: `GEOBLOCK_URL`, `MIN_OBSERVATION_DAYS`, `MIN_CONFIRMED_SETTLED_TRADES`, `evaluate_live_readiness`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Hardcoded to Polymarket `GEOBLOCK_URL` and `complete_set_*` tables.
4. **What forex needs**: Leave untouched; not used for paper forex.
5. **Size**: small

---

### Signals, LLM Pipeline, Books, and Reporting

#### 29. `andy_trader/signals.py`
1. **Functions/Constants**: `FEAR_GREED`, `FUNDING_RATE`, `OPEN_INTEREST`, `LONG_RATIO`, `KNOWN_SIGNALS`, `_BYBIT_SYMBOLS`, `initialize_signals`, `collect_signals`, `latest_signal`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `KNOWN_SIGNALS` is closed to crypto sentiment/perp metrics (`fear_greed`, `funding_rate`, `open_interest`, `long_ratio`).
   - `collect_signals` calls `api.alternative.me` and Bybit linear perp endpoints via `_BYBIT_SYMBOLS`.
4. **What forex needs**: Add forex/gold signal types (spread, overnight swap rates, macro news events, positioning/COT) to `KNOWN_SIGNALS` and add non-Bybit signal collectors.
5. **Size**: medium

#### 30. `andy_trader/signal_predictors.py`
1. **Functions/Constants**: `_MAX_AGE`, `SignalPredictor`, `crowd_contrarian`, `funding_contrarian`, `fear_greed_contrarian`, `crowd_momentum`, `default_signal_predictors`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `_MAX_AGE` permits only `LONG_RATIO`, `FUNDING_RATE`, `FEAR_GREED` with fixed wall-clock expiries (`2h`, `12h`, `36h`) that stale out over weekends.
4. **What forex needs**: Register forex signal predictors and make `_MAX_AGE` market-calendar-aware.
5. **Size**: small

#### 31. `andy_trader/funding_gap.py`
1. **Functions/Constants**: `INSTRUMENTS`, `HOURS_PER_YEAR`, `instrument_to_symbols`, `run_once`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Hardcoded to crypto perp funding rates across Binance, Bybit, and OKX (`USDT` swaps, `HOURS_PER_YEAR = 8760.0`).
4. **What forex needs**: Leave untouched as crypto perp research.
5. **Size**: small

#### 32. `andy_trader/dashboard.py`
1. **Functions/Constants**: `_scheduled_series`, `_collector_health`, `_settlement_quality`, `_latest_prices`, `_scoreboard`, `_portfolios`, `build_dashboard_state`, `_PAGE`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `_scheduled_series` imports `DEFAULT_INSTRUMENTS`/`DEFAULT_INTERVALS` from root modules `run_cycle.py` (`from run_cycle import ...`) and `run_fast.py` (`from run_fast import ...`).
   - `_collector_health` flags `stale`/`data_stale` after `20m` + interval wall-clock time, turning red every weekend on forex/gold.
   - `_portfolios` and `_PAGE` JS format all prices/balances with `"$"`, show 6-decimal `position_qty`, label `"Best Coin"`/`"Worst Coin"`, and omit bid/ask spread, swap, margin level, vol/spread forecasts, and paper options.
4. **What forex needs**: Respect market-closed hours in `_collector_health`, decouple forex series from `run_fast`, display currency/pip/lot/margin formatting, and add sections for volatility/spread forecasts and paper options.
5. **Size**: medium

#### 33. `andy_trader/llm_agent.py`
1. **Functions/Constants**: `_ordered_prices`, `_signal`, `_recent_results`, `render_context`, `_messages`, `LlmPredictor`, `build_predictors`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `render_context` indexes `closes[-25]` and `1m` bars at `latest - timedelta(minutes=m)` assuming 24/7 continuity, and appends `FUNDING_RATE`, `LONG_RATIO`, `FEAR_GREED` sections.
   - `_messages` asks only for hourly `p_up` close-to-close probability with no spread, session, or news awareness.
   - `_load_batch` uses wall-clock `LLM_MIN_MINUTES` and runs regardless of market closure.
4. **What forex needs**: Skip calls when the market is closed and inject spread, session, carry/swap, and news-calendar context instead of crypto perp sections for forex/gold pairs.
5. **Size**: medium

#### 34. `andy_trader/llm_ledger.py`
1. **Functions/Constants**: `initialize_ledger`, `record_decision`, `latest_decision`, `fetch_decisions`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Stores `p_up REAL` only, with no `horizon` or `track` column (sufficient if LLM stays directional).
4. **What forex needs**: Keep as-is for directional LLM calls; add `track`/`horizon` columns only if LLM emits volatility or spread forecasts.
5. **Size**: small

#### 35. `andy_trader/ablation.py`
1. **Functions/Constants**: `SECTION`, `run_ablation`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: None; parses generic `## SECTION:` blocks from `llm_decisions`.
4. **What forex needs**: Works unchanged on forex LLM context sections.
5. **Size**: small

#### 36. `andy_trader/replay.py`
1. **Functions/Constants**: `_reference_price`, `_outcome`, `replay`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**: `_outcome` hardcodes `end = start + timedelta(hours=1)` in wall-clock time and settles via single close in `close_price_at`.
4. **What forex needs**: Use the shared calendar horizon rule (`add_trading_time` / skip-if-closed) in `_outcome` instead of fixed wall-clock `timedelta(hours=1)`.
5. **Size**: small

#### 37. `andy_trader/rank_bias.py`
1. **Functions/Constants**: `selection_by_rank`, `boundary_ratio`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: None; reads `llm_decisions` `list_arm`/`list_position`.
4. **What forex needs**: Works unchanged.
5. **Size**: small

#### 38. `andy_trader/probe_book.py`
1. **Functions/Constants**: `PROBE_BOOK`, `PROBE_X10_BOOK`, `PROBE_X10_LEVERAGE`, `STARTING_CASH_PHP`, `DEFAULT_MIN_HOLD_MINUTES`, `probe_trade_once`, `probe_x10_trade_once`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**: Hardcodes `STARTING_CASH_PHP = 1_000.0`, `PROBE_X10_LEVERAGE = 10.0`, and `interval="1h", horizon="1h"` for crypto probe books.
4. **What forex needs**: Parameterize leverage (e.g. 20x–100x forex probe), stake currency, and forex horizon/hold settings.
5. **Size**: small

#### 39. `andy_trader/fast_momentum.py`
1. **Functions/Constants**: `ROUND_MINUTES`, `DECISION_MINUTE`, `DEFAULT_BAND_EDGES_BPS`, `kelly_fraction`, `build_rounds`, `settle_fast_predictions`, `predict_round_once`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Built specifically for Polymarket 5-minute binary crypto rounds (`0 < price < 1`, `DEFAULT_BAND_EDGES_BPS`, `FAST_HORIZONS`, default `$0.9266` binary contract).
4. **What forex needs**: Leave untouched for Polymarket 5m rounds.
5. **Size**: small

#### 40. `andy_trader/trend_book.py`
1. **Functions/Constants**: `TREND_BOOK`, `ACCOUNT_BOOK`, `LEVERAGE`, `LOOKBACK_DAYS`, `STALE_PRICE_SECONDS`, `INSTRUMENTS`, `_completed_daily_closes`, `run_once`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - Hardcodes `INSTRUMENTS` to 8 crypto pairs (`BTC-USD`..`LINK-USD`) and `LEVERAGE = 1.0`.
   - `_completed_daily_closes` filters strictly `venue = 'bybit' AND interval = '1d'` with UTC midnight day boundary; `run_once` marks to market strictly from `venue = 'binance' AND interval = '1m'` with `STALE_PRICE_SECONDS = 150`.
4. **What forex needs**: Drive instrument list from the registry, align daily closes to NY 17:00 FX daily bars, and skip closed-market stale checks.
5. **Size**: medium

#### 41. `andy_trader/total_pnl.py`
1. **Functions/Constants**: `POLYMARKET_BOOKS`, `REPORT_BUDGET`, `collect_crypto_portfolios`, `collect_all_groups`, `format_report`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `collect_crypto_portfolios` sums all `paper_portfolio_state` rows together under `"$"` (`format_money`), mixing PHP-funded probe books with USD books and lacking separate forex/gold/options groupings.
4. **What forex needs**: Separate or currency-normalize verified forex, gold, options, and crypto books (excluding `account_currency IS NULL` unverified rows from normalized totals) when rolling up `collect_all_groups`.
5. **Size**: small

#### 42. `andy_trader/strategy_manager.py`
1. **Functions/Constants**: `SOURCES`, `read_positions`, `sample_pnls`, `evaluate_strategy`, `run_strategy_manager_pass`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `SOURCES` hardcodes Polymarket tables (`bond_book_positions`, `price_target_book_positions`, `copy_book_positions`) and `sample_pnls` clusters only by Polymarket `condition_id`.
4. **What forex needs**: Parameterize `SOURCES` and correlation-cluster keys if forex paper strategies are managed through this lifecycle.
5. **Size**: medium

#### 43. `andy_trader/strategy_board.py`
1. **Functions/Constants**: `HEADER`, `VERDICT_THRESHOLD`, `_strategy_stats`, `format_board`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**: Hardcodes Polymarket tables (`bond_book_positions`, `price_target_book_positions`, `copy_book_positions`) and binary contract columns (`fill_price` in `[0,1]`, `win`).
4. **What forex needs**: Parameterize source tables and metrics if forex books are displayed on the weekly board.
5. **Size**: small

#### 44. `andy_trader/loss_review.py`
1. **Functions/Constants**: `TABLES`, `read_positions`, `row_tags`, `build_report`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**: Hardcodes Polymarket `TABLES` (`bond_book_positions`, `price_target_book_positions`), `strategy_slice`, `entry_band`, `ends_at`, and UTC `open_hour` buckets.
4. **What forex needs**: Add forex position table/tag support (`session`, `shared_currency`, `news_window`) if used to audit forex losses.
5. **Size**: medium

#### 45. `andy_trader/loss_rules.py`
1. **Functions/Constants**: `DEFAULT_RULES_PATH`, `ALLOWED_RULE_TAGS`, `learn_rules`, `load_rules`, `blocking_rule`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**: Imports `bond_book.PAUSED_SLICES` / `loss_review.row_tags` and restricts `ALLOWED_RULE_TAGS` to Polymarket tags (`slice`, `entry_band`, `asset`, `time_to_end`, `open_hour`, `same_end_count`).
4. **What forex needs**: Parameterize allowed tags and remove the `bond_book` dependency if learning forex skip rules.
5. **Size**: small

---

### Polymarket-Specific Modules (Out of Scope for Forex; Keep Isolated)

#### 46. `andy_trader/complete_set.py`
1. **Functions/Constants**: `SUPPORTED_CRYPTO_ASSETS`, `CRYPTO_TAKER_FEE_RATE`, `walk_ask_book`, `collect_current_rounds`, `open_paper_trade`, `settle_due_paper_trades`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Polymarket 5-minute crypto Up/Down order-book arbitrage (`("btc", "eth", "sol", "xrp")`, `CRYPTO_TAKER_FEE_RATE = 0.07`, Gamma/CLOB APIs).
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 47. `andy_trader/cheap_ask_book.py`
1. **Functions/Constants**: `MAX_ASK`, `round_id_from_round_start`, `run_once`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Hardcoded to `fast:continuation` on `BTC-USD` and `btc-updown-5m-*` Polymarket rounds.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 48. `andy_trader/bond_book.py`
1. **Functions/Constants**: `CRYPTO_TAG_ID`, `SLICES`, `consider_side`, `settle_positions`, `run_once`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Hardcodes Polymarket `CRYPTO_TAG_ID = 21`, `CRYPTO_TAKER_FEE_RATE`, and Gamma/CLOB binary markets.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 49. `andy_trader/price_target_book.py`
1. **Functions/Constants**: `POSITIONS_TABLE`, `eligible_market`, `run_once`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Polymarket crypto `CRYPTO_TAG_ID = 21` price-target NO buyer via `bond_book`.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 50. `andy_trader/copy_book.py`
1. **Functions/Constants**: `WALLETS`, `PAUSED_WALLETS`, `copy_wallet_trades`, `run_once`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Copies Polygon/Polymarket wallets using Gamma/CLOB APIs and `CRYPTO_TAKER_FEE_RATE`.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 51. `andy_trader/acct500_copy.py`
1. **Functions/Constants**: `ACCOUNT_NAME`, `EQUITY_TABLE`, `eligible_positions`, `build_account`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Read-only $500 replay of `copy_book_positions` using Polymarket CLOB bids.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 52. `andy_trader/wallet_scout.py`
1. **Functions/Constants**: `API`, `PublicReader`, `profile_account`, `run_scout`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Polymarket Data API `v2/leaderboard` and `v2/activity` wallet profiler.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 53. `andy_trader/weather.py`
1. **Functions/Constants**: `CITIES`, `METAR_URL`, `run_once`, `evaluate`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: METAR daily-high temperature bucket paper trader on Polymarket CLOB/Gamma.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 54. `andy_trader/pm_ai_gate.py`
1. **Functions/Constants**: `BOOKS`, `get_candidates`, `run_pass`, `generate_report`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: LLM approval gate hardcoded to Polymarket `bond_book` and `price_target_book`.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 55. `andy_trader/pm_live_runner.py`
1. **Functions/Constants**: `BOOKS`, `read_candidate_positions`, `run_pass`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Forwards Polymarket `bond_book`/`price_target_book` positions to `polymarket_sender`.
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

#### 56. `andy_trader/polymarket_sender.py`
1. **Functions/Constants**: `HOST`, `GEOBLOCK`, `RESTRICTED_PLACES`, `send_buy`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**: Authenticated FOK order sender for Polymarket CLOB (`chain_id=137`).
4. **What forex needs**: Leave untouched; Polymarket-only.
5. **Size**: small

---

### Root Runners (Imported by `andy_trader/dashboard.py`)

#### 57. `run_cycle.py`
1. **Functions/Constants**: `DEFAULT_INSTRUMENTS`, `DEFAULT_INTERVALS`, `DEFAULT_HORIZONS`, `SCHEDULED_VENUES`, `DEFAULT_VENUE_STALE_HOURS`, `DEFAULT_VENUE_PROBE_INTERVAL_MINUTES`, `_venues_with_probe_backoff`, `_bybit_host_unreachable`, `main`.
2. **Verdict**: `parameterize`
3. **Crypto assumptions**:
   - `DEFAULT_INSTRUMENTS` (8 crypto pairs), `DEFAULT_INTERVALS = ("1h", "4h", "1d")`, `DEFAULT_HORIZONS = ("1h", "4h", "1d")`, and `SCHEDULED_VENUES = ("tradingview", "bybit")` with unconditional fallback to `venues=("coingecko",)` on `intervals[0]`.
   - `_venues_with_probe_backoff` measures wall-clock `DEFAULT_VENUE_STALE_HOURS = 24.0` and `DEFAULT_VENUE_PROBE_INTERVAL_MINUTES = 60.0` against `crypto_observations.last_seen_at`, so a 48h weekend market closure backs off FX venues as if they failed.
   - `main` runs `collect`, `collect_signals`, `predict_once`, `settle_due_predictions`, `check_live_performance_and_demote`, `predict_with_promoted_model`, and `paper_trade_once` on `CRYPTO_MAX_DATA_AGE_MINUTES`, `CRYPTO_PAPER_TRADE_PAIRS`, `CRYPTO_RETRAIN_INSTRUMENTS`, and `CRYPTO_FAST_INSTRUMENTS` without checking market-open hours or dispatching non-directional volatility/spread tracks.
4. **What forex needs**: Load active instruments/venues from the registry, skip closed markets in collection and backoff checks, wire calendar-aware prediction/settlement/retrain/paper-trade calls, and dispatch the volatility/spread and options loops.
5. **Size**: medium

#### 58. `run_fast.py`
1. **Functions/Constants**: `DEFAULT_INSTRUMENTS`, `FAST_VENUE`, `FAST_HORIZON`, `MAX_PREDICTION_AGE_MINUTES`, `MAX_DATA_AGE_MINUTES`, `main`.
2. **Verdict**: `unchanged`
3. **Crypto assumptions**:
   - Hardcoded 1-minute Polymarket continuation runner: `DEFAULT_INSTRUMENTS = ("BTC-USD",)`, `FAST_VENUE = "binance"`, `FAST_HORIZON = "2m"`, `MAX_PREDICTION_AGE_MINUTES = 2.5`, `MAX_DATA_AGE_MINUTES = 2.5`, calling `fast_momentum` (`build_rounds`, `fit_continuation_curve`, `predict_round_once`, `settle_fast_predictions`) and `paper_trade_once`.
4. **What forex needs**: Leave untouched for 1m/2m crypto Polymarket continuation; keep `dashboard._scheduled_series` from treating `run_fast` defaults as forex requirements (if 1m FX spread/vol collection is added later, use a separate calendar-aware runner or parameterize `FAST_VENUE` and market hours).
5. **Size**: small

---

## Reuse Map

Reconciled across all 56 files in `andy_trader/` plus the 2 root runner modules imported by `andy_trader/dashboard.py` (58 total):

- **Unchanged (22 — 21 in `andy_trader/` + 1 root runner)**: `__init__.py`, `env.py`, `calibration.py`, `ablation.py`, `rank_bias.py`, `llm_ledger.py`, `bybit_sender.py`, `live_readiness.py`, `funding_gap.py`, `fast_momentum.py`, `complete_set.py`, `cheap_ask_book.py`, `bond_book.py`, `price_target_book.py`, `copy_book.py`, `acct500_copy.py`, `wallet_scout.py`, `weather.py`, `pm_ai_gate.py`, `pm_live_runner.py`, `polymarket_sender.py`, and root `run_fast.py`.
- **Parameterize (29 — 28 in `andy_trader/` + 1 root runner)**: `tradingview.py`, `_tradingview_bridge.js`, `baselines.py`, `predict.py`, `model.py`, `training.py`, `promotion.py`, `registry.py`, `economics.py`, `analysis.py`, `risk.py`, `order_check.py`, `survival.py`, `scaling_replay.py`, `order_intent.py`, `dry_run_executor.py`, `signals.py`, `signal_predictors.py`, `dashboard.py`, `llm_agent.py`, `replay.py`, `probe_book.py`, `trend_book.py`, `total_pnl.py`, `strategy_manager.py`, `strategy_board.py`, `loss_review.py`, `loss_rules.py`, and root `run_cycle.py`.
- **Rewrite (7 — all in `andy_trader/`)**: `collector.py`, `store.py`, `features.py`, `backtest.py`, `portfolio.py`, `sizing.py`, `paper_gate.py`.

---

## Where New Forex Pieces Plug In

1. **Market calendar and sessions**
   - **Rule across all paths (UTC-to-NY DST, bar timestamps, closures vs. outages, and one target rule per horizon)**:
     - *UTC & DST mapping*: Store all timestamps in UTC and convert via `zoneinfo.ZoneInfo("America/New_York")` so the weekly close (`Fri 17:00 America/New_York` to `Sun 17:00 America/New_York`) and daily rollover (`17:00 America/New_York`) automatically track EST (`UTC-5`) vs. EDT (`UTC-4`). Gold's daily break window is venue-dependent and **unclear** until a paper feed is selected (verify in the `collector.py` adapter and encode in `instruments.py`).
     - *Bar timestamp semantics*: Existing `crypto_observations.open_time` marks the **start** of each bar (`store.price_moments` computes `bar_end = bar_open + horizon_delta(interval)`, and existing `collector.py` adapters `fetch_bybit`, `fetch_binance`, `fetch_coinbase`, `fetch_kraken`, and `fetch_coingecko` store bar start times). For new FX/gold venue adapters in `collector.py` (including TradingView FX/gold feeds via `tradingview.py` / `_tradingview_bridge.js`), whether a venue's bar timestamp marks start or end—especially for `1d` daily bars around `17:00 America/New_York`—is **unclear** until the feed is chosen and must be verified and normalized to UTC bar `open_time` (bar start) in the `collector.py` adapter.
     - *Scheduled closures vs. missing in-session bars vs. quote validity*:
       - *Outage & health monitoring*: When `is_open(calendar_id, dt)` is `False`, the market is in a scheduled closure (`collector.collect` skips without writing `degraded=True`; `dashboard._collector_health` and `run_cycle._venues_with_probe_backoff` use `trading_age_minutes` so closed hours do not trigger stale/backoff alerts; `store.settlement_fallback_grace` pauses across closed time). When `is_open(calendar_id, dt)` is `True` and a bar is missing or `degraded=1`, it is treated as a real feed outage (`degraded=True`, normal refetch grace).
       - *Trade & prediction quote validity*: `predict.predict_once`, `portfolio.paper_trade_once`, `order_check.check_order`, and `dry_run_executor.evaluate_intent` must **not** rely on paused `trading_age_minutes` alone (which would let Friday's last quote look 1–2 minutes old right after Sunday reopening). Instead, require ALL of: (1) `is_open(calendar_id, now)` is `True`, (2) the latest non-degraded quote belongs to the **current open session** (`quote_time >= current_session_open(calendar_id, now)`), and (3) valid non-null `bid` and `ask` (`bid > 0`, `ask >= bid`) within `maximum_data_age_minutes` of `now`. At reopen before the first new-session quote arrives, `predict_once` and `paper_trade_once` must **skip/abstain** (`"awaiting first current-session quote after reopen"`).
     - *One target rule per horizon (`resolve_horizon(calendar_id, created_at, horizon)`)*:
       - **Intraday horizons (`1m`, `2m`, `5m`, `1h`, `4h`)**: Must complete inside one continuous open session (`[created_at, created_at + delta]` must not enter a scheduled closure). Live writers **skip** emitting calls whose window crosses a close; training, baselines, backtests, replay, economics, and analysis **exclude** any bar whose target would cross a close. Target timestamp is `resolves_at = created_at + delta`, settled in `store.close_price_at` on the first valid quote moment at or after `resolves_at`.
       - **`1d` prediction horizon**: Use **one** rule everywhere: `resolves_at = add_trading_time(calendar_id, created_at, timedelta(hours=24))` (24 open-market hours, advancing past weekend and daily closures so `resolves_at` always lands inside an open session), settled in `store.close_price_at` on the first valid `1h` quote moment at or after `resolves_at`. Training labels (`model.py`, `training.py`), `backtest.py`, `replay.py`, `economics.py`, and `analysis.py` resolve the `1d` target by timestamp lookup at `add_trading_time(calendar_id, t, timedelta(hours=24))` (never raw `closes[k + step]`). Separately, `1d` daily OHLC bars used by `trend_book._completed_daily_closes` align to `17:00 America/New_York` daily bar closes.
   - **Hooks**: New `andy_trader/market_calendar.py` (`is_open`, `current_session_open`, `add_trading_time`, `trading_age_minutes`, `resolve_horizon`) hooked into:
     - *Collection & health*: `collector.collect`, `run_cycle._venues_with_probe_backoff`, `run_cycle.main`, `dashboard._collector_health`.
     - *All prediction writers*: `predict.predict_once`, `model.record_live_prediction`, `training.predict_with_promoted_model`, `llm_agent.LlmPredictor._load_batch`.
     - *Training labels, features & baselines*: `model.TorchPredictor.fit`, `training.should_retrain`, `training.run_retrain_window`, `training.run_walk_forward_retraining`, `features.engineer_multimodal_features`, `baselines.base_rate`, `trend_book._completed_daily_closes` / `run_once`.
     - *Backtest, economics, replay, execution & settlement*: `backtest.run_backtest`, `replay._outcome`, `economics.average_absolute_move_bps`, `analysis.returns`, `portfolio.paper_trade_once`, `order_check.check_order`, `dry_run_executor.evaluate_intent`, `store.close_price_at`, `store.settlement_fallback_grace`, `store.settle_due_predictions`.
   - **Schema change**: Add `calendar_id TEXT NOT NULL DEFAULT '24x7'` on the new `instruments` table (`'fx_ny_close'` for spot FX, `'xau_ny_close'` for gold once the chosen feed's break schedule is verified); optionally record `session_label TEXT` on `crypto_observations`.

2. **Spread and swap cost model**
   - **Hooks**: New `andy_trader/fx_costs.py` hooked into `economics.evaluate_horizon` (replace flat `DEFAULT_ROUND_TRIP_BPS = 30.0`), `analysis.profile_closes`, `paper_gate._judge`, `backtest.run_backtest` (fill at ask/bid and debit/credit rollover swap at `17:00 America/New_York`), and `portfolio.execute_paper_trade` / `portfolio.run_paper_cycle` (apply swap accrual to open positions before mark-to-market). Note: exact triple-swap weekday (often Wednesday, venue-dependent), rollover rate convention (points vs. % vs. USD/lot), and financing schedule are **unclear** until a paper feed is selected and must be verified in the chosen `collector.py` adapter and encoded in `instruments.py` / `fx_costs.py`.
   - **Schema change**: Add `spread_cost REAL NOT NULL DEFAULT 0.0` and `swap_cost REAL NOT NULL DEFAULT 0.0` to `paper_trades`, `accrued_swap REAL NOT NULL DEFAULT 0.0` and `last_rollover_date TEXT` to `paper_portfolio_state`, and store `swap_long`/`swap_short` rates in `crypto_signals` (or a `swap_rates` table).

3. **Pip and lot sizing**
   - **Hooks**: Replace `sizing.size_fraction`'s 1x cash-fraction output with `sizing.size_position` (called by `portfolio.run_paper_cycle`, `scaling_replay.load_calls`, and `order_intent.new_intent`). Uses `pip_size`, `contract_size`, `lot_step`, `min_lot`, `quote_currency`, stop distance, and live quote-to-account FX conversion rate.
   - **Schema change**: Add `lots REAL`, `units REAL`, and nullable `account_currency TEXT` (no blind `'USD'` default on historical rows) to `paper_portfolio_state`, `paper_trades`, `paper_equity_curve`, and `order_intents`. Backfill verified existing books from code metadata (`predictor IN ('probe', 'probe_x10')` -> `'PHP'` per `probe_book.STARTING_CASH_PHP`; `predictor IN ('trend40', 'trend_vote', 'acct500')` -> `'USD'` per `trend_book.py`). Leave any historical book whose funding currency cannot be verified as `account_currency IS NULL` and exclude `NULL`-currency rows from normalized totals in `total_pnl.collect_all_groups` and `portfolio.portfolio_summary` until identified; require explicit `account_currency` on all new writes.

4. **Bid/ask candle storage**
   - **Hooks**: `store.Candle`, `store.record_observations`, `store.close_price_at` (return bid, ask, mid), `collector.py` FX fetchers, `predict.load_closes` (plus new `load_quotes`), `backtest.run_backtest`, and `portfolio.check_bracket` / `portfolio.paper_trade_once`.
   - **Schema change**: Add nullable `bid_open REAL`, `bid_high REAL`, `bid_low REAL`, `bid_close REAL`, `ask_open REAL`, `ask_high REAL`, `ask_low REAL`, `ask_close REAL`, and `spread_bps REAL` to `crypto_observations` (included in `Candle.content_hash()` when non-null).

5. **News calendar and risk hook**
   - **Hooks**: Ingest macro calendar events (NFP, CPI, central bank decisions) in `signals.collect_signals` (or a dedicated calendar collector); check active/imminent high-impact windows inside `risk.check_and_enforce` (block new entries for matching currencies) and `order_check.check_order`; expose `minutes_to_news` in `features.engineer_multimodal_features` and `llm_agent.render_context`.
   - **Schema change**: Create `economic_calendar (event_id TEXT PRIMARY KEY, currency TEXT NOT NULL, title TEXT NOT NULL, impact TEXT NOT NULL, scheduled_at TEXT NOT NULL, actual TEXT, forecast TEXT, previous TEXT, first_seen_at TEXT NOT NULL)` with index on `(currency, scheduled_at)`.

6. **Leverage with margin and liquidation**
   - **Hooks**: Update `portfolio._validate_leverage` (raise `MAX_LEVERAGE` from `10.0` to `100.0`, bounded per instrument by `instruments.max_leverage`), `portfolio.execute_paper_trade`, `portfolio.mark_to_market`, `portfolio.check_bracket`, and `portfolio.run_paper_cycle` to model posted `used_margin = notional / leverage`, `free_margin = equity - used_margin`, and margin-level stop-out (`equity / used_margin <= stop_out_fraction`). Decouple `portfolio._bracket_prices` from percentage-only `DEFAULT_STOP_PCT = 2.0` so tight pip stops work at 50x–100x. Parameterize `order_intent.OrderIntent` and `dry_run_executor.evaluate_intent` (`REQUIRED_LEVERAGE`).
   - **Schema change**: Add `used_margin REAL NOT NULL DEFAULT 0.0`, `free_margin REAL`, `margin_level REAL`, and `stop_out_fraction REAL NOT NULL DEFAULT 0.5` to `paper_portfolio_state` and `paper_equity_curve`.

7. **Options pricing from a volatility forecast (paper only, model-priced)**
   - **Hooks**: New `andy_trader/fx_options.py` reading the active volatility forecast (`vol_forecast` from the vol track) plus spot bid/ask and domestic/foreign rates to price theoretical European FX options via Garman-Kohlhagen (with modeled vol-spread bid/ask markup), mark open option books to market, and settle intrinsic value at expiry. Surface summary in `total_pnl.collect_all_groups` and `dashboard.build_dashboard_state`.
   - **Forecast-to-expiry rule & rate source**:
     - *Forecast-to-expiry*: Price paper options only at tenors matching an active `vol_forecast` horizon (`vol_horizon`, e.g., `1h`, `4h`, `1d`), annualizing `vol_forecast` over open FX trading hours (`252 * 24` hours/year per `market_calendar.py`) so `time_to_expiry_years = open_trading_hours(quoted_at, expiry_at) / (252 * 24)`. Multi-horizon term-structure interpolation across mismatched tenors is **unclear** until the vol track in `model.py`/`training.py` and option tenors in `fx_options.py` are designed.
     - *Rate source (`r_domestic`, `r_foreign`)*: **Unclear** — no interest-rate or forward-curve fetcher exists in the repository yet; check `signals.py` and the chosen `collector.py` FX feed adapter for central-bank policy rates or forward/swap-implied rate differentials, and store them in `crypto_signals` (or a `rates` table).
   - **Schema change**: Add `paper_option_quotes` (`underlying`, `option_type`, `strike`, `expiry_at`, `vol_forecast_id`, `vol_horizon`, `spot_bid`, `spot_ask`, `spot_mid`, `r_domestic`, `r_foreign`, `rate_source`, `time_to_expiry_years`, `model_iv`, `bid_iv`, `ask_iv`, `theoretical_price`, `bid_price`, `ask_price`, `delta`, `vega`, `quoted_at`) so every model quote is reproducible from stored inputs, and `paper_option_positions` (`book`, `instrument`, `option_type`, `side`, `strike`, `expiry_at`, `contracts`, `entry_price`, `entry_iv`, `opened_at`, `settled_at`, `settle_spot`, `payout`, `pnl`).

8. **Volatility and spread forecast track**
   - **Hooks**: Add EWMA/Parkinson/rolling-spread baselines in `baselines.py`, regression/quantile predictors in `model.py` and `training.py`, continuous scoring (QLIKE, RMSE, MAE, calibration coverage) in a companion evaluator + `promotion.py`, settlement from realized 1m/1h variance and observed spreads in `store.py`, and eligibility gating in `paper_gate.py`. Output feeds `sizing.py`, `order_check.py`, and `fx_options.py`.
   - **Schema change**: Add `continuous_predictions (id, predictor, instrument, horizon, target_type, predicted_value, lower_bound, upper_bound, reference_value, mode, features_json, created_at, resolves_at, settled_at, realized_value, settle_note)` (or nullable columns on `crypto_predictions`), and add `track TEXT NOT NULL DEFAULT 'direction'`, `metric_name TEXT NOT NULL DEFAULT 'brier_skill'`, `holdout_metric REAL`, `baseline_metric REAL` to `model_registry` and `model_demotions`.

9. **Gold and the instrument registry**
   - **Hooks**: New `andy_trader/instruments.py` defining canonical instrument metadata (`XAU-USD`, `EUR-USD`, `USD-JPY`, etc., plus existing `BTC-USD`..`LINK-USD`), imported by `collector.py`, `tradingview.py`, `store.py`, `predict.py`, `sizing.py`, `economics.py`, `portfolio.py`, `risk.py`, `paper_gate.py`, `trend_book.py`, `run_cycle.py`, and `dashboard.py`. Gold uses `base_currency='XAU'`, `quote_currency='USD'`, and `calendar_id='xau_ny_close'`; its exact `pip_size`, `contract_size`, `min_lot`, `lot_step`, and daily break hours vary across brokers/CFDs and are **unclear** until the paper feed is selected, at which point they are verified in the `collector.py` feed adapter and encoded in `instruments.py`.
   - **Schema change**: Create `instruments (instrument TEXT PRIMARY KEY, asset_class TEXT NOT NULL, base_currency TEXT NOT NULL, quote_currency TEXT NOT NULL, calendar_id TEXT NOT NULL, pip_size REAL NOT NULL, contract_size REAL NOT NULL, lot_step REAL NOT NULL, min_lot REAL NOT NULL, max_leverage REAL NOT NULL, venue_symbols_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)`.

---

## Effective Independence in `paper_gate`

### Where `paper_gate.py` (and `predict.score_all`) currently counts calls
- **Per-pair gate (`evaluate_paper_eligibility` / `_judge`)**: Queries `fetch_settled(connection, predictor=predictor, instrument=instrument, horizon=horizon)`, keeps corrected settlements via `has_valid_corrected_settlement`, and thins time overlaps with `independent_calls(corrected)` (keeping a row only when `created >= window_end`). `_judge` applies `MINIMUM_SETTLED_CALLS = 200` and `DEFAULT_RECENT_WINDOW = 100` strictly to that **single** `(predictor, instrument, horizon)` group; pairs do not pool their counts to clear `200`.
- **Cross-pair aggregation in `predict.score_all`**: When `instrument is None` or `horizon is None`, `score_all` pools all settled calls for `predictor` into one `CalibrationReport` and sums per-group counts (`independent_counts[predictor] = sum(len(independent_calls(group)) for group in groups.values())`).
- **Cross-pair aggregation in `paper_gate.final_check`**: Computes `independent = sum(v.sample_size for v in verdicts)` and lists `eligible = [v for v in verdicts if v.eligible]` without grouping pairs that share a currency.
- **Multi-pair selection in `paper_gate._propose`**: Ranks all `(predictor, instrument, horizon)` verdicts by `brier_skill_score`, takes `ranked[:wanted]` to deploy `stake_php` per slot, and checks `len(qualified) >= wanted`. If 5 USD-linked pairs each clear `200` calls on the same 200-hour USD move, `_propose` treats them as 5 separate eligible deployments (`selection_premium = math.sqrt(2.0 * math.log(candidates))` is a generic extreme-value heuristic over `candidates`, not a correlation adjustment across shared-currency slots).

### What must change for pairs sharing a currency
1. **Attach currency legs from the instrument registry**: Every instrument maps to its currency pair set, e.g., `EUR-USD -> {"EUR", "USD"}`, `GBP-USD -> {"GBP", "USD"}`, `USD-JPY -> {"USD", "JPY"}`, `XAU-USD -> {"XAU", "USD"}`.
2. **Keep the per-pair gate separate**:
   - Keep `evaluate_paper_eligibility` / `_judge` strictly per `(predictor, instrument, horizon)` using `independent_calls` and `MINIMUM_SETTLED_CALLS = 200` so a strong pair cannot mask a weak pair.
3. **Use a bounded (non-transitive) currency-time grouping and weighting rule for BOTH pooled scores and effective counts**:
   - Do **not** cluster by transitive window overlap (staggered calls across USD pairs would chain an entire session into one cluster). Instead, partition time per horizon into fixed, non-overlapping buckets (`bucket = floor(created_at / horizon_duration)`). Within each `(currency_leg, horizon, bucket)`, count the concurrent instruments containing `currency_leg` (`m_{c, horizon, bucket}`). Give each per-pair non-overlapping call `i` weight `w_i = min_{c in currencies(inst_i)} (1 / m_{c, horizon, bucket})` (so two concurrent USD pairs in the same 1h bucket get weight `0.5` each, five get `0.2` each, and separate buckets never chain together).
   - `predict.score_all`: Compute `independent_counts[predictor] = sum(w_i)` (bounded effective independent outcomes $N_{\text{eff}}$), AND apply `w_i` to compute a currency-weighted pooled `CalibrationReport` (weighted Brier / Brier skill alongside unweighted per-pair reports) so currencies with more pairs do not dominate the pooled score.
   - `paper_gate.final_check`: Report both per-pair `sample_size` sums and bounded `effective_independent = sum(w_i)` so shared USD evidence is not miscounted.
   - `paper_gate._propose`: Require proposed multi-pair deployments to clear `effective_independent` across the selected set instead of treating 5 concurrent USD pairs as 5 independent proofs.
4. **Distinguish statistical evidence overlap from signed currency exposure**:
   - Evidence overlap in `paper_gate` and `predict.score_all` is **unsigned** (concurrent calls on `EUR-USD` and `USD-JPY` share the same USD regime regardless of quote convention).
   - Portfolio risk in `portfolio.py` and `risk.check_and_enforce` tracks **signed net currency exposure** (`+1` base, `-1` quote per unit notional, so long `EUR-USD` + long `USD-JPY` partially offset on USD while long `EUR-USD` + short `USD-JPY` double `-USD` risk) and enforces a signed net exposure cap per currency leg.

---

## Top 5 Risks Most Likely to Silently Give Wrong Forex Results

1. **Single-price close lookup combined with 1x mid-fill execution and 30 bps crypto cost bars (`store.py`, `predict.py`, `portfolio.py`, `backtest.py`, `economics.py`, `paper_gate.py`)**
   - `store.close_price_at` and `predict.load_closes` supply a single `close` value with no bid/ask spread. `portfolio.py` (`execute_paper_trade`, `check_bracket`, `paper_trade_once`) and `backtest.run_backtest` treat that single `close` as both entry and exit fill price, apply symmetric `fee_bps = 10.0` + `slippage_bps = 5.0`, and omit overnight swap accrual. Meanwhile `economics.evaluate_horizon` (`DEFAULT_ROUND_TRIP_BPS = 30.0`) and `paper_gate._judge` enforce that 30 bps crypto fee bar—falsely flagging liquid intraday FX as unviable while backtests and paper trades understate short-stop spread costs and omit rollover swap.

2. **24/7 wall-clock horizons and bar-index stepping across scheduled market closes (`backtest.py`, `training.py`, `model.py`, `predict.py`, `replay.py`, `store.py`)**
   - `backtest.run_backtest` (`closes[current_index + step]`) and `training.run_retrain_window` (`total_history[k + step]`) step by raw bar index across Friday-to-Sunday closures, silently turning a `1h` label into a ~48h weekend gap return. At the same time, `predict.predict_once`, `model.record_live_prediction`, `training.predict_with_promoted_model`, and `replay._outcome` compute `resolves_at = now + horizon_delta(horizon)` in wall-clock time without a unified skip-vs-reopen rule, while `store.settlement_fallback_grace` counts down across closed weekends and can trigger `"latest price before"` fallback.

3. **Spot-cash accounting, `MAX_LEVERAGE = 10.0`, and `DEFAULT_STOP_PCT = 2.0` breaking at 10x–100x (`portfolio.py`)**
   - At 50x–100x leverage, `liquidation_price` (`90 / leverage` = `1.8%` at 50x, `0.9%` at 100x) sits closer than `DEFAULT_STOP_PCT = 2.0%`, causing `_bracket_prices` to raise `PortfolioError` or stops to be skipped by gap liquidations. Meanwhile `execute_paper_trade` subtracts full `notional` from `cash` on longs and adds `proceeds` on shorts instead of tracking posted margin, free margin, and stop-out level.

4. **Shared-currency aggregation and stacked deployment across correlated FX pairs (`predict.py`, `paper_gate.py`, `risk.py`)**
   - Although `paper_gate._judge` enforces `MINIMUM_SETTLED_CALLS = 200` per single `(predictor, instrument, horizon)` group, `predict.score_all` (`sum(len(independent_calls(group)))` and unweighted pooled `evaluate`), `paper_gate.final_check` (`sum(v.sample_size)`), and `paper_gate._propose` (`ranked[:wanted]`) aggregate, score, and select across pairs without bounded currency-time weighting, and `risk.check_and_enforce` enforces limits per pair only without signed net currency caps. Five USD-linked pairs (`EUR-USD`, `GBP-USD`, `AUD-USD`, `USD-JPY`, `XAU-USD`) clearing on the same 200-hour USD regime look like 1,000 independent outcomes, overweight USD in pooled scores, and let `_propose` stack `5x` capital on one USD bet.

5. **Crypto-sized signal scaling, UTC-midnight rollover, and 90m wall-clock clocks (`baselines.py`, `predict.py`, `portfolio.py`, `risk.py`, `dashboard.py`, `run_cycle.py`)**
   - `baselines.momentum` (`/ 0.01`) and `make_ema_crossover` (`/ 0.02`) squash normal 1h FX moves (~0.05–0.15%) near `0.50` probability. `predict.predict_once` (`DEFAULT_MAX_DATA_AGE_MINUTES = 90.0`), `portfolio.paper_trade_once`, `dashboard._collector_health`, and `run_cycle._venues_with_probe_backoff` treat weekend closes as stale outages or venue failures, while pausing the freshness clock alone would let Friday's last quote pass right after Sunday reopening before a new-session quote arrives; and `risk._day_start_iso` resets daily loss limits at `00:00 UTC` rather than NY `17:00` rollover.

---

## Suggested Change Order (Acceptance Criteria & Targeted Checks per Step)

Each step below must keep existing crypto behavior unchanged as an acceptance criterion (to be verified by running the named `pytest` targets plus new forex/gold tests written for that step):

1. **Instrument registry & market calendar (`instruments.py`, `market_calendar.py`)**
   - *Change*: Add both modules and the `instruments` table with default rows for the existing 8 crypto pairs (`calendar_id='24x7'`).
   - *Acceptance criterion*: Existing crypto code paths do not alter defaults or behavior when `calendar_id='24x7'`.
   - *Targeted checks*: New unit tests for `instruments.py` and `market_calendar.py` (including EST/EDT `America/New_York` transitions and `resolve_horizon`), plus `pytest tests/test_store.py`.

2. **Additive schema upgrades (`store.py`, `registry.py`)**
   - *Change*: Add nullable bid/ask/spread columns to `crypto_observations`, `track`/`metric_name` columns to `model_registry`/`model_demotions`, and `continuous_predictions` table; update `store.settlement_fallback_grace` and `store.close_price_at` for calendar-aware settlement when `calendar_id != '24x7'`.
   - *Acceptance criterion*: `24x7` settlement, `Candle.content_hash()` when bid/ask are `None`, and existing Brier registry reads remain backward-compatible.
   - *Targeted checks*: `pytest tests/test_store.py tests/test_training.py tests/test_demotion.py`.

3. **Forex collector & signals (`collector.py`, `tradingview.py`, `_tradingview_bridge.js`, `signals.py`, `signal_predictors.py`)**
   - *Change*: Add FX/gold venue adapters (verifying and encoding chosen feed specs for gold sessions, pip/contract sizes, and swap conventions), bid/ask capture, and forex signal collectors (`spread_bps`, `swap`, `economic_calendar`) while skipping scheduled closures.
   - *Acceptance criterion*: Existing crypto venue fetchers, degraded-row handling, and crypto signal lookups behave identically for `24x7` instruments.
   - *Targeted checks*: `pytest tests/test_collector.py tests/test_tradingview.py tests/test_signals.py tests/test_signal_predictors.py`.

4. **Cost model & economics (`fx_costs.py`, `economics.py`, `analysis.py`)**
   - *Change*: Add spread+swap cost functions and apply the shared calendar-closure filter when `calendar_id != '24x7'`.
   - *Acceptance criterion*: `DEFAULT_ROUND_TRIP_BPS = 30.0` and `DEFAULT_ROUND_TRIP = 0.0030` remain intact for `24x7` crypto callers.
   - *Targeted checks*: `pytest tests/test_economics.py tests/test_analysis.py`.

5. **Sizing, margin portfolio, and intents (`sizing.py`, `portfolio.py`, `order_intent.py`, `dry_run_executor.py`)**
   - *Change*: Add pip/lot sizing, nullable `account_currency` with verified book backfill (`probe`/`probe_x10` -> `PHP`; `trend40`/`trend_vote`/`acct500` -> `USD`), margin-account mode (`10x–100x` per instrument), swap rollover, bid/ask bracket fills, current-session quote validity checks, and lot/leverage fields on intents.
   - *Acceptance criterion*: `leverage=1.0` 1x crypto cash accounting, existing `<=10x` crypto probe rules, and `bybit_sender` remain unchanged.
   - *Targeted checks*: `pytest tests/test_sizing.py tests/test_portfolio.py tests/test_portfolio_summary.py tests/test_order_intent.py tests/test_dry_run_executor.py tests/test_bybit_sender.py`.

6. **Risk & pre-order checks (`risk.py`, `order_check.py`)**
   - *Change*: Parameterize daily rollover reset by calendar (`17:00 America/New_York` for FX), add optional news-blackout, currency-exposure, and margin-level limits to `RiskLimits`, and update `order_check.risk_score` for spread spikes and market closures.
   - *Acceptance criterion*: `00:00 UTC` daily reset and existing `RiskLimits` defaults remain unchanged for `24x7` crypto books.
   - *Targeted checks*: `pytest tests/test_risk.py tests/test_order_check.py`.

7. **Features, baselines, models, training & backtest (`features.py`, `baselines.py`, `model.py`, `training.py`, `promotion.py`, `backtest.py`)**
   - *Change*: Add gap-safe FX features, volatility-normalized baselines, the volatility/spread forecast track with continuous promotion metrics, and bid/ask + swap + calendar-horizon training and backtesting.
   - *Acceptance criterion*: Existing crypto `TorchPredictor`, `MultimodalTorchPredictor`, binary `evaluate_promotion_gate`, and `24x7` backtest behavior remain unchanged.
   - *Targeted checks*: `pytest tests/test_features.py tests/test_baselines.py tests/test_model.py tests/test_training.py tests/test_promotion.py tests/test_demotion.py tests/test_backtest.py`.

8. **Effective independence & paper options (`paper_gate.py`, `fx_options.py`)**
   - *Change*: Add bounded currency-time bucketing and inverse-multiplicity weighting to `paper_gate.py` (`final_check`, `_propose`, and multi-pair gating) and `predict.score_all` (weighted pooled scores and $N_{\text{eff}}$), and implement Garman-Kohlhagen paper options (`fx_options.py`) driven by the volatility forecast track.
   - *Acceptance criterion*: Single-pair `evaluate_paper_eligibility` counts and non-overlapping `24x7` crypto counts are preserved.
   - *Targeted checks*: `pytest tests/test_paper_gate.py tests/test_paper_gate_final_check.py tests/test_predict.py` plus new `fx_options.py` tests.

9. **Runners, LLM context, P&L rollup & UI (`run_cycle.py`, `predict.py`, `llm_agent.py`, `replay.py`, `trend_book.py`, `probe_book.py`, `total_pnl.py`, `dashboard.py`, `strategy_manager.py`, `strategy_board.py`, `loss_review.py`, `loss_rules.py`)**
   - *Change*: Wire calendar-aware prediction/replay/retrain loops, forex LLM context, NY-close daily trend bars, currency-normalized P&L totals (excluding `account_currency IS NULL` unverified rows), and dashboard panels for FX spreads, margin, volatility/spread forecasts, and paper options (keeping `run_fast.py` crypto-only).
   - *Acceptance criterion*: Existing crypto `run_cycle`, `run_fast`, `predict`, `dashboard`, and Polymarket reporting behavior remains intact.
   - *Targeted checks*: `pytest tests/test_predict.py tests/test_run_cycle.py tests/test_run_fast.py tests/test_llm_agent.py tests/test_replay.py tests/test_trend_book.py tests/test_probe_book.py tests/test_total_pnl.py tests/test_dashboard.py tests/test_strategy_manager.py tests/test_strategy_board.py tests/test_loss_review.py tests/test_loss_rules.py`.

---

## Verification Scope Note

- **Report-length check**: `len(pathlib.Path('research/FOREX_AUDIT.md').read_text(encoding='utf-8')) > 3000` verifies only that the report file exists and meets the minimum character threshold.
- **Source verification**: All cited file paths, function/constant names, SQLite table/column names, and existing behaviors were verified directly against `andy_trader/`, `run_cycle.py`, `run_fast.py`, and `tests/`.
- **Repo-policy review**: No `AGENTS.md` file exists in the repository root.
