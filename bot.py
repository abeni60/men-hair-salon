"""
Boss Barber — Telegram Bot Backend
Handles:
1. /start -> Sends welcome message & asks customer to share their phone number.
2. Phone contact received -> Saves phone & sends a personalized Mini App WebApp button.
3. /admin -> Restricted to ADMIN_TELEGRAM_IDS; sends the Admin Dashboard WebApp button.
4. Built-in HTTP server -> Serves index.html directly on Render.com (no GitHub Pages needed!).
"""

import os
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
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

CUSTOMER_DB: dict[int, dict] = {}


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Welcome the customer and request their phone number."""
    user = update.effective_user
    name = user.first_name or "እንግዳ"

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
        f"እንኳን ወደ Boss Barber በደህና መጡ፣ {name}! ✂️\n"
        f"Welcome to Boss Barber!\n\n"
        f"ቀጠሮ ለመያዝ እና ተራዎ ሲደርስ ማሳወቂያ እንዲደርስዎ እባክዎ ከታች ያለውን ቁልፍ በመጫን ስልክ ቁጥርዎን ያጋሩ።\n"
        f"Please share your phone number below to book your haircut and receive turn notifications.",
        reply_markup=reply_markup,
    )


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Save the shared phone number and send the customer booking WebApp link."""
    contact = update.message.contact
    user = update.effective_user
    phone = contact.phone_number
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()

    CUSTOMER_DB[user.id] = {
        "name": full_name,
        "phone": phone,
    }

    params = urllib.parse.urlencode({
        "phone": phone,
        "name": full_name,
        "tg_id": user.id,
    })
    booking_url = f"{WEB_APP_BASE_URL.rstrip('/')}?{params}"

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                text="✂️ አሁን ቀጠሮ ይያዙ (Book Haircut)",
                web_app=WebAppInfo(url=booking_url),
            )
        ]
    ])

    await update.message.reply_text(
        f"ስልክ ቁጥርዎ ({phone}) በተሳካ ሁኔታ ተመዝግቧል! ✅\n"
        f"አሁን ከታች ያለውን ቁልፍ በመጫን ባርበርዎን እና የጸጉር ቅጥዎን ይምረጡ።",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        "Boss Barber Booking:",
        reply_markup=keyboard,
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restricted /admin command: only sends the Admin Dashboard button to admins."""
    user = update.effective_user
    if user.id not in ADMIN_TELEGRAM_IDS:
        await update.message.reply_text(
            "⛔ ይቅርታ፣ ይህ ትዕዛዝ ለአስተዳዳሪ (Admin) ብቻ የተፈቀደ ነው።\n"
            "Sorry, this command is restricted to Boss Barber admins."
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


async def notify_customer_turn(
    app,
    telegram_user_id: int,
    barber_name: str,
    chair_label: str,
    service_name: str,
) -> None:
    """Push a 'You're Next!' notification directly to the customer in Telegram."""
    message = (
        f"🔔 *ተራዎ ደርሷል! / You're Next!*\n\n"
        f"እባክዎ ወደ *{barber_name}* ({chair_label}) ወንበር ይምጡ።\n"
        f"የ*{service_name}* አገልግሎትዎ አሁን ይጀምራል።"
    )
    await app.bot.send_message(
        chat_id=telegram_user_id,
        text=message,
        parse_mode="Markdown",
    )


def main() -> None:
    port = int(os.getenv("PORT", "10000"))

    class AppHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed_path = urllib.parse.urlparse(self.path).path
            if parsed_path == "/health":
                self.send_response(200)
                self.send_header("Content-type", "text/plain")
                self.end_headers()
                self.wfile.write(b"OK")
                return

            # Serve index.html directly for / and /index.html
            index_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
            if os.path.exists(index_path):
                self.send_response(200)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.end_headers()
                with open(index_path, "rb") as f:
                    self.wfile.write(f.read())
            else:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"index.html not found")

        def log_message(self, format, *args):
            return

    def run_web_server():
        server = HTTPServer(("0.0.0.0", port), AppHandler)
        server.serve_forever()

    threading.Thread(target=run_web_server, daemon=True).start()

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(MessageHandler(filters.CONTACT, handle_contact))

    print(f"Boss Barber Bot & Web App running on port {port}...")
    app.run_polling()


if __name__ == "__main__":
    main()
