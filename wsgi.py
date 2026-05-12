"""
Gunicorn entry point for Render / production.
Runs create_app() to init DB + Telegram bot, then exposes `application`.
"""
import threading
import time
import os

from main import create_app, telegram_bot, self_ping

application = create_app()


def _start_bot():
    while True:
        try:
            telegram_bot.start_bot()
        except Exception as e:
            print(f"Bot error: {e}")
            time.sleep(30)


def _delayed_ping():
    time.sleep(60)
    self_ping()


# Start Telegram bot + initial ping in background threads
threading.Thread(target=_start_bot, daemon=True).start()
threading.Thread(target=_delayed_ping, daemon=True).start()
