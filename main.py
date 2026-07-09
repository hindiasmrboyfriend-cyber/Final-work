"""
Gatekeeper — Telegram Subscription Bot (standalone, deploy-ready).

Runs a FastAPI web server (for Render health checks) + Telegram bot polling loop
in the same process. Uses MongoDB for storage.

Env vars required:
    TELEGRAM_BOT_TOKEN   -> from @BotFather
    ADMIN_TELEGRAM_ID    -> your numeric Telegram ID (e.g. 5415893481)
    GROUP_ID             -> your private group ID (e.g. -1004240051866)
    UPI_ID               -> UPI address (e.g. Q104079253@ybl)
    UPI_PAYEE_NAME       -> Name to show in UPI intent (e.g. Admin)
    MONGO_URL            -> MongoDB connection string (MongoDB Atlas free tier works)
    DB_NAME              -> Database name (e.g. gatekeeper)
    PORT                 -> injected by Render (defaults to 8000 locally)
"""
import os
import io
import logging
import asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
from contextlib import asynccontextmanager

import qrcode
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("gatekeeper")

# ---------------- Config ----------------
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_TELEGRAM_ID", "0"))
GROUP_ID = int(os.environ.get("GROUP_ID", "0"))
UPI_ID = os.environ.get("UPI_ID", "")
PAYEE_NAME = os.environ.get("UPI_PAYEE_NAME", "Admin")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "gatekeeper")

PLANS = {
    "plan_30d": {"id": "plan_30d", "name": "30 Day Access", "price": 55,
                 "duration_seconds": 30 * 24 * 60 * 60, "label": "₹55 · 30 days"},
    "plan_test": {"id": "plan_test", "name": "5 Minute Test", "price": 1,
                  "duration_seconds": 5 * 60, "label": "₹1 · 5 min test"},
}

# ---------------- DB ----------------
mongo_client = AsyncIOMotorClient(MONGO_URL)
db = mongo_client[DB_NAME]

# ---------------- Helpers ----------------
def build_upi_uri(amount: float, note: str = "Subscription") -> str:
    return f"upi://pay?pa={UPI_ID}&pn={quote(PAYEE_NAME)}&am={amount}&cu=INR&tn={quote(note)}"


def generate_qr_bytes(data: str) -> bytes:
    qr = qrcode.QRCode(version=1, box_size=10, border=2,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


def plans_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton(p["label"], callback_data=f"buy:{p['id']}")]
                                  for p in PLANS.values()])


# ---------------- Bot Handlers ----------------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    await db.users.update_one(
        {"telegram_id": u.id},
        {"$set": {
            "telegram_id": u.id, "username": u.username or "",
            "first_name": u.first_name or "", "last_name": u.last_name or "",
            "last_seen": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    await update.message.reply_text(
        f"👋 Welcome {u.first_name or 'there'}!\n\n"
        "This bot gives you paid access to our private group.\n\nChoose a plan below 👇",
        reply_markup=plans_keyboard(),
    )


async def cmd_plans(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Choose a plan:", reply_markup=plans_keyboard())


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Commands:\n/start – Start\n/plans – Show plans\n/status – Your subscription\n/help – This message"
    )


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    sub = await db.subscriptions.find_one({"user_id": update.effective_user.id, "status": "active"})
    if not sub:
        await update.message.reply_text("You don't have an active subscription. Use /plans to subscribe.")
        return
    expires = datetime.fromisoformat(sub["expires_at"])
    mins = int((expires - datetime.now(timezone.utc)).total_seconds() // 60)
    await update.message.reply_text(
        f"✅ Active plan: {PLANS.get(sub['plan_id'], {}).get('name', sub['plan_id'])}\n"
        f"Expires: {expires.strftime('%Y-%m-%d %H:%M UTC')}\nTime left: {mins} minutes"
    )


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""

    if data.startswith("buy:"):
        await send_payment_instructions(q, data.split(":", 1)[1])
        return

    if data.startswith(("approve:", "reject:")):
        action, payment_id = data.split(":", 1)
        if q.from_user.id != ADMIN_ID:
            await q.answer("Only admin can perform this action.", show_alert=True)
            return
        if action == "approve":
            await approve_payment(q, payment_id)
        else:
            await reject_payment(q, payment_id)


async def send_payment_instructions(q, plan_id: str):
    plan = PLANS.get(plan_id)
    if not plan:
        await q.message.reply_text("Invalid plan.")
        return
    user = q.from_user
    payment_id = f"{user.id}_{int(datetime.now(timezone.utc).timestamp())}"
    await db.payments.insert_one({
        "payment_id": payment_id, "user_id": user.id,
        "username": user.username or "", "first_name": user.first_name or "",
        "plan_id": plan_id, "amount": plan["price"],
        "status": "awaiting_screenshot",
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    qr_bytes = generate_qr_bytes(build_upi_uri(plan["price"], f"Sub-{plan_id}"))
    caption = (
        f"💳 *{plan['name']}* — ₹{plan['price']}\n\n"
        f"1. Pay ₹{plan['price']} to UPI ID:\n`{UPI_ID}`\n"
        "2. Or scan the QR code above using any UPI app\n"
        "3. After paying, *send the payment screenshot here* to this chat\n\n"
        "Your access will be granted after admin approval."
    )
    await q.message.reply_photo(
        photo=InputFile(io.BytesIO(qr_bytes), filename="upi_qr.png"),
        caption=caption, parse_mode="Markdown",
    )
    await db.users.update_one({"telegram_id": user.id},
                              {"$set": {"pending_payment_id": payment_id}})


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    u = await db.users.find_one({"telegram_id": user.id})
    pending_id = u.get("pending_payment_id") if u else None
    if not pending_id:
        await update.message.reply_text("Please use /plans first and choose a plan before sending a screenshot.")
        return
    payment = await db.payments.find_one({"payment_id": pending_id})
    if not payment or payment["status"] not in ("awaiting_screenshot", "rejected"):
        await update.message.reply_text("No active payment request found. Please /plans again.")
        return

    photo = update.message.photo[-1]
    await db.payments.update_one(
        {"payment_id": pending_id},
        {"$set": {"status": "pending_approval", "screenshot_file_id": photo.file_id,
                  "submitted_at": datetime.now(timezone.utc).isoformat()}},
    )

    plan = PLANS.get(payment["plan_id"], {})
    admin_caption = (
        f"🔔 *New Payment Submitted*\n\n"
        f"User: {user.first_name or ''} (@{user.username or 'no_username'})\n"
        f"Telegram ID: `{user.id}`\n"
        f"Plan: {plan.get('name', payment['plan_id'])}\n"
        f"Amount: ₹{payment['amount']}\n"
        f"Payment ID: `{pending_id}`"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"approve:{pending_id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"reject:{pending_id}"),
    ]])
    try:
        await ctx.bot.send_photo(chat_id=ADMIN_ID, photo=photo.file_id,
                                 caption=admin_caption, parse_mode="Markdown",
                                 reply_markup=kb)
    except Exception as e:
        logger.error(f"Failed to send screenshot to admin: {e}")
        await update.message.reply_text("Could not reach admin. Please contact support.")
        return
    await update.message.reply_text(
        "✅ Screenshot received. Your payment is pending admin approval.\n"
        "You'll receive the group invite here as soon as it's approved."
    )


async def approve_payment(q, payment_id: str):
    payment = await db.payments.find_one({"payment_id": payment_id})
    if not payment:
        await q.message.reply_text("Payment not found.")
        return
    if payment["status"] == "approved":
        await q.message.reply_text("Already approved.")
        return
    plan = PLANS.get(payment["plan_id"])
    if not plan:
        await q.message.reply_text("Plan not found.")
        return

    user_id = payment["user_id"]
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=plan["duration_seconds"])

    await db.subscriptions.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id, "username": payment.get("username", ""),
            "first_name": payment.get("first_name", ""),
            "plan_id": payment["plan_id"], "amount": payment["amount"],
            "started_at": now.isoformat(), "expires_at": expires.isoformat(),
            "status": "active", "reminder_sent": False, "payment_id": payment_id,
        }}, upsert=True,
    )
    await db.payments.update_one({"payment_id": payment_id},
                                  {"$set": {"status": "approved",
                                            "approved_at": now.isoformat()}})

    try:
        invite = await q.get_bot().create_chat_invite_link(
            chat_id=GROUP_ID, member_limit=1,
            creates_join_request=False,
            name=f"sub_{user_id}_{int(now.timestamp())}",
        )
        invite_url = invite.invite_link
    except Exception as e:
        logger.error(f"Failed to create invite link: {e}")
        await q.message.reply_text(f"Approved in DB but could NOT create invite link: {e}")
        return

    try:
        await q.get_bot().send_message(
            chat_id=user_id,
            text=(
                f"🎉 Your payment is approved!\n\n"
                f"Plan: {plan['name']}\n"
                f"Expires: {expires.strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                f"👉 Join the group here (one-time link):\n{invite_url}"
            ),
        )
    except Exception as e:
        logger.error(f"Failed to DM user {user_id}: {e}")

    try:
        await q.edit_message_caption(
            caption=(q.message.caption or "") + "\n\n✅ *APPROVED* — invite sent.",
            parse_mode="Markdown",
        )
    except Exception:
        await q.message.reply_text("Approved and invite sent to user.")


async def reject_payment(q, payment_id: str):
    payment = await db.payments.find_one({"payment_id": payment_id})
    if not payment:
        await q.message.reply_text("Payment not found.")
        return
    await db.payments.update_one(
        {"payment_id": payment_id},
        {"$set": {"status": "rejected",
                  "rejected_at": datetime.now(timezone.utc).isoformat()}},
    )
    try:
        await q.get_bot().send_message(
            chat_id=payment["user_id"],
            text="❌ Your payment could not be verified and has been rejected. Please contact the admin or /plans to try again.",
        )
    except Exception as e:
        logger.error(f"Failed to notify user rejection: {e}")
    try:
        await q.edit_message_caption(
            caption=(q.message.caption or "") + "\n\n❌ *REJECTED*",
            parse_mode="Markdown",
        )
    except Exception:
        await q.message.reply_text("Rejected.")


# ---------------- Background scheduler ----------------
async def expiry_loop(app: Application):
    while True:
        try:
            await check_expirations(app)
        except Exception as e:
            logger.error(f"Expiry loop error: {e}")
        await asyncio.sleep(30)


async def check_expirations(app: Application):
    now = datetime.now(timezone.utc)
    async for sub in db.subscriptions.find({"status": "active"}):
        expires = datetime.fromisoformat(sub["expires_at"])
        duration = PLANS.get(sub.get("plan_id", ""), {}).get("duration_seconds", 0)

        # 2-day reminder (only for plans >= 3 days)
        if duration >= 3 * 24 * 3600 and not sub.get("reminder_sent"):
            if (expires - timedelta(days=2)) <= now < expires:
                try:
                    await app.bot.send_message(
                        chat_id=sub["user_id"],
                        text=f"⏰ Reminder: Your subscription expires on "
                             f"{expires.strftime('%Y-%m-%d %H:%M UTC')} (in ~2 days).\n"
                             "Use /plans to renew before it ends.",
                    )
                    await db.subscriptions.update_one({"user_id": sub["user_id"]},
                                                      {"$set": {"reminder_sent": True}})
                except Exception as e:
                    logger.error(f"Reminder DM failed for {sub['user_id']}: {e}")

        if now >= expires:
            await expire_user(app, sub)


async def expire_user(app: Application, sub: dict):
    user_id = sub["user_id"]
    try:
        await app.bot.ban_chat_member(chat_id=GROUP_ID, user_id=user_id)
        await asyncio.sleep(1)
        await app.bot.unban_chat_member(chat_id=GROUP_ID, user_id=user_id, only_if_banned=True)
    except Exception as e:
        logger.error(f"Failed to kick user {user_id}: {e}")
    await db.subscriptions.update_one(
        {"user_id": user_id},
        {"$set": {"status": "expired",
                  "expired_at": datetime.now(timezone.utc).isoformat()}},
    )
    try:
        await app.bot.send_message(
            chat_id=user_id,
            text="⏳ Your subscription has expired and you've been removed from the group. Use /plans to renew.",
        )
    except Exception as e:
        logger.error(f"Expiry DM failed for {user_id}: {e}")


# ---------------- FastAPI + Bot lifecycle ----------------
tg_app: Application | None = None
expiry_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_app, expiry_task
    if not (BOT_TOKEN and ADMIN_ID and GROUP_ID):
        logger.warning("Bot not configured. Skipping bot startup.")
        yield
        return

    tg_app = Application.builder().token(BOT_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", cmd_start))
    tg_app.add_handler(CommandHandler("plans", cmd_plans))
    tg_app.add_handler(CommandHandler("status", cmd_status))
    tg_app.add_handler(CommandHandler("help", cmd_help))
    tg_app.add_handler(CallbackQueryHandler(on_callback))
    tg_app.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, on_photo))

    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling(drop_pending_updates=True)
    expiry_task = asyncio.create_task(expiry_loop(tg_app))
    logger.info("Telegram bot started successfully.")
    yield
    logger.info("Shutting down bot...")
    if expiry_task:
        expiry_task.cancel()
    try:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
    except Exception as e:
        logger.error(f"Bot shutdown error: {e}")
    mongo_client.close()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def root():
    return {"status": "ok", "bot": "gatekeeper", "running": tg_app is not None}


@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ok",
        "bot_configured": bool(BOT_TOKEN and ADMIN_ID and GROUP_ID),
        "bot_running": tg_app is not None,
    })


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
