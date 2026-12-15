"""Connects the alert bot to your Telegram chat and sends a test message.

Reads two GitHub secrets (never printed):
  TELEGRAM_BOT_TOKEN  - the token @BotFather gave you
  TELEGRAM_CHAT_ID    - your chat ID (the bot tells you this on the first run)

First run (no chat ID yet): the bot finds the chat that most recently sent it a
message and replies there, privately, with the chat ID to save.
Later runs: sends a test alert to the saved chat ID.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")


def call(token, method, **params):
    """Call a Telegram Bot API method. Returns (ok, result_or_error_text)."""
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{API_BASE}/bot{token}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read())
        except Exception:
            return False, f"HTTP {err.code}"
    except Exception as err:  # network problem; never echo the URL (it holds the token)
        return False, type(err).__name__
    if body.get("ok"):
        return True, body.get("result")
    return False, str(body.get("description", "unknown error"))


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not token:
        print("FAILED: the secret TELEGRAM_BOT_TOKEN is missing.")
        print("Add it in the repository: Settings > Secrets and variables > Actions.")
        return 1

    ok, me = call(token, "getMe")
    if not ok:
        print(f"FAILED: Telegram rejected the bot token ({me}). Copy it again from @BotFather.")
        return 1
    print("Bot token works.")

    if chat_id:
        ok, res = call(token, "sendMessage", chat_id=chat_id,
                       text="Test alert ✅\nDelta alerts will arrive in this chat.")
        if not ok:
            print(f"FAILED: could not message the saved chat ID ({res}).")
            print("Check the secret TELEGRAM_CHAT_ID, and that you tapped Start in the bot.")
            return 1
        print("Test alert sent to the saved chat.")
        return 0

    ok, updates = call(token, "getUpdates", timeout=0)
    if not ok:
        print(f"FAILED: could not read the bot's messages ({updates}).")
        return 1
    chat = None
    for upd in reversed(updates):
        c = (upd.get("message") or {}).get("chat") or {}
        if c.get("type") == "private" and "id" in c:
            chat = c
            break
    if chat is None:
        print("FAILED: nobody has messaged the bot yet.")
        print("Open your bot in Telegram, tap Start (or send it any message), then run this again.")
        return 1
    ok, res = call(token, "sendMessage", chat_id=chat["id"],
                   text=("Connected ✅\n"
                         f"Your chat ID is: {chat['id']}\n\n"
                         "Save it in GitHub as a secret named TELEGRAM_CHAT_ID, "
                         "then run the Telegram test once more."))
    if not ok:
        print(f"FAILED: could not reply in Telegram ({res}).")
        return 1
    print("Sent the chat ID privately in Telegram. Save it as the secret TELEGRAM_CHAT_ID.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
