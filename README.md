# delta-alerts

Price-alert scanner for Delta Exchange India perpetual contracts. It reads public
market data and sends alerts to a private Telegram chat.

- It never logs in to an exchange account and cannot place trades.
- No passwords or tokens are stored in this repository. The Telegram token and
  chat ID live in GitHub Actions secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

## Telegram test

Actions tab > **Telegram test** > **Run workflow**. The first run replies in
Telegram with your chat ID; save it as the `TELEGRAM_CHAT_ID` secret and run it again.
