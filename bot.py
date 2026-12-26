"""
Boss Barber — Telegram Bot Backend
Handles:
1. /start -> Sends welcome message & asks customer to share their phone number.
2. Phone contact received -> Saves phone & sends a personalized Mini App WebApp button.
3. /admin -> Restricted to ADMIN_TELEGRAM_IDS; sends the Admin Dashboard WebApp button.
4. Built-in HTTP server -> Serves index.html directly on Render.com (no GitHub Pages needed!).
"""

import copy
import csv
import hashlib
import hmac
import html
import io
import json
import os
import re
import time
import urllib.request
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from telegram import (
    Update,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---------------------------------------------------------------------------
# CONFIGURATION (Set these via Render Environment Variables)
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
WEB_APP_BASE_URL = os.getenv("WEB_APP_BASE_URL", "https://YOUR_RENDER_SERVICE.onrender.com")
ADMIN_TELEGRAM_IDS = {
    int(uid) for uid in os.getenv("ADMIN_TELEGRAM_IDS", "123456789").split(",") if uid.strip()
}



def clean(text: str) -> str:
    return re.sub(r"""[\\"<>`${}]""", "", text).replace("'", "\u2019").strip()


SHOP_NAME = clean(os.getenv("SHOP_NAME", "")) or "Boss Barber"
BARBER_NAMES = ["Marcus", "Daniel", "Alex", "David"]
DEFAULT_AM = ["ማርከስ", "ዳንኤል", "አሌክስ", "ዴቪድ"]
for i, n in enumerate(os.getenv("BARBER_NAMES", "").split(",")[:4]):
    if clean(n):
        BARBER_NAMES[i] = clean(n)
        DEFAULT_AM[i] = clean(n)
BARBER_NAMES_AM = list(DEFAULT_AM)
for i, n in enumerate(os.getenv("BARBER_NAMES_AM", "").split(",")[:4]):
    if clean(n):
        BARBER_NAMES_AM[i] = clean(n)

# (name, price in ETB) - keep in the same order as SERVICES in index.html
SERVICES = [
    ("Classic Fade", 250), ("Skin Fade & Beard", 400), ("Taper Cut", 300),
    ("Buzz Cut & Lineup", 200), ("Scissor Cut", 350), ("Royal Shave & Facial", 450),
]

CUSTOMER_DB: dict[int, dict] = {}
QUEUE: list[dict] = []  # waiting or in the chair, oldest first
DONE: list[dict] = []   # finished cuts, newest first
LOCK = threading.Lock()
NEXT_ID = 0
WAIT_MIN = int(os.getenv("WAIT_MIN") or 30)  # minutes per person
WAIT_MAX = int(os.getenv("WAIT_MAX") or 45)
OPEN_HOUR = int(os.getenv("OPEN_HOUR") or 8)  # 24-hour clock, Ethiopia time
CLOSE_HOUR = int(os.getenv("CLOSE_HOUR") or 20)
SLOTS = [f"{m // 60:02d}:{m % 60:02d}" for m in range(OPEN_HOUR * 60, CLOSE_HOUR * 60, WAIT_MAX)]
STORE_CHAT_ID = os.getenv("STORE_CHAT_ID", "").strip()  # private channel, e.g. -1001234567890
DATA_FILE = "shop_data.json"
data_message_id = None


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))  # Ethiopia, UTC+3


def telegram_api(method: str, fields: dict, file: bytes = None, file_field: str = "document") -> dict:
    """Call the Bot API, optionally uploading the data file."""
    boundary = "----shopdata" + os.urandom(12).hex()
    body = b""
    for key, value in fields.items():
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
    if file is not None:
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                 f'filename="{DATA_FILE}"\r\nContent-Type: application/json\r\n\r\n').encode() + file + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)["result"]


def download(file_id: str) -> bytes:
    path = telegram_api("getFile", {"file_id": file_id})["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{path}", timeout=20) as response:
        return response.read()


def load_data() -> None:
    """Reload from the pinned file. Any failure stops the app, so saved data is never overwritten."""
    global NEXT_ID, data_message_id
    if not STORE_CHAT_ID:
        print("WARNING: STORE_CHAT_ID is not set, so data is lost on every restart.")
        return
    pinned = telegram_api("getChat", {"chat_id": STORE_CHAT_ID}).get("pinned_message")
    if not pinned:
        print("No saved data yet. It will be created on the first save.")
        return
    if pinned.get("document", {}).get("file_name") != DATA_FILE:
        raise SystemExit(f"The pinned message is not {DATA_FILE}. Unpin it, so the data file is the latest pin.")
    data = json.loads(download(pinned["document"]["file_id"]))
    NEXT_ID = data["next_id"]
    QUEUE[:] = data["queue"]
    DONE[:] = data["done"]
    CUSTOMER_DB.update({int(k): v for k, v in data["customers"].items()})
    data_message_id = pinned["message_id"]


def save_data() -> None:
    """Keep one pinned file in the channel up to date."""
    global data_message_id
    if not STORE_CHAT_ID:
        return
    content = json.dumps({"next_id": NEXT_ID, "queue": QUEUE, "done": DONE,
                          "customers": CUSTOMER_DB}, ensure_ascii=False).encode()
    if data_message_id is None:
        message_id = telegram_api("sendDocument", {"chat_id": STORE_CHAT_ID, "disable_notification": "true"},
                                  content)["message_id"]
        telegram_api("pinChatMessage", {"chat_id": STORE_CHAT_ID, "message_id": message_id,
                                        "disable_notification": "true"})
        data_message_id = message_id
    else:
        media = json.dumps({"type": "document", "media": "attach://data"})
        telegram_api("editMessageMedia", {"chat_id": STORE_CHAT_ID, "message_id": data_message_id,
                                          "media": media}, content, "data")


def send_message(chat_id: int, text: str) -> None:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(request, timeout=10).close()
    except Exception as error:
        print(f"Could not message {chat_id}: {type(error).__name__}")


def verify_user(init_data: str):
    """Return the Telegram user if the Mini App data is genuinely signed, else None."""
    try:
        data = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        received = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            return None
        if time.time() - int(data["auth_date"]) > 86400:
            return None
        return json.loads(data["user"])
    except (KeyError, ValueError):
        return None


def local_time(minutes_ahead: int = 0) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 3 * 3600 + minutes_ahead * 60))


def order(q: dict) -> tuple:
    """Line order: in the chair, appointments that are due, "now" customers, later appointments."""
    when = q.get("when")
    if q["status"] == "serving":
        group = 0
    elif not when:
        group = 2
    else:
        group = 1 if when <= local_time(15) else 3
    return group, when or "", q["id"]


def check_slot(when, barber: int, user_id: int):
    if when is None:
        return None
    last_day = local_time(30 * 24 * 60)[:10]
    try:
        time.strptime(when, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        raise ValueError("invalid time")
    if len(when) != 16 or when[11:] not in SLOTS or when <= local_time() or when[:10] > last_day:
        raise ValueError("that time is not available")
    if any(q.get("when") == when and q["barber"] == barber and q["tg_id"] != user_id for q in QUEUE):
        raise ValueError("that time is already booked")
    return when


def new_booking(barber, service, name, phone, tg_id, when=None):
    global NEXT_ID
    NEXT_ID += 1
    QUEUE.append({"id": NEXT_ID, "barber": barber, "service": service, "name": name,
                  "phone": phone, "tg_id": tg_id, "status": "waiting", "when": when})
    return QUEUE[-1]


def snapshot(user_id: int, admin: bool = False) -> dict:
    mine = None
    for item in QUEUE:
        if item["tg_id"] == user_id:
            ahead = sum(q["barber"] == item["barber"] and order(q) < order(item) for q in QUEUE)
            mine = {**item, "ahead": 0 if order(item)[0] in (0, 3) else ahead}
    result = {
        "taken": [[q["barber"], q["when"]] for q in QUEUE if q.get("when") and q["tg_id"] != user_id],
        "waiting": [sum(q["barber"] == i and order(q)[0] < 3 for q in QUEUE) for i in range(len(BARBER_NAMES))],
        "mine": mine,
    }
    if admin:
        result["queue"] = sorted(QUEUE, key=order)
        result["done"] = DONE
        result["today"] = today()
    return result


def pick(value, size: int) -> int:
    if type(value) is not int or not 0 <= value < size:
        raise ValueError("invalid choice")
    return value


def chair_summary(cuts: list) -> str:
    lines = []
    for i, barber in enumerate(BARBER_NAMES):
        mine = [c for c in cuts if c["barberId"] == i]
        lines.append(f"💈 Chair {i + 1} {barber}: {len(mine)} customers, {sum(c['price'] for c in mine)} ETB")
    return "\n".join(lines)


def add_reminders(messages: list) -> None:
    for barber in range(len(BARBER_NAMES)):
        line = sorted((q for q in QUEUE if q["barber"] == barber), key=order)
        if len(line) < 2 or line[0]["status"] != "serving":
            continue
        person = line[1]
        if order(person)[0] < 3 and person["tg_id"] and not person.get("reminded"):
            person["reminded"] = True
            messages.append((person["tg_id"], (
                f"⏳ <b>ቀጣዩ ተራ የእርስዎ ነው!</b>\n<b>You’re next, {html.escape(person['name'])}!</b>\n\n"
                f"💈 <b>{html.escape(BARBER_NAMES[barber])}</b>, Chair {barber + 1}\n"
                f"✂️ {html.escape(SERVICES[person['service']][0])}\n\n"
                f"🚶 እባክዎ ወደ ሱቁ ይቅረቡ።\nPlease stay close to the shop.")))


def handle_api(path: str, user: dict, body: dict):
    """Return (status, response, messages to send)."""
    user_id = user["id"]
    admin = user_id in ADMIN_TELEGRAM_IDS
    messages = []

    if path == "/api/state":
        return 200, snapshot(user_id), messages

    if path == "/api/book":
        barber = pick(body.get("barber"), len(BARBER_NAMES))
        service = pick(body.get("service"), len(SERVICES))
        if any(q["tg_id"] == user_id and q["status"] == "serving" for q in QUEUE):
            return 409, {"error": "you are already in the chair"}, messages
        when = check_slot(body.get("when"), barber, user_id)
        QUEUE[:] = [q for q in QUEUE if q["tg_id"] != user_id]  # replaces an earlier booking
        name = str(body.get("name") or user.get("first_name") or "Guest").strip()[:60]
        phone = CUSTOMER_DB.get(user_id, {}).get("phone", "")
        booking = new_booking(barber, service, name, phone, user_id, when)
        result = snapshot(user_id)
        ahead = result["mine"]["ahead"]
        service_name, price = SERVICES[service]
        safe_name = html.escape(name)
        details = (
            f"👤 <b>Name:</b> {safe_name}\n📱 <b>Phone:</b> {html.escape(phone or '-')}\n"
            f"💈 <b>Barber:</b> {html.escape(BARBER_NAMES[barber])} (Chair {barber + 1})\n"
            f"✂️ <b>Service:</b> {html.escape(service_name)}\n💵 <b>Price:</b> {price} ETB\n"
            f"🗓 <b>Time:</b> {when or 'Now'}\n👥 <b>People ahead:</b> {ahead if not when else '-'}\n"
            f"🎫 <b>Booking:</b> #{booking['id']}"
        )
        messages.append((user_id, f"✅ <b>{safe_name}, ትዕዛዝዎ በተሳካ ሁኔታ ተልኳል!</b>\n🎉 <b>Successfully submitted</b> at {html.escape(SHOP_NAME)}\n\n{details}\n\n🙏 እናመሰግናለን! / Thank you!"))
        messages += [(a, f"🆕 <b>New booking</b>\n\n{details}") for a in ADMIN_TELEGRAM_IDS]
        add_reminders(messages)
        return 200, result, messages

    if not admin:
        return 403, {"error": "admins only"}, messages

    if path == "/api/walkin":
        barber = pick(body.get("barber"), len(BARBER_NAMES))
        new_booking(barber, pick(body.get("service"), len(SERVICES)), "Guest", "", None)
    elif path == "/api/next":
        barber = pick(body.get("barber"), len(BARBER_NAMES))
        line = sorted((q for q in QUEUE if q["barber"] == barber), key=order)
        line_finished = bool(line) and line[0]["status"] == "serving"
        if line_finished:
            finished = line.pop(0)
            QUEUE.remove(finished)
            DONE.insert(0, {
                "id": finished["id"], "barberId": barber, "customer": finished["name"],
                "serviceIdx": finished["service"], "date": today(), "phone": finished["phone"], "price": SERVICES[finished["service"]][1],
                "time": time.strftime("%H:%M", time.gmtime(time.time() + 3 * 3600)),  # Ethiopia, UTC+3
            })
        if STORE_CHAT_ID and len(DONE) and line_finished:
            c = DONE[0]
            total = sum(d["price"] for d in DONE if d["date"] == c["date"])
            messages.append((STORE_CHAT_ID, (
                f"✅ <b>Order #{c['id']} completed</b>\n🗓 {c['date']} {c['time']}\n\n"
                f"👤 <b>Customer:</b> {html.escape(c['customer'])} {html.escape(c['phone'])}\n"
                f"💈 <b>Barber:</b> {html.escape(BARBER_NAMES[barber])}\n"
                f"✂️ <b>Service:</b> {html.escape(SERVICES[c['serviceIdx']][0])}\n"
                f"💵 <b>Price:</b> {c['price']} ETB\n\n💰 <b>Today’s income: {total} ETB</b>")))
        if line and order(line[0])[0] < 3:
            line[0]["status"] = "serving"
            if line[0]["tg_id"]:
                messages.append((line[0]["tg_id"], (
                    f"🔔🔔 <b>ተራዎ ደርሷል!</b>\n🎉 <b>It’s your turn, {html.escape(line[0]['name'])}!</b>\n\n"
                    f"💺 እባክዎ ወደ <b>{html.escape(BARBER_NAMES_AM[barber])}</b> (ወንበር {barber + 1}) ይምጡ።\n"
                    f"Please come to <b>{html.escape(BARBER_NAMES[barber])}</b>, Chair {barber + 1}.\n\n"
                    f"✂️ <b>Service:</b> {html.escape(SERVICES[line[0]['service']][0])}")))
    elif path == "/api/remove":
        QUEUE[:] = [q for q in QUEUE if q["id"] != body.get("id") or q["status"] == "serving"]
    elif path != "/api/admin":
        return 404, {"error": "not found"}, messages
    if path != "/api/admin":
        add_reminders(messages)
    return 200, snapshot(user_id, admin=True), messages


def booking_keyboard(user_id: int) -> InlineKeyboardMarkup:
    customer = CUSTOMER_DB[user_id]
    params = urllib.parse.urlencode({"phone": customer["phone"], "name": customer["name"], "tg_id": user_id})
    url = f"{WEB_APP_BASE_URL.rstrip('/')}?{params}"
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        text="✂️ አሁን ቀጠሮ ይያዙ (Book Haircut)", web_app=WebAppInfo(url=url))]])


async def phone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Let a customer share a new number."""
    button = KeyboardButton(text="📱 ስልክ ቁጥርዎን ያጋሩ (Share Phone)", request_contact=True)
    await update.message.reply_text(
        "📱 አዲሱን ስልክ ቁጥርዎን ያጋሩ። / Share your new number.",
        reply_markup=ReplyKeyboardMarkup([[button]], resize_keyboard=True, one_time_keyboard=True))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Welcome the customer and request their phone number."""
    user = update.effective_user
    name = user.first_name or "እንግዳ"

    if user.id in CUSTOMER_DB:
        await update.message.reply_text(
            f"👋 <b>እንኳን ደህና ተመለሱ፣ {html.escape(name)}!</b>\n"
            f"<b>Welcome back to {html.escape(SHOP_NAME)}!</b> ✂️💈",
            parse_mode="HTML", reply_markup=booking_keyboard(user.id))
        return

    contact_btn = KeyboardButton(
        text="📱 ስልክ ቁጥርዎን ያጋሩ (Share Phone)",
        request_contact=True,
    )
    reply_markup = ReplyKeyboardMarkup(
        [[contact_btn]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    await update.message.reply_text(
        f"እንኳን ወደ {SHOP_NAME} በደህና መጡ፣ {name}! ✂️\n"
        f"Welcome to {SHOP_NAME}!\n\n"
        f"ቀጠሮ ለመያዝ እና ተራዎ ሲደርስ ማሳወቂያ እንዲደርስዎ እባክዎ ከታች ያለውን ቁልፍ በመጫን ስልክ ቁጥርዎን ያጋሩ።\n"
        f"Please share your phone number below to book your haircut and receive turn notifications.",
        reply_markup=reply_markup,
    )


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Save the shared phone number and send the customer booking WebApp link."""
    contact = update.message.contact
    user = update.effective_user
    if contact.user_id != user.id:
        await update.message.reply_text("Please share your own number using the button.")
        return
    phone = contact.phone_number
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()

    CUSTOMER_DB[user.id] = {
        "name": full_name,
        "phone": phone,
    }
    try:
        with LOCK:
            save_data()
    except Exception as error:
        print(f"Save failed: {type(error).__name__}")

    await update.message.reply_text(
        f"ስልክ ቁጥርዎ ({phone}) በተሳካ ሁኔታ ተመዝግቧል! ✅\n"
        f"አሁን ከታች ያለውን ቁልፍ በመጫን ባርበርዎን እና የጸጉር ቅጥዎን ይምረጡ።",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        f"{SHOP_NAME} Booking:",
        reply_markup=booking_keyboard(user.id),
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restricted /admin command: only sends the Admin Dashboard button to admins."""
    user = update.effective_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(
            "⛔ ይቅርታ፣ ይህ ትዕዛዝ ለአስተዳዳሪ (Admin) ብቻ የተፈቀደ ነው።\n"
            f"Sorry, this command is restricted to {SHOP_NAME} admins."
        )
        return

    admin_url = f"{WEB_APP_BASE_URL.rstrip('/')}?mode=admin&tg_id={user.id}"
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                text="⚙ የአስተዳዳሪ ዳሽቦርድ (Admin Panel)",
                web_app=WebAppInfo(url=admin_url),
            )
        ]
    ])

    await update.message.reply_text(
        "እንኳን ደህና መጡ አስተዳዳሪ! የወንበር ተራ እና የእለት ገቢ ሪፖርትን ለመቆጣጠር ከታች ይጫኑ።",
        reply_markup=keyboard,
    )


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admins only: send every finished cut as a spreadsheet file."""
    if update.effective_user.id not in ADMIN_TELEGRAM_IDS:
        return
    with LOCK:
        day = today()
        orders = [c for c in reversed(DONE) if c["date"] == day]
        total, count = sum(c["price"] for c in DONE), len(DONE)
        chairs_today, chairs_all = chair_summary(orders), chair_summary(DONE)
    rows = [f"{c['time']}  {c['customer']}, {BARBER_NAMES[c['barberId']]}, "
            f"{SERVICES[c['serviceIdx']][0]}, {c['price']} ETB" for c in orders]
    text = f"Daily report {day}\n\n" + ("\n".join(rows) or "No completed orders yet.")
    text += f"\n\nCustomers: {len(orders)}\nDaily income: {sum(c['price'] for c in orders)} ETB"
    text += f"\n\nTotal income (all time): {total} ETB\nTotal orders: {count}"
    text += f"\n\nBY CHAIR, TODAY\n{chairs_today}\n\nBY CHAIR, ALL TIME\n{chairs_all}"
    for start in range(0, len(text), 4000):  # Telegram limits message length
        await update.message.reply_text(text[start:start + 4000])
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Date", "Time", "Barber", "Customer", "Service", "Price ETB"])
    with LOCK:
        for c in DONE:
            name = c["customer"]
            if name.startswith(("=", "+", "-", "@")):
                name = "'" + name  # stop spreadsheets reading a name as a formula
            writer.writerow([c["date"], c["time"], BARBER_NAMES[c["barberId"]], name,
                             SERVICES[c["serviceIdx"]][0], c["price"]])
        writer.writerow(["TOTAL", "", "", "", "", sum(c["price"] for c in DONE)])
        writer.writerow([])
        writer.writerow(["Chair", "Barber", "Customers today", "Income today", "Customers all time", "Income all time"])
        for i, barber in enumerate(BARBER_NAMES):
            now_list = [c["price"] for c in DONE if c["barberId"] == i and c["date"] == today()]
            all_list = [c["price"] for c in DONE if c["barberId"] == i]
            writer.writerow([i + 1, barber, len(now_list), sum(now_list), len(all_list), sum(all_list)])
    await update.message.reply_document(
        document=out.getvalue().encode("utf-8-sig"), filename=f"report-{today()}.csv")


def main() -> None:
    load_data()
    port = int(os.getenv("PORT", "10000"))

    class AppHandler(BaseHTTPRequestHandler):
        def reply(self, status, content, kind="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        def api(self, body):
            path = urllib.parse.urlparse(self.path).path
            user = verify_user(self.headers.get("X-Init-Data", ""))
            if not user:
                status, result, messages = 401, {"error": "open this from the Telegram bot button"}, []
            else:
                try:
                    with LOCK:
                        global NEXT_ID
                        before = (copy.deepcopy(QUEUE), list(DONE), NEXT_ID)
                        status, result, messages = handle_api(path, user, body)
                        if status == 200 and path in ("/api/book", "/api/walkin", "/api/next", "/api/remove"):
                            try:
                                save_data()
                            except Exception as error:
                                QUEUE[:], DONE[:], NEXT_ID = before
                                print(f"Save failed: {type(error).__name__}")
                                status, result, messages = 503, {"error": "could not save, try again"}, []
                        content = json.dumps(result).encode()
                except ValueError as error:
                    status, result, messages = 400, {"error": str(error)}, []
            if status != 200:
                content = json.dumps(result).encode()
            self.reply(status, content)
            for chat_id, text in messages:
                send_message(chat_id, text)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                return self.reply(200, b"OK", "text/plain")
            if path.startswith("/api/"):
                if path not in ("/api/state", "/api/admin"):
                    return self.reply(404, b"{}")
                return self.api({})
            index_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
            if not os.path.exists(index_path):
                return self.reply(404, b"index.html not found", "text/plain")
            with open(index_path, encoding="utf-8") as f:
                page = f.read()
            initials = "".join(word[0] for word in SHOP_NAME.split())[:2].upper()
            page = (page.replace("__SHOP_NAME__", html.escape(SHOP_NAME, quote=False))
                        .replace("__INITIALS__", html.escape(initials))
                        .replace("__BARBER_NAMES__", json.dumps(BARBER_NAMES))
                        .replace("__BOOKING__", json.dumps({"waitMin": WAIT_MIN, "waitMax": WAIT_MAX, "slots": SLOTS}))
                        .replace("__BARBER_NAMES_AM__", json.dumps(BARBER_NAMES_AM)))
            self.reply(200, page.encode(), "text/html")

        do_HEAD = do_GET

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 <= length <= 4096:
                    raise ValueError
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(400, b'{"error": "bad request"}')
            self.api(body)

        def log_message(self, format, *args):
            return

    def run_web_server():
        server = ThreadingHTTPServer(("0.0.0.0", port), AppHandler)
        server.serve_forever()

    threading.Thread(target=run_web_server, daemon=True).start()

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("phone", phone_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("report", report_command))
    app.add_handler(MessageHandler(filters.CONTACT, handle_contact))

    print(f"{SHOP_NAME} Bot & Web App running on port {port}...")
    app.run_polling()


if __name__ == "__main__":
    main()