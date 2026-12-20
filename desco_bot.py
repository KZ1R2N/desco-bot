import asyncio
import json
import os
import threading
from datetime import datetime, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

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


def record_snapshot(chat_id: str, balance: float, month_tk: float, reading_time: str) -> None:
    db = load_db()
    if chat_id not in db:
        return
    day = str(reading_time)[:10] if reading_time != "N/A" else datetime.now(DHAKA_TZ).strftime("%Y-%m-%d")
    db[chat_id].setdefault("history", {})[day] = {
        "balance": float(balance),
        "month_tk": float(month_tk),
        "recorded_at": str(reading_time),
    }
    save_db(db)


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
    db[chat_id] = {
        "username": username,
        "password": password,
        "history": {},
    }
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

            record_snapshot(chat_id, bal, month_tk, reading_time)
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
            history = user.get("history", {})
            days = sorted(history.keys())
            if len(days) < 2:
                text = (
                    "📊 Not enough daily snapshots yet.\n"
                    "Tap Balance once a day (or wait for the 6:00 AM report) and daily usage will appear starting tomorrow."
                )
            else:
                lines = ["📊 Recent Daily Usage:"]
                for prev_day, curr_day in zip(days[-8:-1], days[-7:]):
                    prev_m = history[prev_day].get("month_tk")
                    curr_m = history[curr_day].get("month_tk")
                    if prev_m is not None and curr_m is not None and prev_day[:7] == curr_day[:7]:
                        used = max(0.0, float(curr_m) - float(prev_m))
                    else:
                        used = max(0.0, float(history[prev_day]["balance"]) - float(history[curr_day]["balance"]))
                    lines.append(f"• {curr_day}: {used:.2f} Tk used (Bal: {history[curr_day]['balance']:.2f} Tk)")
                text = "\n".join(lines)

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
    changed = False

    for chat_id, user in list(db.items()):
        try:
            def fetch_all():
                client = DescoPrepaid(user["username"], user["password"])
                acc_id = get_val(client.get_accounts()[0], "accountId", "account_id")
                balance = client.get_balance(acc_id)
                recharges = client.get_recharge_history(acc_id)
                monthly = client.get_monthly_consumption(acc_id, year=datetime.now(DHAKA_TZ).year)
                return balance, recharges, monthly

            b, recharges, monthly = await asyncio.to_thread(fetch_all)

            bal = float(get_val(b, "balance", default=0))
            month_tk = float(get_val(b, "currentMonthConsumedTaka", "current_month_consumption", default=0))
            reading_time = str(get_val(b, "readingTime", "balanceSnapshotAt", default=datetime.now(DHAKA_TZ).strftime("%Y-%m-%d")))
            today_str = reading_time[:10]

            # Average Tk per kWh from most recent completed month
            rate_per_unit = None
            for row in reversed(monthly or []):
                tk = get_val(row, "consumed_taka", "consumedTaka", default=None)
                unit = get_val(row, "consumed_unit", "consumedUnit", default=None)
                if tk and unit and float(unit) > 0:
                    rate_per_unit = float(tk) / float(unit)
                    break

            history = user.setdefault("history", {})
            prev_days = [d for d in sorted(history.keys()) if d < today_str]
            yesterday_text = "N/A (available tomorrow)"

            if prev_days:
                prev = history[prev_days[-1]]
                prev_month_tk = prev.get("month_tk")
                if prev_month_tk is not None and prev_days[-1][:7] == today_str[:7]:
                    used_tk = max(0.0, month_tk - float(prev_month_tk))
                else:
                    used_tk = max(0.0, float(prev["balance"]) - bal)

                if rate_per_unit:
                    est_units = used_tk / rate_per_unit
                    yesterday_text = f"{used_tk:.2f} Tk (~{est_units:.2f} kWh est.)"
                else:
                    yesterday_text = f"{used_tk:.2f} Tk"

            history[today_str] = {
                "balance": bal,
                "month_tk": month_tk,
                "recorded_at": reading_time,
            }
            changed = True

            if recharges:
                last_r = recharges[0]
                r_date = str(get_val(last_r, "recharge_date", "rechargeDate"))[:10]
                r_amt = get_val(last_r, "total_amount", "totalAmount")
                last_recharge_text = f"{r_date} ({r_amt} Tk)"
            else:
                last_recharge_text = "N/A"

            msg = (
                f"Date: {today_str}\n"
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

    if changed:
        save_db(db)


# --- Tiny Web Server Required by Render Free Tier ---

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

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

    # Send daily report every morning at 6:00 AM Bangladesh Time
    app.job_queue.run_daily(
        send_daily_report,
        time=time(hour=6, minute=0, tzinfo=DHAKA_TZ),
    )

    print("DESCO Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()