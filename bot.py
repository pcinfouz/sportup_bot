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
GEMINI_MODEL = "gemini-3.5-flash-lite"

# 👇 Shu yerga o'z Telegram ID'ingizni yozing (botga /status yozsangiz ID'ingizni ko'rsatadi).
ADMIN_ID = 8973810444

NOT_FOUND_TEXT = (
    "⚠️ Hozircha bu mahsulot bo\u2018yicha bazada ma\u2019lumot topilmadi.\n"
    "Lekin xavotir olmang! Menejerlarimiz sizga mavjud modellar, o\u2018lchamlar va narxlar "
    "bo\u2018yicha darhol to\u2018liq ma\u2019lumot berishadi 👇\n\n"
    "👨\u200d💼 Menejerlarimiz (Telegram):\n"
    "▫️ @gayratov\n"
    "▫️ @berdaliyev\n"
    "▫️ @berdaliyevw\n\n"
    "📞 Telefon raqamlarimiz:\n"
    "▪️ +998 95 630 80 00\n"
    "▪️ +998 77 625 33 09\n"
    "▪️ +998 95 365 06 07\n\n"
    "🌐 Barcha mahsulotlarni saytimizda ko\u2018ring: 👉 https://sportupuz.github.io/sportup/"
)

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
            await cur.execute("ALTER TABLE posts ADD COLUMN IF NOT EXISTS media_group_id TEXT")
    logger.info("DB tayyor.")

async def save_post(channel_id, message_id, text, group=None):
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                INSERT INTO posts (channel_id, message_id, text, media_group_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (channel_id, message_id)
                DO UPDATE SET
                    text = CASE WHEN EXCLUDED.text <> '' THEN EXCLUDED.text ELSE posts.text END,
                    media_group_id = COALESCE(EXCLUDED.media_group_id, posts.media_group_id)
            """, (channel_id, message_id, text or "", group))

STOP = {"bormi", "bor", "kerak", "qancha", "narxi", "necha", "pul", "bormikan", "menga", "iltimos"}

async def search_posts(query):
    """[(channel_id, [message_id, ...]), ...] qaytaradi (albom bo'lsa hamma rasmlari bilan)."""
    words = [w for w in re.split(r"\W+", query.lower()) if len(w) > 2 and w not in STOP]
    # butsi / butsa / butsilar hammasi topilishi uchun so'z boshini olamiz
    stems = list({w[:4] if len(w) >= 5 else w for w in words})
    if not stems:
        return []
    conditions = " OR ".join(["lower(text) LIKE %s"] * len(stems))
    sql = f"SELECT channel_id, message_id, media_group_id FROM posts WHERE {conditions} ORDER BY id DESC LIMIT 8"
    params = [f"%{s}%" for s in stems]
    out, seen = [], set()
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
            for channel_id, message_id, group in rows:
                key = (channel_id, group) if group else (channel_id, message_id)
                if key in seen:
                    continue
                seen.add(key)
                ids = [message_id]
                if group:
                    await cur.execute(
                        "SELECT message_id FROM posts WHERE channel_id=%s AND media_group_id=%s ORDER BY message_id",
                        (channel_id, group),
                    )
                    ids = [r[0] for r in await cur.fetchall()]
                out.append((channel_id, ids))
    return out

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
        "Sen Sportup jamoasi tomonidan yaratilgan aqlli yordamchisan (Sportup sport do'koni). "
        "O'zingni so'ralganda shunday tanishtir: 'Men Sportup tomonidan yaratilgan aqlli yordamchiman'. "
        "'sportup.uz' yoki boshqa sayt nomini aytma. O'zbek tilida, qisqa (2-3 jumla), do'stona va muloyim javob ber. "
        "Har javobing oxirida: 'Sizga biror narsa kerak bo'lsa yozing yoki menejerlarimizga murojaat qiling.' degan ma'noda bitta jumla qo'sh.\n"
        "QOIDA: Agar foydalanuvchi biror mahsulot, model, o'lcham, narx yoki mavjudlik haqida so'rasa, "
        "faqat bitta so'z yoz: NOPRODUCT (boshqa hech narsa yozma). "
        "Aks holda (salomlashish, kim ekaning, do'kon haqida umumiy savol, maslahat) oddiy javob ber. "
        "Narx yoki mavjudlikni o'zingdan to'qima.\n\n"
        f"Foydalanuvchi: {question}"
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
    group = f"ch:{msg.media_group_id}" if msg.media_group_id else None
    await save_post(msg.chat_id, msg.message_id, text, group)
    logger.info(f"Post saqlandi: {msg.chat_id}/{msg.message_id}")

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    text = (msg.text or msg.caption or "").strip()

    # Admin kanaldan forward qilsa, eski postni bazaga saqlaydi (albom bo'lsa hamma rasmini)
    origin = msg.forward_origin
    if ADMIN_ID and msg.from_user.id == ADMIN_ID and isinstance(origin, MessageOriginChannel):
        group = f"fwd:{msg.media_group_id}" if msg.media_group_id else None
        await save_post(origin.chat.id, origin.message_id, text, group)
        if text or not msg.media_group_id:
            await msg.reply_text("✅ Post bazaga saqlandi.")
        return
    if not text:
        return

    category = classify(text)
    if category == "greeting":
        ai = await ask_gemini(text)
        if ai and "NOPRODUCT" not in ai.upper():
            await msg.reply_text(ai)
        else:
            await msg.reply_text(
                "Assalomu alaykum! 😊 Men Sportup tomonidan yaratilgan aqlli yordamchiman.\n"
                "Sizga biror narsa kerak bo'lsa yozing yoki menejerlarimizga murojaat qiling."
            )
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
        for channel_id, ids in results:
            try:
                # copy_messages rasm(lar) + matnni "forwarded" yozuvisiz yuboradi
                await ctx.bot.copy_messages(
                    chat_id=msg.chat_id,
                    from_chat_id=channel_id,
                    message_ids=ids,
                )
            except Exception as e:
                logger.warning(f"Albom yuborib bo'lmadi: {e}")
                for mid in ids:
                    try:
                        await ctx.bot.copy_message(chat_id=msg.chat_id, from_chat_id=channel_id, message_id=mid)
                    except Exception as e2:
                        logger.warning(f"Yuborib bo'lmadi: {e2}")
    else:
        ai_reply = await ask_gemini(text)
        if ai_reply and "NOPRODUCT" not in ai_reply.upper():
            await msg.reply_text(ai_reply)
        else:
            await msg.reply_text(NOT_FOUND_TEXT, disable_web_page_preview=True)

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
        ~filters.COMMAND & filters.ChatType.PRIVATE,
        handle_message
    ))
    logger.info("Bot ishga tushdi.")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
