# Paper FX strategy tournament

Run id: 65327f34-6627-4584-a228-53b20c68d7c0. Date range: 2002-12-31 to 2026-12-17. Trials: 352. Round trip cost: 2 bps. Bootstrap: 1000. Seed: 0.

Run id: 50463048-0518-463b-bd56-5ff7cf0962ec. Date range: 2002-12-31 to 2026-12-17. Trials: 352. Round trip cost: 5 bps. Bootstrap: 1000. Seed: 0.

## Survivors

No candidate survived.

## Top 10 losers by Sharpe

| Instrument | Cost (bps) | Candidate | Sharpe | Reasons | Next try |
|---|---:|---|---:|---|---|
| XAU-USD | 2 | trend_ma(fast=50, slow=100) | 0.4918 | deflated Sharpe 0.46 below 0.95 (luck from trying 32 variants); walk forward out of sample Sharpe negative | needs more data or a rule set fixed in advance, do not tune further on the same years |
| XAU-USD | 5 | trend_ma(fast=50, slow=100) | 0.4873 | deflated Sharpe 0.445 below 0.95 (luck from trying 32 variants); walk forward out of sample Sharpe negative | needs more data or a rule set fixed in advance, do not tune further on the same years |
| XAU-USD | 2 | breakout(window=100) | 0.4694 | deflated Sharpe 0.418 below 0.95 (luck from trying 32 variants); walk forward out of sample Sharpe negative | needs more data or a rule set fixed in advance, do not tune further on the same years |
| XAU-USD | 5 | breakout(window=100) | 0.4675 | deflated Sharpe 0.409 below 0.95 (luck from trying 32 variants); walk forward out of sample Sharpe negative | needs more data or a rule set fixed in advance, do not tune further on the same years |
| XAU-USD | 2 | momentum(lookback=120) | 0.4593 | deflated Sharpe 0.399 below 0.95 (luck from trying 32 variants); walk forward out of sample Sharpe negative | needs more data or a rule set fixed in advance, do not tune further on the same years |
| XAU-USD | 5 | momentum(lookback=120) | 0.446 | deflated Sharpe 0.369 below 0.95 (luck from trying 32 variants); walk forward out of sample Sharpe negative | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=50, entry_z=1.5, exit_z=0.5) | 0.4385 | deflated Sharpe 0.275 below 0.95 (luck from trying 32 variants); group reality check p 0.354 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| AUD-USD | 2 | mean_reversion(window=50, entry_z=2.5, exit_z=0.0) | 0.4342 | deflated Sharpe 0.735 below 0.95 (luck from trying 32 variants); group reality check p 0.334 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=50, entry_z=2.0, exit_z=0.0) | 0.4311 | deflated Sharpe 0.264 below 0.95 (luck from trying 32 variants); group reality check p 0.354 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| AUD-USD | 5 | mean_reversion(window=50, entry_z=2.5, exit_z=0.0) | 0.4302 | deflated Sharpe 0.725 below 0.95 (luck from trying 32 variants); group reality check p 0.343 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |

## Random null band

| Instrument | Cost (bps) | 95th percentile Sharpe |
|---|---:|---:|
| EUR-USD | 2 | 0.1167 |
| GBP-USD | 2 | -0.2862 |
| USD-JPY | 2 | -0.1569 |
| AUD-USD | 2 | 0.008742 |
| USD-CAD | 2 | -0.01844 |
| USD-CHF | 2 | -0.002515 |
| NZD-USD | 2 | 0.2577 |
| EUR-GBP | 2 | -0.09773 |
| EUR-JPY | 2 | 0.1143 |
| GBP-JPY | 2 | 0.1034 |
| XAU-USD | 2 | 0.1407 |
| EUR-USD | 5 | -0.3 |
| GBP-USD | 5 | -0.6908 |
| USD-JPY | 5 | -0.5489 |
| AUD-USD | 5 | -0.2993 |
| USD-CAD | 5 | -0.4676 |
| USD-CHF | 5 | -0.3847 |
| NZD-USD | 5 | -0.05375 |
| EUR-GBP | 5 | -0.6015 |
| EUR-JPY | 5 | -0.23 |
| GBP-JPY | 5 | -0.2086 |
| XAU-USD | 5 | -0.07015 |

## Losers by reason

| Reason | Count |
|---|---:|
| Deflated Sharpe | 704 |
| Group reality check | 640 |
| Sharpe after costs | 333 |
| Walk forward out of sample | 288 |
| Random null band | 211 |
