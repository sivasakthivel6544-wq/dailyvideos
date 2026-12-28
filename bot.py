import os
import io
import html
import logging
import asyncio
from datetime import datetime, timedelta, timezone
from threading import Thread

import qrcode
from flask import Flask
from pymongo import MongoClient, ReturnDocument
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden, RetryAfter, TelegramError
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
NEW_UPI_ID = os.getenv("NEW_UPI_ID", "otherupi@bank")
PLAN_AMOUNT = os.getenv("PLAN_AMOUNT", "199")
WELCOME_IMAGE_URL = os.getenv("WELCOME_IMAGE_URL", "")
PAYMENT_IMAGE_URL = os.getenv("PAYMENT_IMAGE_URL", "")
REMINDER_IMAGE_URL = os.getenv("REMINDER_IMAGE_URL", "")

BROADCAST_SLEEP_SECONDS = 0.04
AUTO_APPROVE_SECONDS = 600  # 10 minutes

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")

# --- Database Setup (MongoDB) ---
mongo_client = None
users_col = None
if MONGO_URI:
    try:
        mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        db = mongo_client["telegram_subscription_bot"]
        users_col = db["users"]
        users_col.create_index("user_id", unique=True)
        users_col.create_index([("status", 1), ("expiry_date", 1)])
        users_col.create_index([("payment_status", 1), ("pending_since", 1)])
        logger.info("MongoDB client initialized.")
    except Exception as e:
        logger.error(f"MongoDB connection error: {e}")
else:
    logger.error("MONGO_URI is not set!")

# Track in-memory timers & background tasks
pending_timers: dict[int, asyncio.Task] = {}
background_tasks: set[asyncio.Task] = set()

# --- Flask App for Render Health Check ---
app = Flask(__name__)


@app.route("/")
def health_check():
    return "Bot is running!", 200


def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# --- Helper Functions ---
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def generate_upi_qr(amount: str, upi_id: str) -> io.BytesIO:
    upi_url = f"upi://pay?pa={upi_id}&pn=Subscription&am={amount}&cu=INR"
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(upi_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    img.save(bio, format="PNG")
    bio.seek(0)
    return bio


def build_approval_message(expiry_str: str) -> str:
    return (
        f"🎉 <b>Payment Approved!</b>\n"
        f"Your subscription is active until <b>{expiry_str}</b>.\n"
        f"You will now receive daily videos automatically in this bot.\n"
        f"(No extra group, videos received in this bot)"
    )


def approve_user_db(user_id: int) -> datetime | None:
    """Atomically claims a pending payment once and extends expiry by 30 days."""
    now = utc_now()
    if users_col is None:
        return now + timedelta(days=30)

    claimed = users_col.find_one_and_update(
        {"user_id": user_id, "payment_status": "pending"},
        {"$set": {"payment_status": "processing"}},
        return_document=ReturnDocument.BEFORE,
    )
    if not claimed:
        return None

    current_expiry = claimed.get("expiry_date")
    if current_expiry and current_expiry.tzinfo is None:
        current_expiry = current_expiry.replace(tzinfo=timezone.utc)

    base = current_expiry if (current_expiry and current_expiry > now) else now
    new_expiry = base + timedelta(days=30)

    users_col.update_one(
        {"user_id": user_id, "payment_status": "processing"},
        {
            "$set": {
                "status": "active",
                "expiry_date": new_expiry,
                "reminded": False,
                "payment_status": "approved",
            },
            "$unset": {"pending_since": "", "admin_msg_id": ""},
            "$inc": {"total_payments": 1},
        },
    )
    return new_expiry


async def send_with_retry(coro_factory, max_retries: int = 2):
    for attempt in range(max_retries + 1):
        try:
            return await coro_factory()
        except RetryAfter as e:
            if attempt == max_retries:
                raise
            await asyncio.sleep(float(e.retry_after) + 1.0)


async def finalize_auto_approve(bot, user_id: int, admin_chat_id: int, admin_msg_id: int | None):
    new_expiry = approve_user_db(user_id)
    if not new_expiry:
        return

    expiry_str = new_expiry.strftime("%Y-%m-%d")

    if admin_chat_id and admin_msg_id:
        new_caption = (
            f"🤖 <b>AUTO-APPROVED (10 Min Timeout)</b>\n"
            f"User ID: <code>{user_id}</code>\n"
            f"Valid until: <code>{expiry_str}</code>"
        )
        try:
            await bot.edit_message_caption(
                chat_id=admin_chat_id,
                message_id=admin_msg_id,
                caption=new_caption,
                parse_mode="HTML",
            )
        except TelegramError as e:
            logger.warning(f"Could not edit auto-approved caption for {user_id}: {e}")

    user_msg = build_approval_message(expiry_str)
    try:
        await bot.send_message(chat_id=user_id, text=user_msg, parse_mode="HTML")
    except Forbidden:
        if users_col is not None:
            users_col.update_one({"user_id": user_id}, {"$set": {"status": "blocked"}})
        logger.info(f"Marked user {user_id} as blocked during auto-approve notify.")
    except Exception as e:
        logger.error(f"Could not notify auto-approved user {user_id}: {e}")


async def auto_approve_task(bot, user_id: int, admin_chat_id: int, admin_msg_id: int):
    try:
        await asyncio.sleep(AUTO_APPROVE_SECONDS)
        await finalize_auto_approve(bot, user_id, admin_chat_id, admin_msg_id)
    except asyncio.CancelledError:
        logger.info(f"Auto-approve timer cancelled for user {user_id} (handled by admin).")
    finally:
        pending_timers.pop(user_id, None)


# --- Bot Handlers ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if users_col is not None:
        try:
            users_col.update_one(
                {"user_id": user.id},
                {
                    "$setOnInsert": {"username": user.username, "status": "inactive"},
                    "$set": {"username": user.username},
                },
                upsert=True,
            )
        except Exception as e:
            logger.error(f"DB error in /start: {e}")

    keyboard = [
        [InlineKeyboardButton("💳 Pay Now", callback_data="pay_now")],
        [InlineKeyboardButton("👤 Contact Admin", url=f"https://t.me/{ADMIN_USERNAME}")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    safe_name = html.escape(user.first_name or "there")
    caption = (
        f"👋 Welcome, <b>{safe_name}</b>!\n\n"
        f"Get access to our Daily Videos for 30 days.\n"
        f"💰 Plan Amount: ₹{html.escape(str(PLAN_AMOUNT))}\n\n"
        "Click <b>Pay Now</b> below to get the payment QR code."
    )

    if WELCOME_IMAGE_URL:
        try:
            await update.message.reply_photo(
                photo=WELCOME_IMAGE_URL,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            return
        except Exception as e:
            logger.error(f"Failed to send WELCOME_IMAGE_URL: {e}")

    await update.message.reply_text(caption, reply_markup=reply_markup, parse_mode="HTML")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Admins only.")
        return

    if users_col is None:
        await update.message.reply_text("❌ Database is not connected.")
        return

    now = utc_now()

    total_users = users_col.count_documents({})
    active_users = users_col.count_documents({"status": "active", "expiry_date": {"$gt": now}})
    expired_users = users_col.count_documents({
        "$or": [
            {"status": "expired"},
            {"status": "active", "expiry_date": {"$lte": now}},
        ]
    })
    blocked_users = users_col.count_documents({"status": "blocked"})

    payments_1 = users_col.count_documents({"total_payments": 1})
    payments_2 = users_col.count_documents({"total_payments": 2})
    payments_3 = users_col.count_documents({"total_payments": 3})
    payments_4 = users_col.count_documents({"total_payments": 4})
    payments_5_plus = users_col.count_documents({"total_payments": {"$gte": 5}})

    pipeline = [
        {"$group": {"_id": None, "total_payments": {"$sum": {"$ifNull": ["$total_payments", 0]}}}}
    ]
    agg_result = list(users_col.aggregate(pipeline))
    tracked_payments = agg_result[0]["total_payments"] if agg_result else 0

    legacy_paid_users = users_col.count_documents({
        "status": {"$in": ["active", "expired"]},
        "total_payments": {"$exists": False},
    })
    total_payments_count = tracked_payments + legacy_paid_users

    try:
        plan_price = int(float(PLAN_AMOUNT))
    except ValueError:
        plan_price = 199

    total_revenue = total_payments_count * plan_price

    stats_msg = (
        "📊 <b>Bot Statistics</b>\n\n"
        f"👥 <b>Total Started Users:</b> {total_users}\n"
        f"✅ <b>Active Subscribers:</b> {active_users}\n"
        f"⏳ <b>Expired (Not Renewed):</b> {expired_users}\n"
        f"🚫 <b>Blocked Users:</b> {blocked_users}\n"
        f"🧾 <b>Total Payments Approved:</b> {total_payments_count}\n"
        f"💰 <b>Total Revenue:</b> ₹{total_revenue:,}\n\n"
        "🔄 <b>சந்தா புதுப்பிப்பு விவரங்கள்:</b>\n"
        f"• 1 முறை செலுத்தியவர்கள்: {payments_1}\n"
        f"• 2 முறை செலுத்தியவர்கள்: {payments_2}\n"
        f"• 3 முறை செலுத்தியவர்கள்: {payments_3}\n"
        f"• 4 முறை செலுத்தியவர்கள்: {payments_4}\n"
        f"• 5-க்கு மேல் செலுத்தியவர்கள்: {payments_5_plus}"
    )

    await update.message.reply_text(stats_msg, parse_mode="HTML")


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "pay_now":
        caption = "Choose your payment app to scan and pay:"
        keyboard = [
            [InlineKeyboardButton("Google Pay", callback_data="pay_gpay")],
            [InlineKeyboardButton("PhonePe", callback_data="pay_phonepe")],
            [InlineKeyboardButton("Paytm", callback_data="pay_paytm")],
            [InlineKeyboardButton("Other UPI Apps", callback_data="pay_other")],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        if PAYMENT_IMAGE_URL:
            try:
                await query.message.reply_photo(
                    photo=PAYMENT_IMAGE_URL,
                    caption=caption,
                    reply_markup=reply_markup,
                )
                return
            except Exception as e:
                logger.error(f"Failed to send PAYMENT_IMAGE_URL: {e}")

        await query.message.reply_text(caption, reply_markup=reply_markup)

    elif data.startswith("pay_"):
        upi_to_use = UPI_ID if data == "pay_gpay" else NEW_UPI_ID

        qr_img = generate_upi_qr(PLAN_AMOUNT, upi_to_use)
        caption = (
            f"📲 <b>Scan &amp; Pay ₹{html.escape(str(PLAN_AMOUNT))}</b>\n"
            f"UPI ID: <code>{html.escape(upi_to_use)}</code>\n\n"
            "After paying, <b>send the payment screenshot here</b>.\n"
            "Once approved by Admin, your 30-day subscription will start immediately!"
        )
        await query.message.reply_photo(photo=qr_img, caption=caption, parse_mode="HTML")

    elif data.startswith(("approve_", "fake_", "old_")):
        if query.from_user.id != ADMIN_ID:
            await query.answer("Admins only.", show_alert=True)
            return

        current_caption = query.message.caption or ""
        if "APPROVED" in current_caption or "REJECTED" in current_caption:
            await query.answer("Already processed.", show_alert=True)
            return

        action, raw_id = data.split("_", 1)
        target_user_id = int(raw_id)

        existing_task = pending_timers.pop(target_user_id, None)
        if existing_task and not existing_task.done():
            existing_task.cancel()

        contact_button = [[InlineKeyboardButton("👤 Contact Admin", url=f"https://t.me/{ADMIN_USERNAME}")]]
        reply_markup = InlineKeyboardMarkup(contact_button)

        if action == "approve":
            new_expiry = approve_user_db(target_user_id)
            if not new_expiry:
                await query.answer("Already approved or no pending payment.", show_alert=True)
                try:
                    await query.edit_message_caption(
                        caption=f"ℹ️ <b>Already processed</b>\nUser ID: <code>{target_user_id}</code>",
                        parse_mode="HTML",
                    )
                except TelegramError:
                    pass
                return

            expiry_str = new_expiry.strftime("%Y-%m-%d")
            new_caption = (
                f"✅ <b>APPROVED</b>\nUser ID: <code>{target_user_id}</code>\n"
                f"Valid until: <code>{expiry_str}</code>"
            )
            user_msg = build_approval_message(expiry_str)

        elif action == "fake":
            if users_col is not None:
                users_col.update_one(
                    {"user_id": target_user_id},
                    {
                        "$set": {"payment_status": "rejected"},
                        "$unset": {"pending_since": "", "admin_msg_id": ""},
                    },
                )
            new_caption = f"❌ <b>REJECTED (Fake/Edited)</b>\nUser ID: <code>{target_user_id}</code>"
            user_msg = (
                "❌ <b>This appears to be a fake or edited screenshot.</b>\n"
                "Please send a valid payment screenshot to activate your subscription."
            )

        elif action == "old":
            if users_col is not None:
                users_col.update_one(
                    {"user_id": target_user_id},
                    {
                        "$set": {"payment_status": "rejected"},
                        "$unset": {"pending_since": "", "admin_msg_id": ""},
                    },
                )
            new_caption = f"❌ <b>REJECTED (Old)</b>\nUser ID: <code>{target_user_id}</code>"
            user_msg = (
                "❌ <b>This screenshot is old or already used.</b>\n"
                "Please provide a new payment screenshot."
            )

        try:
            await query.edit_message_caption(caption=new_caption, parse_mode="HTML")
        except TelegramError as e:
            logger.warning(f"Could not edit approval caption: {e}")

        try:
            if action == "approve":
                await context.bot.send_message(chat_id=target_user_id, text=user_msg, parse_mode="HTML")
            else:
                await context.bot.send_message(
                    chat_id=target_user_id,
                    text=user_msg,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
        except Forbidden:
            if users_col is not None:
                users_col.update_one({"user_id": target_user_id}, {"$set": {"status": "blocked"}})
            logger.info(f"Marked user {target_user_id} as blocked during decision notify.")
        except Exception as e:
            logger.error(f"Could not notify user {target_user_id}: {e}")


async def handle_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_GROUP_ID and update.effective_chat.id == ADMIN_GROUP_ID:
        return
    if not ADMIN_ID:
        logger.error("ADMIN_ID is not configured; cannot forward screenshot.")
        return

    user = update.effective_user
    now = utc_now()

    if users_col is not None:
        existing_user = users_col.find_one({"user_id": user.id})
        if existing_user:
            status = existing_user.get("status")
            expiry_date = existing_user.get("expiry_date")
            if expiry_date and expiry_date.tzinfo is None:
                expiry_date = expiry_date.replace(tzinfo=timezone.utc)
            pay_status = existing_user.get("payment_status")

            if status == "active" and expiry_date and expiry_date > now:
                await update.message.reply_text("✅ நீங்கள் ஏற்கனவே ஆக்டிவ் சந்தாதாரராக உள்ளீர்கள்.")
                return
            elif pay_status == "pending":
                await update.message.reply_text(
                    "⏳ உங்கள் முந்தைய கட்டணச் சரிபார்ப்பு நிலுவையில் உள்ளது. தயவுசெய்து காத்திருக்கவும்."
                )
                return

    photo = update.message.photo[-1].file_id

    if users_col is not None:
        users_col.update_one(
            {"user_id": user.id},
            {
                "$set": {
                    "payment_status": "pending",
                    "pending_since": now,
                    "username": user.username,
                }
            },
            upsert=True,
        )

    old_task = pending_timers.pop(user.id, None)
    if old_task and not old_task.done():
        old_task.cancel()

    keyboard = [
        [InlineKeyboardButton("✅ Approve", callback_data=f"approve_{user.id}")],
        [
            InlineKeyboardButton("❌ Fake/Edited", callback_data=f"fake_{user.id}"),
            InlineKeyboardButton("❌ Old Screenshot", callback_data=f"old_{user.id}"),
        ],
    ]
    caption = (
        f"🧾 <b>New Payment Screenshot</b>\n"
        f"User: {html.escape(user.first_name or '')} (@{html.escape(user.username or 'none')})\n"
        f"User ID: <code>{user.id}</code>\n"
        f"⏱ <i>Auto-approves in 10 minutes if not processed.</i>"
    )

    try:
        sent_msg = await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo,
            caption=caption,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="HTML",
        )
    except TelegramError as e:
        logger.error(f"Failed to forward screenshot to admin {ADMIN_ID}: {e}")
        await update.message.reply_text(
            "⚠️ ஸ்கிரீன்ஷாட்டை அட்மினுக்கு அனுப்புவதில் சிக்கல். தயவுசெய்து சிறிது நேரம் கழித்து முயற்சிக்கவும்."
        )
        return

    if users_col is not None:
        users_col.update_one(
            {"user_id": user.id},
            {"$set": {"admin_msg_id": sent_msg.message_id}},
        )

    task = asyncio.create_task(
        auto_approve_task(context.bot, user.id, ADMIN_ID, sent_msg.message_id)
    )
    pending_timers[user.id] = task

    await update.message.reply_text(
        "⏳ <b>Payment Verification</b>\n\n"
        "Screenshot received! Payment verification may take a <b>maximum of 10 minutes</b>.\n"
        "Please wait while your payment is being verified.",
        parse_mode="HTML",
    )


async def send_media_without_caption(bot, uid: int, message):
    """Sends video/photo/document without caption; skips plain text messages."""
    if message.video:
        await send_with_retry(
            lambda: bot.send_video(
                chat_id=uid,
                video=message.video.file_id,
                supports_streaming=True,
            )
        )
        return "sent"

    if message.photo:
        await send_with_retry(
            lambda: bot.send_photo(
                chat_id=uid,
                photo=message.photo[-1].file_id,
            )
        )
        return "sent"

    if message.document:
        await send_with_retry(
            lambda: bot.send_document(
                chat_id=uid,
                document=message.document.file_id,
            )
        )
        return "sent"

    # Text-only messages are intentionally not broadcast so captions/text cannot leak
    return "skipped"


async def forward_admin_posts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    expected_chat_id = ADMIN_GROUP_ID if ADMIN_GROUP_ID else ADMIN_ID
    if not expected_chat_id or update.effective_chat.id != expected_chat_id or users_col is None:
        return

    message = update.message
    if message.text and not (message.video or message.photo or message.document):
        return

    now = utc_now()
    active_users = list(users_col.find({"status": "active", "expiry_date": {"$gt": now}}))
    if not active_users:
        return

    async def broadcast_job():
        sent_count = 0
        failed_count = 0
        for user in active_users:
            uid = user["user_id"]
            try:
                status = await send_media_without_caption(context.bot, uid, message)
                if status == "sent":
                    sent_count += 1
                await asyncio.sleep(BROADCAST_SLEEP_SECONDS)
            except Forbidden:
                failed_count += 1
                users_col.update_one({"user_id": uid}, {"$set": {"status": "blocked"}})
                logger.info(f"Marked user {uid} as blocked after broadcast Forbidden.")
            except Exception as e:
                failed_count += 1
                logger.error(f"Failed to send post to {uid}: {e}")

        if ADMIN_ID:
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        "📡 <b>Broadcast Complete (No Caption)</b>\n"
                        f"✅ Sent: {sent_count}\n"
                        f"❌ Failed/Blocked: {failed_count}"
                    ),
                    parse_mode="HTML",
                )
            except TelegramError:
                pass

    task = asyncio.create_task(broadcast_job())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def process_pending_auto_approvals(application: Application):
    """Recovers auto-approvals after Render restarts/sleeps."""
    if users_col is None:
        return

    cutoff = utc_now() - timedelta(seconds=AUTO_APPROVE_SECONDS)
    stale_pending = list(
        users_col.find(
            {
                "payment_status": "pending",
                "pending_since": {"$lte": cutoff},
            }
        )
    )

    for doc in stale_pending:
        uid = doc["user_id"]
        admin_msg_id = doc.get("admin_msg_id")
        task = pending_timers.pop(uid, None)
        if task and not task.done():
            task.cancel()
        await finalize_auto_approve(application.bot, uid, ADMIN_ID, admin_msg_id)


async def check_expirations(application: Application):
    if users_col is None:
        return

    now = utc_now()
    five_days_later = now + timedelta(days=5)

    users_col.update_many(
        {"status": "active", "expiry_date": {"$lte": now}},
        {"$set": {"status": "expired"}},
    )

    expiring_users = list(
        users_col.find(
            {
                "status": "active",
                "expiry_date": {"$lte": five_days_later, "$gt": now},
                "reminded": {"$ne": True},
            }
        )
    )

    for user in expiring_users:
        user_id = user["user_id"]
        expiry_dt = user["expiry_date"]
        if expiry_dt.tzinfo is None:
            expiry_dt = expiry_dt.replace(tzinfo=timezone.utc)
        expiry_str = expiry_dt.strftime("%Y-%m-%d")

        keyboard = [[InlineKeyboardButton("🔄 Next Month Recharge", callback_data="pay_now")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        caption = (
            f"⏳ <b>Subscription Expiring Soon!</b>\n\n"
            f"Your plan expires on <b>{expiry_str}</b>.\n"
            "Renew now to continue receiving daily videos without interruption."
        )
        try:
            if REMINDER_IMAGE_URL:
                await application.bot.send_photo(
                    chat_id=user_id,
                    photo=REMINDER_IMAGE_URL,
                    caption=caption,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            else:
                await application.bot.send_message(
                    chat_id=user_id,
                    text=caption,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            users_col.update_one({"user_id": user_id}, {"$set": {"reminded": True}})
            await asyncio.sleep(BROADCAST_SLEEP_SECONDS)
        except Forbidden:
            users_col.update_one({"user_id": user_id}, {"$set": {"status": "blocked"}})
            logger.info(f"Marked user {user_id} as blocked during reminder.")
        except Exception as e:
            logger.error(f"Reminder failed for {user_id}: {e}")


# --- Main Async Function ---
async def main():
    Thread(target=run_flask, daemon=True).start()

    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CallbackQueryHandler(button_handler))

    screenshot_filter = filters.PHOTO & filters.ChatType.PRIVATE
    if ADMIN_ID:
        screenshot_filter &= ~filters.User(user_id=ADMIN_ID)
    application.add_handler(MessageHandler(screenshot_filter, handle_screenshot))

    admin_filter = (
        filters.Chat(chat_id=ADMIN_GROUP_ID) if ADMIN_GROUP_ID else filters.Chat(chat_id=ADMIN_ID)
    )
    application.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.PHOTO | filters.TEXT | filters.Document.ALL) & admin_filter & ~filters.COMMAND,
            forward_admin_posts,
        )
    )

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(check_expirations, "interval", hours=12, args=[application])
    scheduler.add_job(process_pending_auto_approvals, "interval", minutes=1, args=[application])
    scheduler.start()

    await application.initialize()
    await application.start()

    # Recover any pending approvals that already passed 10 minutes while offline
    await process_pending_auto_approvals(application)

    await application.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )

    logger.info("Bot is live and polling...")

    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    finally:
        for task in pending_timers.values():
            task.cancel()
        for task in list(background_tasks):
            task.cancel()
        scheduler.shutdown(wait=False)
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        if mongo_client is not None:
            mongo_client.close()


if __name__ == "__main__":
    asyncio.run(main())
