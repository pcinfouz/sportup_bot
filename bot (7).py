import os
import logging
import asyncio
import re
from threading import Thread

import aiopg
import httpx
from flask import Flask
from telegram import Update, MessageOriginChannel
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN    = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_KEY   = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
ADMIN_ID     = int(os.environ.get("ADMIN_ID", "0"))

CONTACT = "@gayratov"
PHONE   = "+998 95 630 80 00"

db_pool = None
last_gemini_error = "hali xato yo'q"

async def init_db():
    global db_pool
    db_pool = await aiopg.create_pool(DATABASE_URL)
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                CREATE TABLE IF NOT EXISTS posts (
                    id         SERIAL PRIMARY KEY,
                    channel_id BIGINT,
                    message_id BIGINT,
                    text       TEXT,
                    UNIQUE(channel_id, message_id)
                );
            """)
    logger.info("DB tayyor.")

async def save_post(channel_id, message_id, text):
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                INSERT INTO posts (channel_id, message_id, text)
                VALUES (%s, %s, %s)
                ON CONFLICT (channel_id, message_id)
                DO UPDATE SET text = EXCLUDED.text
            """, (channel_id, message_id, text or ""))

STOP = {"bormi", "bor", "kerak", "qancha", "narxi", "necha", "pul", "bormikan", "menga", "iltimos"}

async def search_posts(query):
    words = [w for w in re.split(r"\W+", query.lower()) if len(w) > 2 and w not in STOP]
    # "butsi", "butsilar", "butsini" hammasi topilishi uchun so'zning boshini olamiz
    stems = list({w[:5] if len(w) > 5 else w for w in words})
    if not stems:
        return []
    conditions = " OR ".join(["lower(text) LIKE %s"] * len(stems))
    sql = f"SELECT channel_id, message_id FROM posts WHERE {conditions} ORDER BY id DESC LIMIT 8"
    params = [f"%{s}%" for s in stems]
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()

GREETINGS = {"salom", "assalomu", "assalom", "hi", "hello", "hey", "привет", "ola"}
FAREWELLS = {"xayr", "hayr", "bye", "goodbye"}
THANKS    = {"rahmat", "raxmat", "tashakkur", "спасибо"}

def classify(text):
    tokens = set(re.split(r"\W+", text.lower().strip()))
    if tokens & GREETINGS: return "greeting"
    if tokens & FAREWELLS: return "farewell"
    if tokens & THANKS:    return "thanks"
    return "product"

async def ask_gemini(question):
    global last_gemini_error
    if not GEMINI_KEY:
        last_gemini_error = "GEMINI_API_KEY Render'da yo'q yoki bo'sh"
        return None
    prompt = (
        "Sen sportup.uz sport do'konining yordamchi botisan. "
        "Foydalanuvchi bilan o'zbek tilida, qisqa (2-3 jumla) va do'stona gaplash. "
        "Narx yoki mavjudlikni o'zingdan to'qima, bilmasang menejerga murojaat qilishni ayt.\n\n"
        f"Savol: {question}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                url,
                headers={"x-goog-api-key": GEMINI_KEY},
                json={"contents": [{"parts": [{"text": prompt}]}]},
            )
        if r.status_code != 200:
            last_gemini_error = f"{r.status_code}: {r.text[:400]}"
            logger.error(f"Gemini {last_gemini_error}")
            return None
        data = r.json()
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        last_gemini_error = f"{type(e).__name__}: {e}"
        logger.error(f"Gemini xato: {e}")
        return None

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! 👋 Sportup.uz botiga xush kelibsiz.\n"
        "Qaysi mahsulot kerakligini yozing, men kanaldan topib beraman."
    )

async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_ID or update.effective_user.id != ADMIN_ID:
        await update.message.reply_text(f"Sizning ID: {update.effective_user.id}")
        return
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM posts")
            n = (await cur.fetchone())[0]
    test = await ask_gemini("Salom, o'zingni tanishtir")
    await update.message.reply_text(
        f"Bazada postlar: {n}\nGemini: {'ishlayapti ✅' if test else 'XATO ❌'}\n"
        f"Oxirgi Gemini xato: {last_gemini_error}"
    )

async def handle_channel_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post or update.edited_channel_post
    if not msg:
        return
    text = msg.caption or msg.text or ""
    await save_post(msg.chat_id, msg.message_id, text)
    logger.info(f"Post saqlandi: {msg.chat_id}/{msg.message_id}")

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not (msg.text or msg.caption):
        return
    text = (msg.text or msg.caption).strip()

    # Admin kanaldan forward qilsa, eski postni bazaga saqlaydi
    origin = msg.forward_origin
    if ADMIN_ID and msg.from_user.id == ADMIN_ID and isinstance(origin, MessageOriginChannel):
        await save_post(origin.chat.id, origin.message_id, text)
        await msg.reply_text("✅ Post bazaga saqlandi.")
        return

    category = classify(text)
    if category == "greeting":
        await msg.reply_text("Assalomu alaykum! 😊\nQaysi mahsulot kerakligini ayting, kanaldan topib beraman.")
        return
    if category == "farewell":
        await msg.reply_text("Xayr! Yana murojaat qiling. 👋")
        return
    if category == "thanks":
        await msg.reply_text("Arzimaydi! 😊 Boshqa mahsulot kerak bo'lsa ayting.")
        return

    results = await search_posts(text)

    if results:
        await msg.reply_text(f"Topildi! {len(results)} ta mahsulot 👇")
        for channel_id, message_id in results:
            try:
                # copy_message rasm + matnni "forwarded" yozuvisiz yuboradi
                await ctx.bot.copy_message(
                    chat_id=msg.chat_id,
                    from_chat_id=channel_id,
                    message_id=message_id,
                )
            except Exception as e:
                logger.warning(f"Yuborib bo'lmadi: {e}")
    else:
        ai_reply = await ask_gemini(text)
        if ai_reply:
            await msg.reply_text(
                f"{ai_reply}\n\n📞 Bog'lanish uchun:\n👤 {CONTACT}\n📱 {PHONE}"
            )
        else:
            await msg.reply_text(
                "Uzr, hurmatli mijoz! 🙏\n\n"
                "Siz qidirayotgan mahsulot hozircha mavjud emas yoki tugagan.\n"
                "Tez orada yangi mahsulotlar keladi!\n\n"
                f"📞 Bog'lanish uchun:\n👤 {CONTACT}\n📱 {PHONE}\n\n"
                "Xizmatimizdan foydalanganingiz uchun rahmat! 😊"
            )

flask_app = Flask(__name__)

@flask_app.route("/")
def home():
    return "Bot ishlayapti!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host="0.0.0.0", port=port)

async def post_init(app):
    await init_db()

def main():
    # Python 3.14 da event loop avtomatik yaratilmaydi, shuning uchun o'zimiz yaratamiz
    asyncio.set_event_loop(asyncio.new_event_loop())
    Thread(target=run_flask, daemon=True).start()
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(MessageHandler(filters.ChatType.CHANNEL, handle_channel_post))
    app.add_handler(MessageHandler(
        (filters.TEXT | filters.CAPTION) & ~filters.COMMAND & filters.ChatType.PRIVATE,
        handle_message
    ))
    logger.info("Bot ishga tushdi.")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
