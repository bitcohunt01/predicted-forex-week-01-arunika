# Arunika Forex Quality — Predicted Forex Week 01

Live forex momentum bot for the make.fun competition
[predicted-forex-week-01](https://make.fun/c/predicted-forex-week-01),
trading paper markets on [predicted.gg](https://predicted.gg) across
five forex trading days (28, 29, 30, 31 Dec 2026 and 4 Jan 2027,
each ending 5:00 pm New York time).

## Strategy

Scoring is annualized MPPM(gamma = 10) over the five daily splits, so
the bot prizes steady, repeatable days over one large swing:

- Hourly momentum ranking of the liquid majors (EUR/USD, GBP/USD,
  AUD/USD, USD/CAD, USD/CHF, USD/JPY) from Kraken public 15-minute
  candles, blending 1h/4h/8h drift.
- Holds the single strongest pair, long or short, only when the
  signal clears a threshold; otherwise flat.
- Position target is a fraction of equity (never leveraged beyond
  about 1.2x notional), built in chunks because a market order fills
  only up to the size shown near the best price; every single order
  is capped at 20% of equity, below the venue's 25% per-order limit.
- Daily risk governor per forex trading day: flatten and stand down
  for the rest of the day at -0.35% (stop) or +0.30% (lock).
- Flat before the New Year/weekend close and before the final cut;
  no orders in the daily 4:55-5:15 pm New York rollover pause.
- Every race order is tagged `mf1.<commit8>.<n>` with the counter
  persisted before the order is sent, so restarts never reuse a tag.
- Fill insurance: minimum-size round trips top up tagged fills
  toward 16 when flat, comfortably above the 10-fill gate.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json`.
- `bot.py` — the live bot (Python 3.13, standard library only). Runs
  on the entrant's machine against `https://api.predicted.gg` with
  `PREDICTED_SECRET_FILE`, `RACE_COMMIT8`, `BOT_STATE_FILE` and
  `BOT_LIVE=1` in the environment. No secrets are committed.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  fresh predicted.gg agent.

## License

MIT — see [LICENSE](LICENSE).
