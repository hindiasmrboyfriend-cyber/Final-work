
Action: file_editor view /app/deploy_package/main.py
Observation: [Showing lines 1-432 of 432 total] /app/deploy_package/main.py:
1|"""
2|Gatekeeper — Telegram Subscription Bot (standalone, deploy-ready).
3|
4|Runs a FastAPI web server (for Render health checks) + Telegram bot polling loop
5|in the same process. Uses MongoDB for storage.
6|
7|Env vars required:
8|    TELEGRAM_BOT_TOKEN   -> from @BotFather
9|    ADMIN_TELEGRAM_ID    -> your numeric Telegram ID (e.g. 5415893481)
10|    GROUP_ID             -> your private group ID (e.g. -1004240051866)
11|    UPI_ID               -> UPI address (e.g. Q104079253@ybl)
12|    UPI_PAYEE_NAME       -> Name to show in UPI intent (e.g. Admin)
13|    MONGO_URL            -> MongoDB connection string (MongoDB Atlas free tier works)
14|    DB_NAME              -> Database name (e.g. gatekeeper)
15|    PORT                 -> injected by Render (defaults to 8000 locally)
16|"""
17|import os
18|import io
19|import logging
20|import asyncio
21|from datetime import datetime, timezone, timedelta
22|from urllib.parse import quote
23|from contextlib import asynccontextmanager
24|
25|import qrcode
26|from dotenv import load_dotenv
27|from fastapi import FastAPI
28|from fastapi.responses import JSONResponse
29|from motor.motor_asyncio import AsyncIOMotorClient
30|from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
31|from telegram.ext import (
32|    Application, CommandHandler, CallbackQueryHandler,
33|    MessageHandler, filters, ContextTypes,
34|)
35|
36|load_dotenv()
37|
38|logging.basicConfig(
39|    level=logging.INFO,
40|    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
41|)
42|logger = logging.getLogger("gatekeeper")
43|
44|# ---------------- Config ----------------
45|BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
46|ADMIN_ID = int(os.environ.get("ADMIN_TELEGRAM_ID", "0"))
47|GROUP_ID = int(os.environ.get("GROUP_ID", "0"))
48|UPI_ID = os.environ.get("UPI_ID", "")
49|PAYEE_NAME = os.environ.get("UPI_PAYEE_NAME", "Admin")
50|MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
51|DB_NAME = os.environ.get("DB_NAME", "gatekeeper")
52|
53|PLANS = {
54|    "plan_30d": {"id": "plan_30d", "name": "30 Day Access", "price": 55,
55|                 "duration_seconds": 30 * 24 * 60 * 60, "label": "₹55 · 30 days"},
56|    "plan_test": {"id": "plan_test", "name": "5 Minute Test", "price": 1,
57|                  "duration_seconds": 5 * 60, "label": "₹1 · 5 min test"},
58|}
59|
60|# ---------------- DB ----------------
61|mongo_client = AsyncIOMotorClient(MONGO_URL)
62|db = mongo_client[DB_NAME]
63|
64|# ---------------- Helpers ----------------
65|def build_upi_uri(amount: float, note: str = "Subscription") -> str:
66|    return f"upi://pay?pa={UPI_ID}&pn={quote(PAYEE_NAME)}&am={amount}&cu=INR&tn={quote(note)}"
67|
68|
69|def generate_qr_bytes(data: str) -> bytes:
70|    qr = qrcode.QRCode(version=1, box_size=10, border=2,
71|                       error_correction=qrcode.constants.ERROR_CORRECT_M)
72|    qr.add_data(data)
73|    qr.make(fit=True)
74|    img = qr.make_image(fill_color="black", back_color="white")
75|    buf = io.BytesIO()
76|    img.save(buf, format="PNG")
77|    buf.seek(0)
78|    return buf.getvalue()
79|
80|
81|def plans_keyboard():
82|    return InlineKeyboardMarkup([[InlineKeyboardButton(p["label"], callback_data=f"buy:{p['id']}")]
83|                                  for p in PLANS.values()])
84|
85|
86|# ---------------- Bot Handlers ----------------
87|async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
88|    u = update.effective_user
89|    await db.users.update_one(
90|        {"telegram_id": u.id},
91|        {"$set": {
92|            "telegram_id": u.id, "username": u.username or "",
93|            "first_name": u.first_name or "", "last_name": u.last_name or "",
94|            "last_seen": datetime.now(timezone.utc).isoformat(),
95|        }},
96|        upsert=True,
97|    )
98|    await update.message.reply_text(
99|        f"👋 Welcome {u.first_name or 'there'}!\n\n"
100|        "This bot gives you paid access to our private group.\n\nChoose a plan below 👇",
101|        reply_markup=plans_keyboard(),
102|    )
103|
104|
105|async def cmd_plans(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
106|    await update.message.reply_text("Choose a plan:", reply_markup=plans_keyboard())
107|
108|
109|async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
110|    await update.message.reply_text(
111|        "Commands:\n/start – Start\n/plans – Show plans\n/status – Your subscription\n/help – This message"
112|    )
113|
114|
115|async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
116|    sub = await db.subscriptions.find_one({"user_id": update.effective_user.id, "status": "active"})
117|    if not sub:
118|        await update.message.reply_text("You don't have an active subscription. Use /plans to subscribe.")
119|        return
120|    expires = datetime.fromisoformat(sub["expires_at"])
121|    mins = int((expires - datetime.now(timezone.utc)).total_seconds() // 60)
122|    await update.message.reply_text(
123|        f"✅ Active plan: {PLANS.get(sub['plan_id'], {}).get('name', sub['plan_id'])}\n"
124|        f"Expires: {expires.strftime('%Y-%m-%d %H:%M UTC')}\nTime left: {mins} minutes"
125|    )
126|
127|
128|async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
129|    q = update.callback_query
130|    await q.answer()
131|    data = q.data or ""
132|
133|    if data.startswith("buy:"):
134|        await send_payment_instructions(q, data.split(":", 1)[1])
135|        return
136|
137|    if data.startswith(("approve:", "reject:")):
138|        action, payment_id = data.split(":", 1)
139|        if q.from_user.id != ADMIN_ID:
140|            await q.answer("Only admin can perform this action.", show_alert=True)
141|            return
142|        if action == "approve":
143|            await approve_payment(q, payment_id)
144|        else:
145|            await reject_payment(q, payment_id)
146|
147|
148|async def send_payment_instructions(q, plan_id: str):
149|    plan = PLANS.get(plan_id)
150|    if not plan:
151|        await q.message.reply_text("Invalid plan.")
152|        return
153|    user = q.from_user
154|    payment_id = f"{user.id}_{int(datetime.now(timezone.utc).timestamp())}"
155|    await db.payments.insert_one({
156|        "payment_id": payment_id, "user_id": user.id,
157|        "username": user.username or "", "first_name": user.first_name or "",
158|        "plan_id": plan_id, "amount": plan["price"],
159|        "status": "awaiting_screenshot",
160|        "created_at": datetime.now(timezone.utc).isoformat(),
161|    })
162|    qr_bytes = generate_qr_bytes(build_upi_uri(plan["price"], f"Sub-{plan_id}"))
163|    caption = (
164|        f"💳 *{plan['name']}* — ₹{plan['price']}\n\n"
165|        f"1. Pay ₹{plan['price']} to UPI ID:\n`{UPI_ID}`\n"
166|        "2. Or scan the QR code above using any UPI app\n"
167|        "3. After paying, *send the payment screenshot here* to this chat\n\n"
168|        "Your access will be granted after admin approval."
169|    )
170|    await q.message.reply_photo(
171|        photo=InputFile(io.BytesIO(qr_bytes), filename="upi_qr.png"),
172|        caption=caption, parse_mode="Markdown",
173|    )
174|    await db.users.update_one({"telegram_id": user.id},
175|                              {"$set": {"pending_payment_id": payment_id}})
176|
177|
178|async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
179|    user = update.effective_user
180|    u = await db.users.find_one({"telegram_id": user.id})
181|    pending_id = u.get("pending_payment_id") if u else None
182|    if not pending_id:
183|        await update.message.reply_text("Please use /plans first and choose a plan before sending a screenshot.")
184|        return
185|    payment = await db.payments.find_one({"payment_id": pending_id})
186|    if not payment or payment["status"] not in ("awaiting_screenshot", "rejected"):
187|        await update.message.reply_text("No active payment request found. Please /plans again.")
188|        return
189|
190|    photo = update.message.photo[-1]
191|    await db.payments.update_one(
192|        {"payment_id": pending_id},
193|        {"$set": {"status": "pending_approval", "screenshot_file_id": photo.file_id,
194|                  "submitted_at": datetime.now(timezone.utc).isoformat()}},
195|    )
196|
197|    plan = PLANS.get(payment["plan_id"], {})
198|    admin_caption = (
199|        f"🔔 *New Payment Submitted*\n\n"
200|        f"User: {user.first_name or ''} (@{user.username or 'no_username'})\n"
201|        f"Telegram ID: `{user.id}`\n"
202|        f"Plan: {plan.get('name', payment['plan_id'])}\n"
203|        f"Amount: ₹{payment['amount']}\n"
204|        f"Payment ID: `{pending_id}`"
205|    )
206|    kb = InlineKeyboardMarkup([[
207|        InlineKeyboardButton("✅ Approve", callback_data=f"approve:{pending_id}"),
208|        InlineKeyboardButton("❌ Reject", callback_data=f"reject:{pending_id}"),
209|    ]])
210|    try:
211|        await ctx.bot.send_photo(chat_id=ADMIN_ID, photo=photo.file_id,
212|                                 caption=admin_caption, parse_mode="Markdown",
213|                                 reply_markup=kb)
214|    except Exception as e:
215|        logger.error(f"Failed to send screenshot to admin: {e}")
216|        await update.message.reply_text("Could not reach admin. Please contact support.")
217|        return
218|    await update.message.reply_text(
219|        "✅ Screenshot received. Your payment is pending admin approval.\n"
220|        "You'll receive the group invite here as soon as it's approved."
221|    )
222|
223|
224|async def approve_payment(q, payment_id: str):
225|    payment = await db.payments.find_one({"payment_id": payment_id})
226|    if not payment:
227|        await q.message.reply_text("Payment not found.")
228|        return
229|    if payment["status"] == "approved":
230|        await q.message.reply_text("Already approved.")
231|        return
232|    plan = PLANS.get(payment["plan_id"])
233|    if not plan:
234|        await q.message.reply_text("Plan not found.")
235|        return
236|
237|    user_id = payment["user_id"]
238|    now = datetime.now(timezone.utc)
239|    expires = now + timedelta(seconds=plan["duration_seconds"])
240|
241|    await db.subscriptions.update_one(
242|        {"user_id": user_id},
243|        {"$set": {
244|            "user_id": user_id, "username": payment.get("username", ""),
245|            "first_name": payment.get("first_name", ""),
246|            "plan_id": payment["plan_id"], "amount": payment["amount"],
247|            "started_at": now.isoformat(), "expires_at": expires.isoformat(),
248|            "status": "active", "reminder_sent": False, "payment_id": payment_id,
249|        }}, upsert=True,
250|    )
251|    await db.payments.update_one({"payment_id": payment_id},
252|                                  {"$set": {"status": "approved",
253|                                            "approved_at": now.isoformat()}})
254|
255|    try:
256|        invite = await q.get_bot().create_chat_invite_link(
257|            chat_id=GROUP_ID, member_limit=1,
258|            creates_join_request=False,
259|            name=f"sub_{user_id}_{int(now.timestamp())}",
260|        )
261|        invite_url = invite.invite_link
262|    except Exception as e:
263|        logger.error(f"Failed to create invite link: {e}")
264|        await q.message.reply_text(f"Approved in DB but could NOT create invite link: {e}")
265|        return
266|
267|    try:
268|        await q.get_bot().send_message(
269|            chat_id=user_id,
270|            text=(
271|                f"🎉 Your payment is approved!\n\n"
272|                f"Plan: {plan['name']}\n"
273|                f"Expires: {expires.strftime('%Y-%m-%d %H:%M UTC')}\n\n"
274|                f"👉 Join the group here (one-time link):\n{invite_url}"
275|            ),
276|        )
277|    except Exception as e:
278|        logger.error(f"Failed to DM user {user_id}: {e}")
279|
280|    try:
281|        await q.edit_message_caption(
282|            caption=(q.message.caption or "") + "\n\n✅ *APPROVED* — invite sent.",
283|            parse_mode="Markdown",
284|        )
285|    except Exception:
286|        await q.message.reply_text("Approved and invite sent to user.")
287|
288|
289|async def reject_payment(q, payment_id: str):
290|    payment = await db.payments.find_one({"payment_id": payment_id})
291|    if not payment:
292|        await q.message.reply_text("Payment not found.")
293|        return
294|    await db.payments.update_one(
295|        {"payment_id": payment_id},
296|        {"$set": {"status": "rejected",
297|                  "rejected_at": datetime.now(timezone.utc).isoformat()}},
298|    )
299|    try:
300|        await q.get_bot().send_message(
301|            chat_id=payment["user_id"],
302|            text="❌ Your payment could not be verified and has been rejected. Please contact the admin or /plans to try again.",
303|        )
304|    except Exception as e:
305|        logger.error(f"Failed to notify user rejection: {e}")
306|    try:
307|        await q.edit_message_caption(
308|            caption=(q.message.caption or "") + "\n\n❌ *REJECTED*",
309|            parse_mode="Markdown",
310|        )
311|    except Exception:
312|        await q.message.reply_text("Rejected.")
313|
314|
315|# ---------------- Background scheduler ----------------
316|async def expiry_loop(app: Application):
317|    while True:
318|        try:
319|            await check_expirations(app)
320|        except Exception as e:
321|            logger.error(f"Expiry loop error: {e}")
322|        await asyncio.sleep(30)
323|
324|
325|async def check_expirations(app: Application):
326|    now = datetime.now(timezone.utc)
327|    async for sub in db.subscriptions.find({"status": "active"}):
328|        expires = datetime.fromisoformat(sub["expires_at"])
329|        duration = PLANS.get(sub.get("plan_id", ""), {}).get("duration_seconds", 0)
330|
331|        # 2-day reminder (only for plans >= 3 days)
332|        if duration >= 3 * 24 * 3600 and not sub.get("reminder_sent"):
333|            if (expires - timedelta(days=2)) <= now < expires:
334|                try:
335|                    await app.bot.send_message(
336|                        chat_id=sub["user_id"],
337|                        text=f"⏰ Reminder: Your subscription expires on "
338|                             f"{expires.strftime('%Y-%m-%d %H:%M UTC')} (in ~2 days).\n"
339|                             "Use /plans to renew before it ends.",
340|                    )
341|                    await db.subscriptions.update_one({"user_id": sub["user_id"]},
342|                                                      {"$set": {"reminder_sent": True}})
343|                except Exception as e:
344|                    logger.error(f"Reminder DM failed for {sub['user_id']}: {e}")
345|
346|        if now >= expires:
347|            await expire_user(app, sub)
348|
349|
350|async def expire_user(app: Application, sub: dict):
351|    user_id = sub["user_id"]
352|    try:
353|        await app.bot.ban_chat_member(chat_id=GROUP_ID, user_id=user_id)
354|        await asyncio.sleep(1)
355|        await app.bot.unban_chat_member(chat_id=GROUP_ID, user_id=user_id, only_if_banned=True)
356|    except Exception as e:
357|        logger.error(f"Failed to kick user {user_id}: {e}")
358|    await db.subscriptions.update_one(
359|        {"user_id": user_id},
360|        {"$set": {"status": "expired",
361|                  "expired_at": datetime.now(timezone.utc).isoformat()}},
362|    )
363|    try:
364|        await app.bot.send_message(
365|            chat_id=user_id,
366|            text="⏳ Your subscription has expired and you've been removed from the group. Use /plans to renew.",
367|        )
368|    except Exception as e:
369|        logger.error(f"Expiry DM failed for {user_id}: {e}")
370|
371|
372|# ---------------- FastAPI + Bot lifecycle ----------------
373|tg_app: Application | None = None
374|expiry_task: asyncio.Task | None = None
375|
376|
377|@asynccontextmanager
378|async def lifespan(app: FastAPI):
379|    global tg_app, expiry_task
380|    if not (BOT_TOKEN and ADMIN_ID and GROUP_ID):
381|        logger.warning("Bot not configured. Skipping bot startup.")
382|        yield
383|        return
384|
385|    tg_app = Application.builder().token(BOT_TOKEN).build()
386|    tg_app.add_handler(CommandHandler("start", cmd_start))
387|    tg_app.add_handler(CommandHandler("plans", cmd_plans))
388|    tg_app.add_handler(CommandHandler("status", cmd_status))
389|    tg_app.add_handler(CommandHandler("help", cmd_help))
390|    tg_app.add_handler(CallbackQueryHandler(on_callback))
391|    tg_app.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, on_photo))
392|
393|    await tg_app.initialize()
394|    await tg_app.start()
395|    await tg_app.updater.start_polling(drop_pending_updates=True)
396|    expiry_task = asyncio.create_task(expiry_loop(tg_app))
397|    logger.info("Telegram bot started successfully.")
398|    yield
399|    logger.info("Shutting down bot...")
400|    if expiry_task:
401|        expiry_task.cancel()
402|    try:
403|        await tg_app.updater.stop()
404|        await tg_app.stop()
405|        await tg_app.shutdown()
406|    except Exception as e:
407|        logger.error(f"Bot shutdown error: {e}")
408|    mongo_client.close()
409|
410|
411|app = FastAPI(lifespan=lifespan)
412|
413|
414|@app.get("/")
415|async def root():
416|    return {"status": "ok", "bot": "gatekeeper", "running": tg_app is not None}
417|
418|
419|@app.get("/health")
420|async def health():
421|    return JSONResponse({
422|        "status": "ok",
423|        "bot_configured": bool(BOT_TOKEN and ADMIN_ID and GROUP_ID),
424|        "bot_running": tg_app is not None,
425|    })
426|
427|
428|if __name__ == "__main__":
429|    import uvicorn
430|    port = int(os.environ.get("PORT", "8000"))
431|    uvicorn.run(app, host="0.0.0.0", port=port)
432|
[End of file]