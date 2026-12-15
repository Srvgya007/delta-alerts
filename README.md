# delta-alerts

Alert scanner for Delta Exchange India perpetual contracts. Every few minutes it
reads public price data and sends a Telegram message when a contract:

- **crosses its 50 EMA** (a candle closes on the other side of it), or
- **pulls back to its 50 EMA** while trending,

on the 15m, 1h and 4h charts.

It never logs in to an exchange account and cannot place trades. No passwords or
tokens are stored here: the Telegram token and chat ID live in GitHub Actions
secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

## The rules

**Cross.** The latest closed candle closed above the 50 EMA after the candle
before it closed at or below it (or the reverse for a cross below). A cross is
tagged *choppy* when price has crossed 3 or more times in the last 20 candles.

**Pullback.** In an uptrend (the last 10 candles all closed above the 50 EMA),
price comes back down to within 0.25 ATR of the EMA without breaking through
it. It only counts as a fresh pullback if price first moved at least 1.5 ATR
away from the EMA and stayed out of the zone for 5 or more candles. Downtrends
are the mirror image. Pullbacks are checked on the candle that is still
forming, so the alert arrives while price is at the EMA.

**Which contracts.** Only contracts with at least $100,000 traded in the last
24 hours (about 100 of the 250 listed). The rest barely trade.

**No repeats.** Each cross or pullback is sent once. The list of alerts already
sent is kept on the `state` branch.

## Changing things

Edit `config.json`:

| Setting | Meaning |
| --- | --- |
| `timeframes` | Charts to watch, e.g. `["1h", "4h"]` |
| `min_turnover_usd` | Liquidity floor; `0` watches everything listed |
| `only_symbols` | Watch only these, e.g. `["BTCUSD", "ETHUSD"]` |
| `exclude_symbols` | Never alert on these |
| `pullback` | The pullback numbers described above |

## Running by hand

- Actions tab > **Scan** > **Run workflow** runs a scan now.
- Actions tab > **Telegram test** > **Run workflow** sends a test message.
- `python3 scanner.py --state state.json --dry-run` prints alerts without sending.
- `python3 -m unittest discover -s tests` runs the tests.

## Timing

The timer is set to every 5 minutes, but GitHub runs scheduled jobs when it has
capacity, so a scan can start late or occasionally be skipped.
