import asyncio
import json
import os
import threading
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import requests
from desco import DescoPrepaid
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

load_dotenv()

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
LOW_BALANCE_LIMIT = 30.0
DB_FILE = Path("users_db.json")
DHAKA_TZ = ZoneInfo("Asia/Dhaka")
DESCO_BASE = "https://prepaid.desco.org.bd/api"

ASK_USER, ASK_PASS = range(2)


# --- Simple JSON Storage ---

def load_db() -> dict:
    return json.loads(DB_FILE.read_text()) if DB_FILE.exists() else {}


def save_db(data: dict) -> None:
    DB_FILE.write_text(json.dumps(data, indent=2))


def get_val(obj, *keys, default="N/A"):
    for k in keys:
        if isinstance(obj, dict) and k in obj and obj[k] is not None:
            return obj[k]
        if hasattr(obj, k) and getattr(obj, k) is not None:
            return getattr(obj, k)
    return default


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💰 Balance", callback_data="balance"),
            InlineKeyboardButton("💳 Recharges", callback_data="recharges"),
        ],
        [
            InlineKeyboardButton("📊 Daily Usage", callback_data="daily"),
            InlineKeyboardButton("⚡ Monthly Usage", callback_data="monthly"),
        ],
        [
            InlineKeyboardButton("📋 Meter Details", callback_data="meter"),
            InlineKeyboardButton("🚪 Logout", callback_data="logout"),
        ],
    ])


def fetch_daily_usage(username: str, password: str, acc_id, date_from: str, date_to: str) -> list:
    """Call DESCO's /accounts/{acc_id}/usage/daily endpoint directly."""
    s = requests.Session()
    s.get(f"{DESCO_BASE}/auth/csrf", timeout=15)
    xsrf = s.cookies.get("XSRF-TOKEN")
    headers = {"X-XSRF-TOKEN": unquote(xsrf)} if xsrf else {}

    login_resp = s.post(
        f"{DESCO_BASE}/auth/login",
        json={"username": username, "password": password},
        headers=headers,
        timeout=15,
    )
    login_resp.raise_for_status()

    resp = s.get(
        f"{DESCO_BASE}/accounts/{acc_id}/usage/daily",
        params={"dateFrom": date_from, "dateTo": date_to},
        headers={"Accept": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()

    if isinstance(payload, dict) and isinstance(payload.get("days"), list):
        return payload["days"]
    return payload if isinstance(payload, list) else []


def fetch_desco(username: str, password: str, action: str):
    client = DescoPrepaid(username, password)
    accounts = client.get_accounts()
    acc_id = get_val(accounts[0], "accountId", "account_id")

    if action == "verify":
        return acc_id
    if action == "balance":
        return client.get_balance(acc_id)
    if action == "recharges":
        return client.get_recharge_history(acc_id)
    if action == "monthly":
        return client.get_monthly_consumption(acc_id, year=datetime.now(DHAKA_TZ).year)
    if action == "meter":
        return client.get_customer_info(acc_id)
    if action == "daily":
        now = datetime.now(DHAKA_TZ)
        date_from = now.strftime("%Y-%m-01")
        date_to = now.strftime("%Y-%m-%d")
        return fetch_daily_usage(username, password, acc_id, date_from, date_to)


# --- Login Flow ---

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = str(update.effective_chat.id)
    db = load_db()

    if chat_id in db:
        await update.message.reply_text(
            "You're logged in. Choose an option:",
            reply_markup=menu_keyboard(),
        )
        return ConversationHandler.END

    await update.message.reply_text(
        "Welcome to DESCO Prepaid Bot.\nPlease enter your DESCO phone number or email:"
    )
    return ASK_USER


async def receive_username(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["username"] = update.message.text.strip()
    await update.message.reply_text(
        "Now enter your DESCO password (this message will be deleted immediately):"
    )
    return ASK_PASS


async def receive_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    chat_id = str(update.effective_chat.id)
    username = context.user_data.get("username", "")
    password = update.message.text.strip()

    try:
        await update.message.delete()
    except Exception:
        pass

    status_msg = await context.bot.send_message(chat_id=chat_id, text="🔐 Verifying DESCO login...")

    try:
        await asyncio.to_thread(fetch_desco, username, password, "verify")
    except Exception as e:
        await status_msg.edit_text(f"❌ Login failed: {e}\n\nSend /start to try again.")
        return ConversationHandler.END

    db = load_db()
    db[chat_id] = {"username": username, "password": password}
    save_db(db)

    await status_msg.edit_text(
        "✅ Login successful!\nYou will receive a daily report every morning at 6:00 AM (with < 30 Tk low-balance alerts).\n\nChoose an option:",
        reply_markup=menu_keyboard(),
    )
    return ConversationHandler.END


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Cancelled. Send /start to log in.")
    return ConversationHandler.END


# --- Button Handlers ---

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    chat_id = str(query.message.chat_id)
    db = load_db()
    user = db.get(chat_id)

    if not user:
        await query.edit_message_text("Session not found. Send /start to log in.")
        return

    action = query.data

    if action == "logout":
        db.pop(chat_id, None)
        save_db(db)
        await query.edit_message_text("🚪 Logged out and credentials removed. Send /start to log in again.")
        return

    await query.edit_message_text("⏳ Fetching data from DESCO...")

    try:
        if action == "balance":
            b = await asyncio.to_thread(fetch_desco, user["username"], user["password"], "balance")
            bal = float(get_val(b, "balance", default=0))
            month_tk = float(get_val(b, "currentMonthConsumedTaka", "current_month_consumption", default=0))
            reading_time = str(get_val(b, "readingTime", "balanceSnapshotAt"))
            meter_no = get_val(b, "meterNo", "meter_no")

            status = "⚠️ LOW BALANCE" if bal < LOW_BALANCE_LIMIT else "✅ OK"
            text = (
                f"💰 Balance: {bal:.2f} Tk ({status})\n"
                f"📅 This Month: {month_tk:.2f} Tk\n"
                f"🔌 Meter: {meter_no}\n"
                f"🕒 Snapshot: {reading_time}"
            )

        elif action == "recharges":
            rows = await asyncio.to_thread(fetch_desco, user["username"], user["password"], "recharges")
            lines = ["💳 Last 5 Recharges:"]
            for r in rows[:5]:
                dt = get_val(r, "recharge_date", "rechargeDate")
                total = get_val(r, "total_amount", "totalAmount")
                vat = get_val(r, "vat", "VAT")
                energy = get_val(r, "energy_amount", "energyAmount")
                lines.append(f"• {dt}\n  Total: {total} Tk | Energy: {energy} Tk | VAT: {vat} Tk")
            text = "\n".join(lines)

        elif action == "monthly":
            rows = await asyncio.to_thread(fetch_desco, user["username"], user["password"], "monthly")
            lines = [f"⚡ Monthly Usage ({datetime.now(DHAKA_TZ).year}):"]
            for r in rows:
                month = get_val(r, "month")
                tk = get_val(r, "consumed_taka", "consumedTaka", default=None)
                unit = get_val(r, "consumed_unit", "consumedUnit", default=None)
                if tk is not None:
                    lines.append(f"• {month}: {tk} Tk ({unit} kWh)")
            text = "\n".join(lines) if len(lines) > 1 else "No monthly usage data available."

        elif action == "daily":
            rows = await asyncio.to_thread(fetch_desco, user["username"], user["password"], "daily")
            month_label = datetime.now(DHAKA_TZ).strftime("%B %Y")
            lines = [f"📊 Daily Usage ({month_label}):"]
            for r in rows:
                dt = str(r.get("date", "N/A"))[:10]
                tk = r.get("dailyConsumedTaka")
                unit = r.get("dailyConsumedUnit")
                if tk is not None or unit is not None:
                    tk_str = f"{tk:.2f} Tk" if tk is not None else "N/A"
                    unit_str = f"{unit:.2f} kWh" if unit is not None else "N/A"
                    lines.append(f"• {dt}: {tk_str} | {unit_str}")
                else:
                    lines.append(f"• {dt}: Reading gap (N/A)")
            text = "\n".join(lines) if len(lines) > 1 else f"No daily usage data found for {month_label}."

        elif action == "meter":
            info = await asyncio.to_thread(fetch_desco, user["username"], user["password"], "meter")
            text = (
                "📋 Meter Details:\n"
                f"Name: {get_val(info, 'customerName', 'customer_name')}\n"
                f"Account No: {get_val(info, 'accountNo', 'account_no')}\n"
                f"Meter No: {get_val(info, 'meterNo', 'meter_no')}\n"
                f"Phase: {get_val(info, 'phaseType', 'phase_type')}\n"
                f"Sanction Load: {get_val(info, 'sanctionLoad', 'sanction_load')} kW\n"
                f"Tariff: {get_val(info, 'tariffSolution', 'tariff_solution')}\n"
                f"Feeder / S&D: {get_val(info, 'feederName', 'feeder_name')} / {get_val(info, 'sdName', 'sd_name')}\n"
                f"Address: {get_val(info, 'installationAddress', 'installation_address')}"
            )
        else:
            text = "Unknown option."

    except Exception as e:
        text = f"❌ Error: {e}"

    await query.edit_message_text(text=text, reply_markup=menu_keyboard())


# --- Daily 6:00 AM Morning Report ---

async def send_daily_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    db = load_db()
    now = datetime.now(DHAKA_TZ)
    today_str = now.strftime("%Y-%m-%d")
    yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    two_days_ago = (now - timedelta(days=2)).strftime("%Y-%m-%d")

    for chat_id, user in list(db.items()):
        try:
            def fetch_all():
                client = DescoPrepaid(user["username"], user["password"])
                acc_id = get_val(client.get_accounts()[0], "accountId", "account_id")
                balance = client.get_balance(acc_id)
                recharges = client.get_recharge_history(acc_id)
                daily = fetch_daily_usage(user["username"], user["password"], acc_id, two_days_ago, today_str)
                return balance, recharges, daily

            b, recharges, daily = await asyncio.to_thread(fetch_all)

            bal = float(get_val(b, "balance", default=0))
            reading_time = str(get_val(b, "readingTime", "balanceSnapshotAt", default=today_str))[:10]

            yesterday_text = "N/A"
            if daily:
                match = next(
                    (r for r in daily if str(r.get("date", ""))[:10] == yesterday_str),
                    daily[-1],
                )
                tk = match.get("dailyConsumedTaka")
                unit = match.get("dailyConsumedUnit")
                if tk is not None and unit is not None:
                    yesterday_text = f"{tk:.2f} Tk ({unit:.2f} kWh)"
                elif tk is not None:
                    yesterday_text = f"{tk:.2f} Tk"
                elif unit is not None:
                    yesterday_text = f"{unit:.2f} kWh"

            if recharges:
                last_r = recharges[0]
                r_date = str(get_val(last_r, "recharge_date", "rechargeDate"))[:10]
                r_amt = get_val(last_r, "total_amount", "totalAmount")
                last_recharge_text = f"{r_date} ({r_amt} Tk)"
            else:
                last_recharge_text = "N/A"

            msg = (
                f"Date: {reading_time}\n"
                f"Balance: {bal:.2f} Tk\n"
                f"Yesterday usage: {yesterday_text}\n"
                f"Last recharge date (amount): {last_recharge_text}"
            )

            if bal < LOW_BALANCE_LIMIT:
                msg = f"⚠️ LOW BALANCE ALERT (below {LOW_BALANCE_LIMIT:.0f} Tk)\n\n" + msg

            await context.bot.send_message(
                chat_id=int(chat_id),
                text=msg,
                reply_markup=menu_keyboard(),
            )
        except Exception as e:
            print(f"[Daily report failed for {chat_id}] {e}")


# --- Tiny Web Server Required by Render Free Tier ---

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
        
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def main() -> None:
    threading.Thread(target=start_health_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start_cmd)],
        states={
            ASK_USER: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_username)],
            ASK_PASS: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_password)],
        },
        fallbacks=[CommandHandler("cancel", cancel_cmd)],
    )

    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button_handler))

    app.job_queue.run_daily(
        send_daily_report,
        time=time(hour=6, minute=0, tzinfo=DHAKA_TZ),
    )

    print("DESCO Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()