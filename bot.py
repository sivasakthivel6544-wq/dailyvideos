import os
import io
import re
import threading
import datetime
import logging
import qrcode
import yt_dlp
from flask import Flask
from pymongo import MongoClient
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ================= LOGGING =================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# ================= CONFIGURATION (Set these in Render Environment Variables) =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI", "YOUR_MONGODB_CONNECTION_STRING")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "123456789"))  # Your numeric Telegram User ID
ADMIN_GROUP_ID = int(os.environ.get("ADMIN_GROUP_ID", "-1001234567890"))  # Your private source group ID
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "YourAdminUsername")  # Without @
UPI_ID = os.environ.get("UPI_ID", "yourname@upi")
PLAN_AMOUNT = os.environ.get("PLAN_AMOUNT", "199")

WELCOME_IMAGE_URL = os.environ.get(
    "WELCOME_IMAGE_URL", "https://via.placeholder.com/600x300.png?text=Welcome+to+VIP+Bot"
)
REMINDER_IMAGE_URL = os.environ.get(
    "REMINDER_IMAGE_URL", "https://via.placeholder.com/600x300.png?text=Next+Month+Recharge"
)

# ================= MONGODB SETUP =================
mongo_client = MongoClient(MONGO_URI)
db = mongo_client["telegram_vip_bot"]
users_col = db["users"]

# ================= FLASK KEEP-ALIVE FOR RENDER =================
app = Flask(__name__)


@app.route("/")
def home():
    return "Telegram Bot is running!"


def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)


# ================= HELPER FUNCTIONS =================
def generate_upi_qr(upi_id: str, amount: str) -> io.BytesIO:
    upi_link = f"upi://pay?pa={upi_id}&pn=Subscription&am={amount}&cu=INR"
    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(upi_link)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    img.save(bio, "PNG")
    bio.seek(0)
    return bio


def download_video_from_url(url: str) -> str | None:
    os.makedirs("downloads", exist_ok=True)
    ydl_opts = {
        "outtmpl": "downloads/%(id)s.%(ext)s",
        "format": "best[ext=mp4]/best",
        "max_filesize": 48 * 1024 * 1024,  # 48 MB limit for standard Telegram Bot API
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            return ydl.prepare_filename(info)
    except Exception as e:
        logger.error(f"yt-dlp error for {url}: {e}")
        return None


def get_active_subscribers():
    now = datetime.datetime.utcnow()
    return list(users_col.find({"expiry_date": {"$gt": now}}))


# ================= BOT HANDLERS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    users_col.update_one(
        {"user_id": user.id},
        {"$setOnInsert": {"user_id": user.id, "username": user.username or "", "expiry_date": None, "reminded": False}},
        upsert=True,
    )

    keyboard = [
        [InlineKeyboardButton(f"💳 Pay Now (₹{PLAN_AMOUNT}/month)", callback_data="pay_now")],
        [InlineKeyboardButton("📞 Contact Admin", url=f"https://t.me/{ADMIN_USERNAME}")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    caption = (
        f"வணக்கம் {user.first_name}!\n\n"
        f"மாதாந்திர சந்தா: **₹{PLAN_AMOUNT} / 30 நாட்கள்**\n"
        "கீழே உள்ள **Pay Now** பட்டனை அழுத்தி உங்கள் சந்தாவைத் தொடங்குங்கள்."
    )
    await update.message.reply_photo(
        photo=WELCOME_IMAGE_URL,
        caption=caption,
        parse_mode="Markdown",
        reply_markup=reply_markup,
    )


async def pay_now_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    qr_bio = generate_upi_qr(UPI_ID, PLAN_AMOUNT)
    caption = (
        f"💰 தொகை: **₹{PLAN_AMOUNT}**\n"
        f"UPI ID: `{UPI_ID}`\n\n"
        "மேலே உள்ள QR Code-ஐ ஸ்கேன் செய்து பேமெண்ட் செய்யுங்கள்.\n"
        "பிறகு அந்த **Payment Screenshot**-ஐ இதே சாட்டில் அனுப்பவும்.\n"
        "அட்மின் சரிபார்த்து Approve செய்ததும் வீடியோக்கள் தானாகவே வரத் தொடங்கும்."
    )
    await query.message.reply_photo(photo=qr_bio, caption=caption, parse_mode="Markdown")


async def handle_payment_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Ignore photos posted inside the admin content group
    if update.effective_chat.id == ADMIN_GROUP_ID:
        return

    user = update.effective_user
    photo = update.message.photo[-1]

    await update.message.reply_text(
        "✅ உங்கள் ஸ்கிரீன்ஷாட் பெறப்பட்டது! அட்மின் சரிபார்த்த பிறகு உங்களுக்குத் தகவல் தெரிவிக்கப்படும்."
    )

    keyboard = [
        [
            InlineKeyboardButton("✅ Approve (30 Days)", callback_data=f"approve_{user.id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject_menu_{user.id}"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    admin_caption = (
        f"🔔 **புதிய Payment Screenshot**\n\n"
        f"👤 User: {user.full_name} (@{user.username or 'N/A'})\n"
        f"🆔 User ID: `{user.id}`"
    )
    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo.file_id,
        caption=admin_caption,
        parse_mode="Markdown",
        reply_markup=reply_markup,
    )


async def admin_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != ADMIN_ID:
        await query.answer("Unauthorized!", show_alert=True)
        return

    await query.answer()
    data = query.data

    # ---- APPROVE ----
    if data.startswith("approve_"):
        target_user_id = int(data.split("_")[1])
        now = datetime.datetime.utcnow()

        existing = users_col.find_one({"user_id": target_user_id})
        if existing and existing.get("expiry_date") and existing["expiry_date"] > now:
            new_expiry = existing["expiry_date"] + datetime.timedelta(days=30)
        else:
            new_expiry = now + datetime.timedelta(days=30)

        users_col.update_one(
            {"user_id": target_user_id},
            {"$set": {"expiry_date": new_expiry, "reminded": False}},
            upsert=True,
        )

        expiry_str = new_expiry.strftime("%Y-%m-%d %H:%M UTC")
        await query.edit_message_caption(
            caption=f"{query.message.caption}\n\n✅ **APPROVED**\nValid until: `{expiry_str}`",
            parse_mode="Markdown",
        )
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text=(
                    f"🎉 உங்கள் கட்டணம் சரிபார்க்கப்பட்டது!\n\n"
                    f"இன்றிலிருந்து **30 நாட்களுக்கு** (வரை: `{expiry_str}`) உங்களுக்கு வீடியோக்கள் வரும்."
                ),
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Could not notify approved user {target_user_id}: {e}")

    # ---- SHOW REJECT REASONS MENU ----
    elif data.startswith("reject_menu_"):
        target_user_id = int(data.split("_")[2])
        keyboard = [
            [InlineKeyboardButton("🚫 Fake / Edited Screenshot", callback_data=f"rej_fake_{target_user_id}")],
            [InlineKeyboardButton("⏳ Old Screenshot", callback_data=f"rej_old_{target_user_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"rej_back_{target_user_id}")],
        ]
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(keyboard))

    # ---- BACK TO APPROVE / REJECT ----
    elif data.startswith("rej_back_"):
        target_user_id = int(data.split("_")[2])
        keyboard = [
            [
                InlineKeyboardButton("✅ Approve (30 Days)", callback_data=f"approve_{target_user_id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"reject_menu_{target_user_id}"),
            ]
        ]
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(keyboard))

    # ---- REJECT: FAKE / EDITED ----
    elif data.startswith("rej_fake_"):
        target_user_id = int(data.split("_")[2])
        await query.edit_message_caption(
            caption=f"{query.message.caption}\n\n❌ **REJECTED (Fake / Edited Screenshot)**",
            parse_mode="Markdown",
        )
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text="❌ உங்கள் பேமெண்ட் ஸ்கிரீன்ஷாட் **எடிட் செய்யப்பட்டதாகவோ அல்லது போலியானதாகவோ (Fake/Edited)** உள்ளது. தயவுசெய்து சரியான ஸ்கிரீன்ஷாட்டை அனுப்பவும்.",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Could not notify rejected user {target_user_id}: {e}")

    # ---- REJECT: OLD SCREENSHOT ----
    elif data.startswith("rej_old_"):
        target_user_id = int(data.split("_")[2])
        await query.edit_message_caption(
            caption=f"{query.message.caption}\n\n❌ **REJECTED (Old Screenshot)**",
            parse_mode="Markdown",
        )
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text="❌ நீங்கள் அனுப்பியது **பழைய பேமெண்ட் ஸ்கிரீன்ஷாட் (Old Screenshot)** ஆகும். தயவுசெய்து புதிய கட்டணம் செலுத்தி ஸ்கிரீன்ஷாட்டை அனுப்பவும்.",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Could not notify rejected user {target_user_id}: {e}")


# ================= ADMIN GROUP BROADCAST (VIDEO OR URL) =================
async def handle_admin_group_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message:
        return

    subscribers = get_active_subscribers()
    if not subscribers:
        logger.info("No active subscribers to send content to.")
        return

    # 1. If a direct Video is posted in the group
    if message.video:
        file_id = message.video.file_id
        caption = message.caption or ""
        for sub in subscribers:
            try:
                await context.bot.send_video(chat_id=sub["user_id"], video=file_id, caption=caption)
            except Exception as e:
                logger.error(f"Failed sending video to {sub['user_id']}: {e}")
        return

    # 2. If a link (Twitter/X, website video URL, etc.) is posted in the group
    text = message.text or message.caption or ""
    urls = re.findall(r"https?://\S+", text)
    if urls:
        url = urls[0]
        status_msg = await message.reply_text("⏳ Downloading video from link...")
        file_path = download_video_from_url(url)

        if file_path and os.path.exists(file_path):
            sent_count = 0
            for sub in subscribers:
                try:
                    with open(file_path, "rb") as video_file:
                        await context.bot.send_video(chat_id=sub["user_id"], video=video_file)
                    sent_count += 1
                except Exception as e:
                    logger.error(f"Failed sending downloaded video to {sub['user_id']}: {e}")
            try:
                os.remove(file_path)
            except OSError:
                pass
            await status_msg.edit_text(f"✅ Video sent to {sent_count} active subscribers.")
        else:
            await status_msg.edit_text("⚠️ Could not download video from that link (maybe unsupported or >48MB).")


# ================= SCHEDULED 5-DAY REMINDER JOB =================
async def check_expiring_subscriptions(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.datetime.utcnow()
    five_days_later = now + datetime.timedelta(days=5)

    expiring_users = list(
        users_col.find(
            {
                "expiry_date": {"$gt": now, "$lte": five_days_later},
                "reminded": {"$ne": True},
            }
        )
    )

    keyboard = [[InlineKeyboardButton(f"💳 Pay Now (₹{PLAN_AMOUNT})", callback_data="pay_now")]]
    reply_markup = InlineKeyboardMarkup(keyboard)

    for user in expiring_users:
        try:
            expiry_str = user["expiry_date"].strftime("%Y-%m-%d")
            caption = (
                f"⏰ **Next Month Recharge Reminder**\n\n"
                f"உங்கள் சந்தா இன்னும் சில நாட்களில் (`{expiry_str}`) முடிவடைய உள்ளது.\n"
                "தொடர்ந்து வீடியோக்கள் பெற கீழே உள்ள **Pay Now** பட்டனை அழுத்தி ரீசார்ஜ் செய்யவும்."
            )
            await context.bot.send_photo(
                chat_id=user["user_id"],
                photo=REMINDER_IMAGE_URL,
                caption=caption,
                parse_mode="Markdown",
                reply_markup=reply_markup,
            )
            users_col.update_one({"user_id": user["user_id"]}, {"$set": {"reminded": True}})
        except Exception as e:
            logger.error(f"Failed to send reminder to {user['user_id']}: {e}")


# ================= MAIN =================
def main():
    # Start Flask in background for Render health checks
    threading.Thread(target=run_flask, daemon=True).start()

    application = Application.builder().token(BOT_TOKEN).build()

    # User Commands & Callbacks
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(pay_now_callback, pattern="^pay_now$"))
    application.add_handler(
        CallbackQueryHandler(admin_decision_callback, pattern="^(approve_|reject_menu_|rej_)")
    )

    # User sends payment screenshot (private chat only)
    application.add_handler(
        MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, handle_payment_screenshot)
    )

    # Admin Group content broadcast (Videos or URLs)
    application.add_handler(
        MessageHandler(
            filters.Chat(chat_id=ADMIN_GROUP_ID) & (filters.VIDEO | filters.TEXT | filters.CAPTION),
            handle_admin_group_content,
        )
    )

    # Check every 6 hours for users within 5 days of expiry
    if application.job_queue:
        application.job_queue.run_repeating(check_expiring_subscriptions, interval=21600, first=60)

    logger.info("Bot started...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
