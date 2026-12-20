# Paper FX strategy tournament

Run id: b586aa44-d746-494c-9ca7-d7b418e2df85. Date range: 1999-01-04 to 2026-12-18. Trials: 320. Round trip cost: 2 bps. Bootstrap: 1000. Seed: 0.

Run id: dc180cfc-a9ab-4dfd-8805-cc666684270f. Date range: 1999-01-04 to 2026-12-18. Trials: 320. Round trip cost: 5 bps. Bootstrap: 1000. Seed: 0.

## Survivors

No candidate survived.

## Top 10 losers by Sharpe

| Instrument | Cost (bps) | Candidate | Sharpe | Reasons | Next try |
|---|---:|---|---:|---|---|
| EUR-GBP | 2 | mean_reversion(window=20, entry_z=1.5, exit_z=0.0) | 0.3946 | deflated Sharpe 0.231 below 0.95 (luck from trying 32 variants); group reality check p 0.289 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=50, entry_z=2.5, exit_z=0.0) | 0.3839 | deflated Sharpe 0.212 below 0.95 (luck from trying 32 variants); group reality check p 0.289 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=50, entry_z=1.5, exit_z=0.5) | 0.381 | deflated Sharpe 0.209 below 0.95 (luck from trying 32 variants); group reality check p 0.289 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 5 | mean_reversion(window=50, entry_z=2.5, exit_z=0.0) | 0.3771 | deflated Sharpe 0.183 below 0.95 (luck from trying 32 variants); group reality check p 0.353 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=20, entry_z=1.5, exit_z=0.5) | 0.3642 | deflated Sharpe 0.184 below 0.95 (luck from trying 32 variants); group reality check p 0.289 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=50, entry_z=2.5, exit_z=0.5) | 0.3613 | deflated Sharpe 0.179 below 0.95 (luck from trying 32 variants); group reality check p 0.289 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| USD-CHF | 2 | mean_reversion(window=20, entry_z=2.0, exit_z=0.0) | 0.3613 | deflated Sharpe 0.496 below 0.95 (luck from trying 32 variants); group reality check p 0.441 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 5 | mean_reversion(window=20, entry_z=1.5, exit_z=0.0) | 0.3569 | deflated Sharpe 0.157 below 0.95 (luck from trying 32 variants); group reality check p 0.353 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| USD-CHF | 5 | mean_reversion(window=20, entry_z=2.0, exit_z=0.0) | 0.3441 | deflated Sharpe 0.444 below 0.95 (luck from trying 32 variants); group reality check p 0.507 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |
| EUR-GBP | 2 | mean_reversion(window=50, entry_z=1.5, exit_z=0.0) | 0.3415 | deflated Sharpe 0.153 below 0.95 (luck from trying 32 variants); group reality check p 0.289 not below 0.05 | needs more data or a rule set fixed in advance, do not tune further on the same years |

## Random null band

| Instrument | Cost (bps) | 95th percentile Sharpe |
|---|---:|---:|
| EUR-USD | 2 | 0.02318 |
| GBP-USD | 2 | -0.05437 |
| USD-JPY | 2 | 0.1743 |
| AUD-USD | 2 | -0.03397 |
| USD-CAD | 2 | -0.1043 |
| USD-CHF | 2 | 0.04943 |
| NZD-USD | 2 | 0.03322 |
| EUR-GBP | 2 | -0.1895 |
| EUR-JPY | 2 | 0.2075 |
| GBP-JPY | 2 | 0.1307 |
| EUR-USD | 5 | -0.3839 |
| GBP-USD | 5 | -0.4656 |
| USD-JPY | 5 | -0.2127 |
| AUD-USD | 5 | -0.352 |
| USD-CAD | 5 | -0.5467 |
| USD-CHF | 5 | -0.3265 |
| NZD-USD | 5 | -0.2709 |
| EUR-GBP | 5 | -0.689 |
| EUR-JPY | 5 | -0.1331 |
| GBP-JPY | 5 | -0.1861 |

## Losers by reason

| Reason | Count |
|---|---:|
| Deflated Sharpe | 640 |
| Group reality check | 640 |
| Walk forward out of sample | 416 |
| Sharpe after costs | 333 |
| Random null band | 186 |
