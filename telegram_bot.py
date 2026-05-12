import logging
import asyncio
import threading
import os
import time
from datetime import datetime

import telebot
from telebot import types

# These are set via init_telegram_bot()
db = None
app = None
Proxy = None

BOT_TOKEN = os.environ.get('BOT_TOKEN', 'YOUR_BOT_TOKEN_HERE')
ADMIN_CHAT_ID = os.environ.get('ADMIN_CHAT_ID', 'YOUR_ADMIN_CHAT_ID_HERE')

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)


def init_telegram_bot(database, flask_app, proxy_model):
    global db, app, Proxy
    db = database
    app = flask_app
    Proxy = proxy_model


class TelegramProxyBot:
    def __init__(self):
        self.is_checking = False

    def setup_handlers(self):
        @bot.message_handler(commands=['start', 'help'])
        def send_welcome(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                bot.reply_to(message, "❌ Unauthorized.")
                return
            help_text = (
                "🤖 *Proxy Manager Bot*\n\n"
                "*Commands:*\n"
                "/status — Proxy statistics\n"
                "/check — Manually check all proxies\n"
                "/working — Top 20 working proxies\n"
                "/failed — Recent failed proxies\n"
                "/clear\\_failed — Remove failed proxies\n"
                "/delete [days] — Delete old proxies (default 7)\n"
                "/clear\\_all — Wipe entire proxy database\n\n"
                "*To add proxies:* send a `.txt` file (one proxy per line)\n"
                "Formats: `ip:port`, `http://ip:port`, `socks4://`, `socks5://`\n\n"
                "✅ Auto-checks every 5 hours"
            )
            bot.reply_to(message, help_text, parse_mode='Markdown')

        @bot.message_handler(commands=['status'])
        def get_status(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            with app.app_context():
                total = Proxy.query.count()
                working = Proxy.query.filter_by(is_working=True).count()
                failed = Proxy.query.filter_by(is_working=False).count()
                rate = (working / total * 100) if total > 0 else 0
                text = (
                    f"📊 *Proxy Status*\n\n"
                    f"• Total: {total}\n"
                    f"• Working: {working} ✅\n"
                    f"• Failed: {failed} ❌\n"
                    f"• Success Rate: {rate:.1f}%\n"
                    f"• Checked: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"• Checker: {'Running' if self.is_checking else 'Idle'}"
                )
                bot.reply_to(message, text, parse_mode='Markdown')

        @bot.message_handler(commands=['check'])
        def manual_check(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            if self.is_checking:
                bot.reply_to(message, "⏳ Check already in progress…")
                return
            bot.reply_to(message, "🔄 Starting manual proxy check…")
            threading.Thread(target=self.check_proxies_async, args=(message.chat.id,), daemon=True).start()

        @bot.message_handler(commands=['working'])
        def get_working(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            with app.app_context():
                proxies = Proxy.query.filter_by(is_working=True).order_by(Proxy.response_time.asc()).limit(20).all()
                if not proxies:
                    bot.reply_to(message, "❌ No working proxies.")
                    return
                text = "✅ *Top 20 Working Proxies:*\n\n"
                for i, p in enumerate(proxies, 1):
                    rt = f"{p.response_time:.2f}s" if p.response_time else "?"
                    text += f"{i}. `{p.proxy_string}` ({p.proxy_type})\n   ⚡ {rt} | 📊 {p.success_rate:.1f}%\n\n"
                bot.reply_to(message, text, parse_mode='Markdown')

        @bot.message_handler(commands=['failed'])
        def get_failed(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            with app.app_context():
                proxies = Proxy.query.filter_by(is_working=False).limit(10).all()
                if not proxies:
                    bot.reply_to(message, "✅ No failed proxies!")
                    return
                text = "❌ *Recent Failed Proxies:*\n\n"
                for i, p in enumerate(proxies, 1):
                    text += f"{i}. `{p.proxy_string}` ({p.proxy_type})\n   📊 {p.success_rate:.1f}% success\n\n"
                bot.reply_to(message, text, parse_mode='Markdown')

        @bot.message_handler(commands=['clear_failed'])
        def clear_failed(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            with app.app_context():
                count = Proxy.query.filter_by(is_working=False).count()
                Proxy.query.filter_by(is_working=False).delete()
                db.session.commit()
                bot.reply_to(message, f"🗑️ Removed {count} failed proxies.")

        @bot.message_handler(commands=['clear_all'])
        def clear_all(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            with app.app_context():
                count = Proxy.query.count()
                Proxy.query.delete()
                db.session.commit()
                bot.reply_to(
                    message,
                    f"🗑️ *All {count} proxies deleted.*\nDatabase is empty. Send a `.txt` file to import new proxies.",
                    parse_mode='Markdown'
                )

        @bot.message_handler(commands=['delete'])
        def delete_old(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                return
            try:
                parts = message.text.split()
                days = int(parts[1]) if len(parts) > 1 else 7
                from datetime import timedelta
                with app.app_context():
                    cutoff = datetime.utcnow() - timedelta(days=days)
                    working = Proxy.query.filter_by(is_working=True).all()
                    with open('workingproxy.txt', 'w') as f:
                        for p in working:
                            f.write(f"{p.proxy_string}\n")
                    old = Proxy.query.filter(Proxy.last_checked < cutoff).all()
                    deleted = len(old)
                    for p in old:
                        db.session.delete(p)
                    db.session.commit()
                    remaining = Proxy.query.count()
                    bot.reply_to(
                        message,
                        f"🗑️ Deleted {deleted} proxies older than {days} days.\n"
                        f"Saved {len(working)} working proxies to `workingproxy.txt`.\n"
                        f"Remaining: {remaining}",
                        parse_mode='Markdown'
                    )
            except ValueError:
                bot.reply_to(message, "❌ Usage: `/delete [days]` — e.g. `/delete 7`", parse_mode='Markdown')
            except Exception as e:
                bot.reply_to(message, f"❌ Error: {e}")

        @bot.message_handler(content_types=['document'])
        def handle_file(message):
            if str(message.chat.id) != str(ADMIN_CHAT_ID):
                bot.reply_to(message, "❌ Unauthorized.")
                return
            if not message.document.file_name.endswith('.txt'):
                bot.reply_to(message, "❌ Please send a `.txt` file.")
                return
            try:
                from proxy_manager import proxy_manager
                file_info = bot.get_file(message.document.file_id)
                downloaded = bot.download_file(file_info.file_path)
                text_content = downloaded.decode('utf-8', errors='ignore')
                bot.reply_to(message, "📥 Processing proxy file…")
                with app.app_context():
                    result = proxy_manager.add_proxies_from_text(text_content)
                if 'error' in result:
                    bot.reply_to(message, f"❌ Error: {result['error']}")
                    return
                reply = (
                    f"📊 *Import Results:*\n"
                    f"✅ Added: {result['added']}\n"
                    f"❌ Failed: {result['failed']}\n"
                    f"🔄 Duplicates: {result['duplicates']}\n"
                    f"📝 Processed: {result['total_processed']}\n\n"
                    f"🔄 Starting proxy check…"
                )
                bot.reply_to(message, reply, parse_mode='Markdown')
                if result['added'] > 0:
                    threading.Thread(
                        target=self.check_proxies_async,
                        args=(message.chat.id,),
                        daemon=True
                    ).start()
            except Exception as e:
                bot.reply_to(message, f"❌ Error processing file: {e}")

    def check_proxies_async(self, chat_id):
        try:
            self.is_checking = True
            bot.send_message(chat_id, "🔄 Checking proxies… this may take a while.")
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            from proxy_manager import proxy_manager
            with app.app_context():
                loop.run_until_complete(proxy_manager.update_proxy_status())

            with app.app_context():
                total = Proxy.query.count()
                working = Proxy.query.filter_by(is_working=True).count()
                rate = (working / total * 100) if total > 0 else 0
                bot.send_message(
                    chat_id,
                    f"✅ *Proxy Check Complete*\n\n"
                    f"• Total: {total}\n"
                    f"• Working: {working}\n"
                    f"• Success Rate: {rate:.1f}%\n"
                    f"• Done at: {datetime.now().strftime('%H:%M:%S')}",
                    parse_mode='Markdown'
                )
        except Exception as e:
            try:
                bot.send_message(chat_id, f"❌ Error during check: {e}")
            except Exception:
                pass
        finally:
            self.is_checking = False

    def send_notification(self, message_text):
        if not ADMIN_CHAT_ID or ADMIN_CHAT_ID == 'YOUR_ADMIN_CHAT_ID_HERE':
            return
        try:
            bot.send_message(ADMIN_CHAT_ID, message_text, parse_mode='Markdown')
        except Exception as e:
            logging.error(f"Telegram notification failed: {e}")

    def start_bot(self):
        if BOT_TOKEN == 'YOUR_BOT_TOKEN_HERE':
            logging.warning("BOT_TOKEN not set — Telegram bot disabled.")
            return

        self.setup_handlers()

        try:
            bot.remove_webhook()
            bot.delete_webhook(drop_pending_updates=True)
            try:
                bot.get_updates(offset=-1, timeout=1)
            except Exception:
                pass
            self.send_notification("🤖 *ViewMain Bot Started!*\n\nReady to manage proxies.")
        except Exception as e:
            logging.warning(f"Bot startup warning: {e}")

        while True:
            try:
                logging.info("Starting Telegram bot polling…")
                bot.infinity_polling(none_stop=True, timeout=30, long_polling_timeout=30)
            except Exception as e:
                logging.error(f"Bot polling error: {e}")
                if "409" in str(e) or "Conflict" in str(e):
                    logging.warning("Bot conflict — waiting 60s…")
                    time.sleep(60)
                    try:
                        bot.delete_webhook(drop_pending_updates=True)
                        bot.get_updates(offset=-1, timeout=1)
                    except Exception:
                        pass
                else:
                    time.sleep(10)


telegram_bot = TelegramProxyBot()
