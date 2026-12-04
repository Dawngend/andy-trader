Tested pinned TimesFM 3.0 on next-day absolute log returns for eight trend-book coins, using 520 completed Bybit spot USDT daily closes each and 120 walk-forward target days from 2026-08-06 to 2026-12-03. MAE below uses absolute log-return units; overall pools 960 coin-days.
| Method | BTC | ETH | SOL | XRP | DOGE | ADA | AVAX | LINK | Overall MAE |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| TimesFM | 0.011001 | 0.013974 | 0.014695 | 0.016822 | 0.016338 | 0.018578 | 0.019688 | 0.017419 | 0.016064 |
| Naive Same As Today | 0.015199 | 0.018972 | 0.021797 | 0.021721 | 0.023971 | 0.026871 | 0.025982 | 0.026055 | 0.022571 |
| Mean 20 | 0.012419 | 0.015869 | 0.016090 | 0.019320 | 0.017955 | 0.020103 | 0.021979 | 0.018028 | 0.017720 |
TimesFM beat both baselines on all eight coins. BTC MAE fell 27.62% versus naive, not 33%, so the reported 33% BTC reduction does not hold here.
Overall TimesFM MAE changed by -28.83% versus naive and -9.35% versus Mean 20. Per-coin percentage changes and both labelled charts are in the executed notebook. This historical replay cannot rule out pretraining overlap because the model training-data cutoff is unknown.
License: TimesFM 3.0 weights use [timesfm-non-commercial-license-v1.0](https://huggingface.co/google/timesfm-3.0-pytorch/blob/297aa8f81ab7e152fa70c00de64e2da596d50572/LICENSE), for non-commercial, non-production use only; this is Dawn's personal research project.
Nothing in the books, strategies, schedules, configuration, senders, or requirements.txt changed. The separate environment, safetensors checkpoint, and runtime caches are on E:.
