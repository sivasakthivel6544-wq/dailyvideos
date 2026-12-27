import os
import io
import re
import uuid
import logging
import asyncio
from datetime import datetime, timedelta
from threading import Thread

import qrcode
import yt_dlp
from flask import Flask
from pymongo import MongoClient
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# --- Logging Setup ---
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# --- Environment Variables ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
MONGO_URI = os.getenv("MONGO_URI")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ADMIN_GROUP_ID = int(os.getenv("ADMIN_GROUP_ID", "0"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
UPI_ID = os.getenv("UPI_ID", "yourupi@bank")
PLAN_AMOUNT = os.getenv("PLAN_AMOUNT", "199")
WELCOME_IMAGE_URL = os.getenv("WELCOME_IMAGE_URL", "")
REMINDER_IMAGE_URL = os.getenv("REMINDER_IMAGE_URL", "")

# --- Database Setup (MongoDB) ---
users_col = None
try:
    if MONGO_URI:
        client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        db = client["telegram_subscription_bot"]
        users_col = db["users"]
        logger.info("MongoDB client initialized.")
    else:
        logger.error("MONGO_URI is not set!")
except Exception as e:
    logger.error(f"MongoDB connection error: {e}")

# --- Flask App for Render Health Check ---
app = Flask(__name__)

@app.route("/")
def health_check():
    return "Bot is running!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

# --- Helper Functions ---
def generate_upi_qr(amount, upi_id):
    upi_url = f"upi://pay?pa={upi_id}&pn=Subscription&am={amount}&cu=INR"
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(upi_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    img.save(bio, format="PNG")
    bio.seek(0)
    return bio

def approve_user_db(user_id):
    now = datetime.utcnow()
    if users_col is None:
        return now + timedelta(days=30)

    user = users_col.find_one({"user_id": user_id})
    if user and user.get("expiry_date") and user["expiry_date"] > now:
        new_expiry = user["expiry_date"] + timedelta(days=30)
    else:
        new_expiry = now + timedelta(days=30)

    users_col.update_one(
        {"user_id": user_id},
        {"$set": {"status": "active", "expiry_date": new_expiry, "reminded": False}},
        upsert=True,
    )
    return new_expiry

def download_video_from_url(url: str) -> tuple[str | None, str | None]:
    """
    Downloads a single-file video (no ffmpeg merge needed) using yt-dlp.
    Returns (file_path, error_message).
    """
    unique_id = uuid.uuid4().hex
    output_template = f"video_{unique_id}.%(ext)s"

    # Prefer a single progressive MP4 stream with both video and audio
    # so yt-dlp does NOT require ffmpeg to merge separate streams.
    ydl_opts = {
        "outtmpl": output_template,
        "format": "best[ext=mp4][vcodec!=none][acodec!=none]/best[ext=mp4]/b",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": 48 * 1024 * 1024,  # ~50MB Telegram bot upload limit
        "geo_bypass": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)

        if os.path.exists(filename):
            return filename, None

        # Fallback: check if any file was created with our unique_id
        for f in os.listdir("."):
            if f.startswith(f"video_{unique_id}"):
                return f, None

        return None, "Downloaded file not found on server."
    except Exception as e:
        logger.error(f"yt-dlp download failed for {url}: {e}")
        # Clean up any partial files
        for f in os.listdir("."):
            if f.startswith(f"video_{unique_id}"):
                try:
                    os.remove(f)
                except Exception:
                    pass
        return None, str(e)

# --- Bot Handlers ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    logger.info(f"/start received from user {user.id} (@{user.username})")

    if users_col is not None:
        try:
            users_col.update_one(
                {"user_id": user.id},
                {"$setOnInsert": {"username": user.username, "status": "inactive"}},
                upsert=True,
            )
        except Exception as e:
            logger.error(f"DB error in /start: {e}")

    keyboard = [
        [InlineKeyboardButton("💳 Pay Now", callback_data="pay_now")],
        [InlineKeyboardButton("👤 Contact Admin", url=f"https://t.me/{ADMIN_USERNAME}")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    caption = (
        f"👋 Welcome, {user.first_name}!\n\n"
        f"Get access to our Daily Videos for 30 days.\n"
        f"💰 Plan Amount: ₹{PLAN_AMOUNT}\n\n"
        "Click *Pay Now* below to get the payment QR code."
    )

    if WELCOME_IMAGE_URL:
        try:
            await update.message.reply_photo(
                photo=WELCOME_IMAGE_URL,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode="Markdown",
            )
            return
        except Exception as e:
            logger.error(f"Failed to send WELCOME_IMAGE_URL: {e}")

    await update.message.reply_text(
        caption, reply_markup=reply_markup, parse_mode="Markdown"
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "pay_now":
        qr_img = generate_upi_qr(PLAN_AMOUNT, UPI_ID)
        caption = (
            f"📲 *Scan & Pay ₹{PLAN_AMOUNT}*\n"
            f"UPI ID: `{UPI_ID}`\n\n"
            "After paying, *send the payment screenshot here*.\n"
            "Once approved by Admin, your 30-day subscription will start immediately!"
        )
        await query.message.reply_photo(photo=qr_img, caption=caption, parse_mode="Markdown")

    elif data.startswith("approve_"):
        if query.from_user.id != ADMIN_ID:
            return
        target_user_id = int(data.split("_")[1])
        new_expiry = approve_user_db(target_user_id)
        expiry_str = new_expiry.strftime("%Y-%m-%d")

        await query.edit_message_caption(
            caption=f"✅ *APPROVED*\nUser ID: `{target_user_id}`\nValid until: `{expiry_str}`",
            parse_mode="Markdown",
        )
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=f"🎉 *Payment Approved!*\nYour subscription is active until *{expiry_str}*.\nYou will now receive daily videos automatically!",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Could not notify user {target_user_id}: {e}")

    elif data.startswith("reject_"):
        if query.from_user.id != ADMIN_ID:
            return
        target_user_id = int(data.split("_")[1])

        await query.edit_message_caption(
            caption=f"❌ *REJECTED*\nUser ID: `{target_user_id}`",
            parse_mode="Markdown",
        )
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text="❌ Your payment screenshot could not be verified. Please contact Admin or try again.",
            )
        except Exception as e:
            logger.error(f"Could not notify user {target_user_id}: {e}")

async def handle_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id == ADMIN_GROUP_ID:
        return

    user = update.effective_user
    photo = update.message.photo[-1].file_id

    keyboard = [
        [
            InlineKeyboardButton("✅ Approve", callback_data=f"approve_{user.id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject_{user.id}"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    caption = (
        f"🧾 *New Payment Screenshot*\n"
        f"User: {user.first_name} (@{user.username})\n"
        f"User ID: `{user.id}`"
    )

    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo,
        caption=caption,
        reply_markup=reply_markup,
        parse_mode="Markdown",
    )
    await update.message.reply_text(
        "✅ Screenshot received! Please wait while Admin verifies your payment."
    )

async def forward_admin_posts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != ADMIN_GROUP_ID or users_col is None:
        return

    message = update.message
    now = datetime.utcnow()
    active_users = list(users_col.find({"status": "active", "expiry_date": {"$gt": now}}))

    if not active_users:
        return

    # 1. Check if the message is text containing a URL
    text_content = message.text or message.caption or ""
    url_match = re.search(r"https?://\S+", text_content)

    if url_match and not message.video and not message.photo and not message.document:
        url = url_match.group(0)
        status_msg = await message.reply_text("⏳ Downloading video from link...")

        video_path, error_msg = await asyncio.to_thread(download_video_from_url, url)

        if video_path:
            try:
                sent_count = 0
                file_id = None

                for user in active_users:
                    try:
                        if file_id:
                            await context.bot.send_video(
                                chat_id=user["user_id"],
                                video=file_id,
                                supports_streaming=True,
                            )
                        else:
                            with open(video_path, "rb") as video_file:
                                sent_msg = await context.bot.send_video(
                                    chat_id=user["user_id"],
                                    video=video_file,
                                    supports_streaming=True,
                                )
                                if sent_msg.video:
                                    file_id = sent_msg.video.file_id
                        sent_count += 1
                    except Exception as e:
                        logger.error(f"Failed to send downloaded video to {user['user_id']}: {e}")

                await status_msg.edit_text(f"✅ Video downloaded and sent to {sent_count} active users!")
            finally:
                if os.path.exists(video_path):
                    try:
                        os.remove(video_path)
                    except Exception:
                        pass
            return
        else:
            # Show a short error reason instead of silently forwarding the link
            short_error = (error_msg or "Unknown error")[:300]
            await status_msg.edit_text(
                f"⚠️ Could not download video from this link.\nReason: `{short_error}`",
                parse_mode="Markdown",
            )
            return

    # 2. Default: Copy Photo, Video, Document, or Text directly to active subscribers
    for user in active_users:
        try:
            await message.copy(chat_id=user["user_id"])
        except Exception as e:
            logger.error(f"Failed to send post to {user['user_id']}: {e}")

# --- Scheduled Reminder Task ---
async def check_expirations(application: Application):
    if users_col is None:
        return

    now = datetime.utcnow()
    five_days_later = now + timedelta(days=5)

    expiring_users = users_col.find(
        {
            "status": "active",
            "expiry_date": {"$lte": five_days_later, "$gt": now},
            "reminded": {"$ne": True},
        }
    )

    for user in expiring_users:
        user_id = user["user_id"]
        expiry_str = user["expiry_date"].strftime("%Y-%m-%d")
        keyboard = [[InlineKeyboardButton("🔄 Next Month Recharge", callback_data="pay_now")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        caption = (
            f"⏳ *Subscription Expiring Soon!*\n\n"
            f"Your plan expires on *{expiry_str}*.\n"
            "Renew now to continue receiving daily videos without interruption."
        )
        try:
            if REMINDER_IMAGE_URL:
                await application.bot.send_photo(
                    chat_id=user_id, photo=REMINDER_IMAGE_URL, caption=caption, reply_markup=reply_markup, parse_mode="Markdown"
                )
            else:
                await application.bot.send_message(
                    chat_id=user_id, text=caption, reply_markup=reply_markup, parse_mode="Markdown"
                )
            users_col.update_one({"user_id": user_id}, {"$set": {"reminded": True}})
        except Exception as e:
            logger.error(f"Reminder failed for {user_id}: {e}")

# --- Main Async Function ---
async def main():
    Thread(target=run_flask, daemon=True).start()

    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(button_handler))
    application.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, handle_screenshot))
    application.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.PHOTO | filters.TEXT | filters.Document.ALL)
            & filters.Chat(chat_id=ADMIN_GROUP_ID),
            forward_admin_posts,
        )
    )

    scheduler = AsyncIOScheduler()
    scheduler.add_job(check_expirations, "interval", hours=12, args=[application])
    scheduler.start()

    await application.initialize()
    await application.start()
    await application.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True
    )

    logger.info("Bot is live and polling...")

    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        await application.updater.stop()
        await application.stop()
        await application.shutdown()

if __name__ == "__main__":
    asyncio.run(main())
