import asyncio
import base64
import io
import json
import logging
import os
import re
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import qrcode
from cryptography.hazmat.primitives.asymmetric import ec
from curl_cffi import requests as curl_requests
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from twocaptcha import TwoCaptcha

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cineplex_bot")

BOT_TOKEN = os.environ["CINEPLEX_BOT_TOKEN"]
TWOCAPTCHA_KEY = os.environ["TWOCAPTCHA_API_KEY"]
INITIATE_ACTION = os.getenv(
    "CHECKOUT_INITIATE_ACTION", "40d1e4177e75ccb5194f0f982e3409b6a35b4d4fe3"
)

ORG_ID = "0ab00001-0000-0000-0000-000000000001"
TURNSTILE_SITEKEY = "0x4AAAAAAFTbcmPmXHqIL5l5"
BASE_WEB = "https://starcineplex.com"
BASE_API = "https://api.kichole.com"
DHAKA_TZ = timezone(timedelta(hours=6))
MAX_SEATS_PER_ORDER = 10
CAPTCHA_TIMEOUT_SEC = 130
DB_FILE = Path("cineplex_users.json")


def load_db() -> dict:
    return json.loads(DB_FILE.read_text()) if DB_FILE.exists() else {}


def save_db(data: dict) -> None:
    DB_FILE.write_text(json.dumps(data, indent=2))


def b64url_uint(val: int) -> str:
    raw = val.to_bytes(32, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def format_http_error(label: str, resp) -> str:
    body = resp.text or ""
    if (
        "cf-error-details" in body
        or "Attention Required! | Cloudflare" in body
        or "Sorry, you have been blocked" in body
    ):
        ray_match = re.search(
            r"Cloudflare Ray ID:\s*<strong[^>]*>([^<]+)</strong>", body, re.I
        )
        ray = f" (Ray ID: {ray_match.group(1).strip()})" if ray_match else ""
        return f"{label} ({resp.status_code}): Blocked by Cloudflare WAF{ray}"
    snippet = re.sub(r"\s+", " ", body).strip()[:300]
    return f"{label} ({resp.status_code}): {snippet}"


def safe_error_text(err: Exception, limit: int = 500) -> str:
    text = re.sub(r"\s+", " ", str(err)).strip()
    return text[:limit] + ("..." if len(text) > limit else "")


class StarCineplexClient:
    def __init__(self):
        # curl_cffi manages matching Chrome TLS, HTTP/2, User-Agent, and sec-ch-ua
        self.s = curl_requests.Session(impersonate="chrome")
        self.solver = TwoCaptcha(
            TWOCAPTCHA_KEY,
            defaultTimeout=120,
            pollingInterval=5,
        )
        self.access_token = None
        self.read_token = None

        # Ephemeral EC P-256 keypair for DPoP headers
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        pub_nums = self.private_key.public_key().public_numbers()
        self.public_jwk = {
            "kty": "EC",
            "crv": "P-256",
            "x": b64url_uint(pub_nums.x),
            "y": b64url_uint(pub_nums.y),
        }

    def make_dpop(self, method: str, url: str) -> str:
        payload = {
            "jti": str(uuid.uuid4()),
            "htm": method.upper(),
            "htu": url,
            "iat": int(time.time()),
        }
        headers = {"typ": "dpop+jwt", "alg": "ES256", "jwk": self.public_jwk}
        return jwt.encode(payload, self.private_key, algorithm="ES256", headers=headers)

    def solve_turnstile(self, page_url: str, action: str | None = None) -> str:
        kwargs = {
            "sitekey": TURNSTILE_SITEKEY,
            "url": page_url,
        }
        if action:
            kwargs["action"] = action

        logger.info("Requesting 2Captcha Turnstile solve for %s (action=%s)", page_url, action)
        result = self.solver.turnstile(**kwargs)
        logger.info("2Captcha Turnstile solved successfully")

        return result["code"]

    def refresh_tokens(self):
        same_origin_headers = {
            "Accept": "application/json",
            "Origin": BASE_WEB,
            "Referer": f"{BASE_WEB}/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }

        r1 = self.s.get(
            f"{BASE_WEB}/api/auth/token",
            headers={**same_origin_headers, "Accept": "*/*"},
            timeout=15,
        )
        if not r1.ok:
            raise RuntimeError(format_http_error("Token fetch failed", r1))
        self.access_token = r1.json()["accessToken"]

        r2 = self.s.post(
            f"{BASE_WEB}/api/read-token",
            json={"visitorId": None},
            headers={**same_origin_headers, "Content-Type": "application/json"},
            timeout=15,
        )
        if not r2.ok:
            raise RuntimeError(format_http_error("Read-token fetch failed", r2))
        self.read_token = r2.json()["token"]

    def login(self, email: str, password: str):
        warm = self.s.get(f"{BASE_WEB}/login", timeout=15)
        if not warm.ok:
            raise RuntimeError(format_http_error("Login page blocked", warm))

        token = self.solve_turnstile(f"{BASE_WEB}/login", action="sign-in")

        resp = self.s.post(
            f"{BASE_WEB}/api/auth/password/sign-in",
            json={
                "email": email.strip(),
                "password": password.strip(),
                "turnstileToken": token,
                "returnTo": "/",
            },
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": BASE_WEB,
                "Referer": f"{BASE_WEB}/login",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            },
            timeout=20,
        )
        if not resp.ok:
            raise RuntimeError(format_http_error("Login failed", resp))

        self.refresh_tokens()

    def api_headers(self, dpop_method: str | None = None, dpop_url: str | None = None) -> dict:
        h = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": BASE_WEB,
            "Referer": f"{BASE_WEB}/",
            "X-KC-Read": self.read_token or "",
        }
        if self.access_token:
            h["Authorization"] = f"Bearer {self.access_token}"
        if dpop_method and dpop_url:
            h["DPoP"] = self.make_dpop(dpop_method, dpop_url)
        return h

    def get_now_showing_movies(self) -> list:
        if not self.read_token:
            self.refresh_tokens()
        r = self.s.get(
            f"{BASE_API}/catalog/api/movies",
            params={"listing": "active", "orgId": ORG_ID},
            headers=self.api_headers(),
            timeout=15,
        )
        if not r.ok:
            raise RuntimeError(format_http_error("Movies fetch failed", r))
        return [m for m in r.json() if m.get("isNowShowing")]

    def get_venues_map(self) -> dict:
        r = self.s.get(
            f"{BASE_API}/catalog/api/venues",
            headers=self.api_headers(),
            timeout=15,
        )
        if not r.ok:
            raise RuntimeError(format_http_error("Venues fetch failed", r))
        return {v["id"]: v["name"]["en"] for v in r.json()}

    def get_shows_for_movie(self, movie_id: str) -> list:
        r = self.s.get(
            f"{BASE_API}/inventory/api/shows",
            params={"movieId": movie_id},
            headers=self.api_headers(),
            timeout=15,
        )
        if not r.ok:
            raise RuntimeError(format_http_error("Shows fetch failed", r))

        now = datetime.now(DHAKA_TZ)
        today_str = now.strftime("%Y-%m-%d")
        now_time_str = now.strftime("%H:%M")

        upcoming = []
        for sh in r.json():
            if sh.get("status") != "Selling" or sh.get("availableSeats", 0) <= 0:
                continue
            sh_date = sh.get("date", "")
            sh_time = sh.get("time", "")
            if sh_date > today_str or (sh_date == today_str and sh_time > now_time_str):
                upcoming.append(sh)

        upcoming.sort(key=lambda s: (s.get("date", ""), s.get("time", "")))
        return upcoming

    def get_availability(self, show_id: str) -> dict:
        r = self.s.get(
            f"{BASE_API}/inventory/api/shows/{show_id}/availability",
            headers=self.api_headers(),
            timeout=15,
        )
        if not r.ok:
            raise RuntimeError(format_http_error("Availability fetch failed", r))
        return r.json()

    def get_show_details(self, show_id: str) -> dict:
        r = self.s.get(
            f"{BASE_API}/inventory/api/shows/{show_id}",
            headers=self.api_headers(),
            timeout=15,
        )
        if not r.ok:
            raise RuntimeError(format_http_error("Show details fetch failed", r))
        return r.json()

    def lock_and_initiate_banglaqr(
        self, show_id: str, seat_ids: list[str], total_paisa: int, phone: str
    ) -> dict:
        self.refresh_tokens()
        ticket_id = str(uuid.uuid4())

        # 1. Solve Turnstile for seat-hold
        ts_token = self.solve_turnstile(f"{BASE_WEB}/shows/{show_id}/seats", action="seat-hold")

        # 2. Lock seats
        lock_url = f"{BASE_API}/inventory/api/shows/{show_id}/lock-seats"
        lock_resp = self.s.post(
            lock_url,
            json={
                "ticketId": ticket_id,
                "bookingId": ticket_id,
                "seatIds": seat_ids,
                "turnstileToken": ts_token,
            },
            headers=self.api_headers("POST", lock_url),
            timeout=20,
        )
        if not lock_resp.ok:
            raise RuntimeError(format_http_error("Lock seats failed", lock_resp))

        # 3. Extend lock for checkout
        ext_url = f"{BASE_API}/inventory/api/shows/{show_id}/extend-lock"
        ext_resp = self.s.post(
            ext_url,
            json={"ticketId": ticket_id, "seatIds": seat_ids},
            headers=self.api_headers("POST", ext_url),
            timeout=15,
        )
        if not ext_resp.ok:
            raise RuntimeError(format_http_error("Extend lock failed", ext_resp))

        # 4. Initiate Bangla QR payment via Next.js checkout action
        init_url = f"{BASE_API}/ticketing/api/payments/initiate"
        device_proof = self.make_dpop("POST", init_url)
        action_payload = [{
            "showId": show_id,
            "seatIds": seat_ids,
            "lockTicketId": ticket_id,
            "psp": "sslcommerz-banglaqr",
            "termsAccepted": True,
            "termsVersion": 2,
            "typedPhone": phone.strip(),
            "shownTotalPaisa": total_paisa,
            "lang": "en",
            "food": [],
            "deviceProof": device_proof,
            "waitingRoomAdmissionToken": None,
            "waitingRoomDeviceToken": None,
        }]
        chk_resp = self.s.post(
            f"{BASE_WEB}/checkout?lang=en",
            data=json.dumps(action_payload),
            headers={
                "Accept": "text/x-component",
                "Content-Type": "text/plain;charset=UTF-8",
                "Origin": BASE_WEB,
                "Referer": f"{BASE_WEB}/checkout?lang=en",
                "next-action": INITIATE_ACTION,
            },
            timeout=20,
        )
        if not chk_resp.ok:
            raise RuntimeError(format_http_error("Checkout failed", chk_resp))

        init_data = {}
        for line in chk_resp.text.splitlines():
            if line.startswith("1:"):
                init_data = json.loads(line[2:])
                break

        if not init_data.get("ok"):
            raise RuntimeError(f"Checkout initiation failed: {init_data}")

        txn_id = init_data["txnId"]
        checkout_url = init_data["checkoutUrl"]

        # 5. Fetch Bangla QR payload
        qr_url = f"{BASE_API}/ticketing/api/payments/banglaqr/{txn_id}"
        qr_resp = self.s.get(qr_url, headers=self.api_headers("GET", qr_url), timeout=15)
        if not qr_resp.ok:
            raise RuntimeError(format_http_error("QR fetch failed", qr_resp))
        qr_data = qr_resp.json()

        return {
            "txnId": txn_id,
            "checkoutUrl": checkout_url,
            "qrPayload": qr_data.get("qrPayload"),
            "payByUtc": qr_data.get("payByUtc"),
            "amountTk": qr_data.get("amountPaisa", total_paisa) / 100,
        }


# --- Best Seat Picker: Top/Back Row Middle & Together First ---

def pick_best_seats(seats: list[dict], count: int) -> tuple[list[dict], bool, dict[str, int]]:
    by_row = defaultdict(list)
    all_cols_by_row = defaultdict(list)

    for s in seats:
        all_cols_by_row[s["row"]].append(s["column"])
        if s.get("status") == "Available" and not s.get("wheelchair"):
            by_row[s["row"]].append(s)

    sorted_rows = sorted(all_cols_by_row.keys(), key=lambda r: (len(r), r), reverse=True)
    row_rank_from_top = {row: idx + 1 for idx, row in enumerate(sorted_rows)}

    for row in sorted_rows:
        avail = sorted(by_row.get(row, []), key=lambda s: s["column"])
        if len(avail) < count:
            continue

        row_cols = all_cols_by_row[row]
        row_center = (min(row_cols) + max(row_cols)) / 2.0

        blocks = []
        for i in range(len(avail) - count + 1):
            chunk = avail[i : i + count]
            is_contiguous = all(
                chunk[j + 1]["column"] - chunk[j]["column"] == 1 for j in range(count - 1)
            )
            if is_contiguous:
                block_center = sum(s["column"] for s in chunk) / count
                blocks.append((abs(block_center - row_center), chunk))

        if blocks:
            blocks.sort(key=lambda x: x[0])
            return blocks[0][1], True, row_rank_from_top

    fallback = []
    for row in sorted_rows:
        row_cols = all_cols_by_row[row]
        row_center = (min(row_cols) + max(row_cols)) / 2.0
        avail = sorted(by_row.get(row, []), key=lambda s: abs(s["column"] - row_center))
        for s in avail:
            fallback.append(s)
            if len(fallback) == count:
                return fallback, False, row_rank_from_top

    return [], False, row_rank_from_top


def format_seat_details(chosen: list[dict], together: bool, row_rank_map: dict[str, int]) -> str:
    seat_ids = [s["seatId"] for s in chosen]
    total_rows = len(row_rank_map)

    if together:
        row = chosen[0]["row"]
        rank = row_rank_map[row]
        together_note = " (Together ✅)" if len(chosen) > 1 else ""
        return (
            f"Seats: {', '.join(seat_ids)}{together_note}\n"
            f"📍 Row {rank} of {total_rows} from top (Row {row})"
        )

    per_seat = [f"{s['seatId']} (Row {row_rank_map[s['row']]} from top)" for s in chosen]
    return (
        f"Seats: {', '.join(per_seat)}\n"
        f"⚠️ Split — not enough adjacent seats in one row"
    )


def make_qr_png(payload: str) -> io.BytesIO:
    img = qrcode.make(payload)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


# --- Per-User Session & State ---

CLIENTS: dict[str, StarCineplexClient] = {}
USER_STATE: dict[str, dict] = {}


def get_client(chat_id: str) -> StarCineplexClient:
    if chat_id not in CLIENTS:
        CLIENTS[chat_id] = StarCineplexClient()
    return CLIENTS[chat_id]


async def show_movies_menu(chat_id: str, status_msg):
    client = get_client(chat_id)
    movies = await asyncio.to_thread(client.get_now_showing_movies)
    if not movies:
        await status_msg.edit_text("No active Now Showing movies found.")
        return

    buttons = [
        [InlineKeyboardButton(m["title"]["en"], callback_data=f"movie:{m['id']}")]
        for m in movies[:15]
    ]
    buttons.append([InlineKeyboardButton("🚪 Logout", callback_data="logout")])
    await status_msg.edit_text("🎬 Select a movie:", reply_markup=InlineKeyboardMarkup(buttons))


# --- Telegram Bot Handlers ---

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    db = load_db()

    if chat_id not in db:
        USER_STATE[chat_id] = {"step": "email"}
        await update.message.reply_text(
            "🎬 Welcome to Star Cineplex Bot.\n"
            "Please enter your Star Cineplex email:"
        )
        return

    USER_STATE.pop(chat_id, None)
    user = db[chat_id]
    client = get_client(chat_id)
    msg = await update.message.reply_text("🎬 Loading Now Showing movies...")

    try:
        if not client.access_token:
            await msg.edit_text("🔐 Logging into Star Cineplex (solving Turnstile via 2Captcha)...")
            await asyncio.wait_for(
                asyncio.to_thread(client.login, user["email"], user["password"]),
                timeout=CAPTCHA_TIMEOUT_SEC,
            )
        await show_movies_menu(chat_id, msg)
    except asyncio.TimeoutError:
        logger.error("Login/2Captcha timed out for chat_id=%s", chat_id)
        CLIENTS.pop(chat_id, None)
        await msg.edit_text(
            "⏳ 2Captcha timed out after 130s. Please send /start to try again."
        )
    except Exception as e:
        logger.exception("Error in start_cmd for chat_id=%s", chat_id)
        CLIENTS.pop(chat_id, None)
        await msg.edit_text(
            f"❌ Error: {safe_error_text(e)}\n\nSend /logout to reset credentials or /start to retry."
        )


async def logout_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    db = load_db()
    db.pop(chat_id, None)
    save_db(db)
    CLIENTS.pop(chat_id, None)
    USER_STATE.pop(chat_id, None)
    await update.message.reply_text("🚪 Logged out and credentials removed. Send /start to log in again.")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = str(q.message.chat_id)
    data = q.data

    if data == "noop":
        return

    if data == "logout":
        db = load_db()
        db.pop(chat_id, None)
        save_db(db)
        CLIENTS.pop(chat_id, None)
        USER_STATE.pop(chat_id, None)
        await q.edit_message_text("🚪 Logged out and credentials removed. Send /start to log in again.")
        return

    db = load_db()
    if chat_id not in db:
        await q.edit_message_text("Session not found. Send /start to log in.")
        return

    client = get_client(chat_id)

    try:
        if data.startswith("movie:"):
            movie_id = data.split(":", 1)[1]
            await q.edit_message_text("⏳ Loading upcoming dates...")
            shows = await asyncio.to_thread(client.get_shows_for_movie, movie_id)

            if not shows:
                await q.edit_message_text("No upcoming shows with available seats right now.")
                return

            dates = sorted({sh["date"] for sh in shows})
            USER_STATE[chat_id] = {"movie_id": movie_id, "shows": shows}

            buttons = [[InlineKeyboardButton(f"📅 {d}", callback_data=f"date:{d}")] for d in dates]
            await q.edit_message_text("📅 Select a date:", reply_markup=InlineKeyboardMarkup(buttons))

        elif data.startswith("date:"):
            chosen_date = data.split(":", 1)[1]
            state = USER_STATE.get(chat_id, {})
            date_shows = [sh for sh in state.get("shows", []) if sh["date"] == chosen_date]

            if not date_shows:
                await q.edit_message_text("Session expired or no shows for that date. Send /start again.")
                return

            venues = await asyncio.to_thread(client.get_venues_map)
            state["chosen_date"] = chosen_date
            state["venues"] = venues

            venue_counts = defaultdict(int)
            for sh in date_shows:
                venue_counts[sh["venueId"]] += 1

            buttons = []
            for v_id, cnt in sorted(venue_counts.items(), key=lambda x: venues.get(x[0], "")):
                v_short = venues.get(v_id, "Venue").split(",")[0]
                buttons.append([
                    InlineKeyboardButton(
                        f"📍 {v_short} ({cnt} show{'s' if cnt > 1 else ''})",
                        callback_data=f"loc:{v_id}",
                    )
                ])

            await q.edit_message_text(
                f"📍 Select your preferred location for {chosen_date}:",
                reply_markup=InlineKeyboardMarkup(buttons),
            )

        elif data.startswith("loc:"):
            selected_vid = data.split(":", 1)[1]
            state = USER_STATE.get(chat_id, {})
            chosen_date = state.get("chosen_date")
            venues = state.get("venues", {})
            date_shows = [sh for sh in state.get("shows", []) if sh["date"] == chosen_date]

            if not date_shows:
                await q.edit_message_text("Session expired. Send /start again.")
                return

            primary = [sh for sh in date_shows if sh["venueId"] == selected_vid]
            others = [sh for sh in date_shows if sh["venueId"] != selected_vid]

            selected_name = venues.get(selected_vid, "Selected Location").split(",")[0]
            buttons = [[InlineKeyboardButton(f"━━ 📍 {selected_name} ━━", callback_data="noop")]]

            for sh in primary[:20]:
                label = f"{sh['time']} | {sh['format']} ({sh['availableSeats']} left)"
                buttons.append([InlineKeyboardButton(label, callback_data=f"show:{sh['id']}")])

            if others:
                buttons.append([InlineKeyboardButton("━━ 🌐 Other Locations ━━", callback_data="noop")])
                for sh in others[:20]:
                    v_short = venues.get(sh["venueId"], "Venue").split(",")[0]
                    label = f"{sh['time']} | {sh['format']} | {v_short} ({sh['availableSeats']} left)"
                    buttons.append([InlineKeyboardButton(label, callback_data=f"show:{sh['id']}")])

            buttons.append([InlineKeyboardButton("⬅️ Change Location", callback_data=f"date:{chosen_date}")])

            await q.edit_message_text(
                f"🕒 Available showtimes for {chosen_date}:",
                reply_markup=InlineKeyboardMarkup(buttons),
            )

        elif data.startswith("show:"):
            show_id = data.split(":", 1)[1]
            USER_STATE[chat_id] = {"step": "qty", "show_id": show_id}
            await q.edit_message_text(
                f"💺 How many seats do you want to book?\n"
                f"Type a number between 1 and {MAX_SEATS_PER_ORDER}:"
            )

    except Exception as e:
        logger.exception("Callback error for chat_id=%s data=%s", chat_id, data)
        await q.edit_message_text(f"❌ Error: {safe_error_text(e)}")


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    state = USER_STATE.get(chat_id)
    if not state or "step" not in state:
        return

    step = state["step"]
    text = update.message.text.strip()

    # --- Interactive Login Steps ---
    if step == "email":
        state["email"] = text
        state["step"] = "password"
        await update.message.reply_text(
            "Now enter your Star Cineplex password (this message will be deleted immediately):"
        )
        return

    if step == "password":
        state["password"] = text
        try:
            await update.message.delete()
        except Exception:
            pass
        state["step"] = "phone"
        await context.bot.send_message(
            chat_id=int(chat_id),
            text="Now enter your phone number for ticket pickup SMS (e.g. 017XXXXXXXX):",
        )
        return

    if step == "phone":
        phone = text
        email = state["email"]
        password = state["password"]
        USER_STATE.pop(chat_id, None)

        status_msg = await update.message.reply_text(
            "🔐 Verifying Star Cineplex login (solving Turnstile via 2Captcha)..."
        )
        client = get_client(chat_id)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(client.login, email, password),
                timeout=CAPTCHA_TIMEOUT_SEC,
            )
            db = load_db()
            db[chat_id] = {"email": email, "password": password, "phone": phone}
            save_db(db)
            await show_movies_menu(chat_id, status_msg)
        except asyncio.TimeoutError:
            logger.error("Login/2Captcha timed out for chat_id=%s", chat_id)
            CLIENTS.pop(chat_id, None)
            await status_msg.edit_text(
                "⏳ 2Captcha timed out after 130s. Send /start to try again."
            )
        except Exception as e:
            logger.exception("Login failed for chat_id=%s", chat_id)
            CLIENTS.pop(chat_id, None)
            await status_msg.edit_text(
                f"❌ Login failed: {safe_error_text(e)}\n\nSend /start to try again."
            )
        return

    # --- Seat Quantity Input Step ---
    if step == "qty":
        if not text.isdigit() or not (1 <= int(text) <= MAX_SEATS_PER_ORDER):
            await update.message.reply_text(
                f"❌ Please enter a valid number between 1 and {MAX_SEATS_PER_ORDER}."
            )
            return

        qty = int(text)
        show_id = state["show_id"]
        USER_STATE.pop(chat_id, None)

        db = load_db()
        user = db.get(chat_id)
        if not user:
            await update.message.reply_text("Session not found. Send /start to log in.")
            return

        client = get_client(chat_id)
        status_msg = await update.message.reply_text(
            f"🔍 Finding best {qty} seat{'s' if qty > 1 else ''} together (top-row middle first)..."
        )

        try:
            avail = await asyncio.to_thread(client.get_availability, show_id)
            show_info = await asyncio.to_thread(client.get_show_details, show_id)

            chosen, together, row_rank_map = pick_best_seats(avail.get("seats", []), qty)
            if not chosen:
                await status_msg.edit_text("❌ Not enough available seats for this show.")
                return

            seat_ids = [s["seatId"] for s in chosen]
            seat_summary = format_seat_details(chosen, together, row_rank_map)
            price_map = {p["category"]: p["price"] for p in show_info.get("pricing", [])}
            total_paisa = sum(price_map.get(s["category"], 0) for s in chosen)

            await status_msg.edit_text(
                f"🎯 Best seats selected:\n{seat_summary}\n\n"
                f"🔐 Solving Turnstile via 2Captcha & locking seats..."
            )

            payment = await asyncio.wait_for(
                asyncio.to_thread(
                    client.lock_and_initiate_banglaqr,
                    show_id,
                    seat_ids,
                    total_paisa,
                    user["phone"],
                ),
                timeout=CAPTCHA_TIMEOUT_SEC,
            )

            caption = (
                f"✅ Seats Locked!\n"
                f"{seat_summary}\n"
                f"💰 Total: {payment['amountTk']:.2f} Tk\n"
                f"⏳ Pay before (UTC): {payment['payByUtc']}\n"
                f"🔗 Checkout URL: {payment['checkoutUrl']}"
            )

            if payment.get("qrPayload"):
                qr_img = make_qr_png(payment["qrPayload"])
                await update.message.reply_photo(photo=qr_img, caption=caption)
                await status_msg.edit_text("✅ Payment QR sent below!")
            else:
                await status_msg.edit_text(caption)

        except asyncio.TimeoutError:
            logger.error("Seat-lock/2Captcha timed out for chat_id=%s", chat_id)
            await status_msg.edit_text(
                "⏳ 2Captcha timed out after 130s while locking seats. Please try again."
            )
        except Exception as e:
            logger.exception("Seat booking failed for chat_id=%s", chat_id)
            await status_msg.edit_text(f"❌ Error: {safe_error_text(e)}")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.exception("Unhandled Telegram handler exception", exc_info=context.error)


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("logout", logout_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input))
    app.add_error_handler(on_error)
    print("Star Cineplex Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()