import os
import time
import logging
import asyncio
import re
from threading import Thread

import aiopg
import httpx
from flask import Flask
from telegram import Update, MessageOriginChannel
from telegram.constants import ChatAction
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
ADMIN_ID     = int(os.environ.get("ADMIN_ID", "0"))

CONTACT_BLOCK = (
    "📞 Bog'lanish uchun:\n"
    "👤 @gayratov\n"
    "👤 @berdaliyev\n"
    "👤 @berdaliyevw\n"
    "📱 +998 95 630 80 00\n"
    "📱 +998 77 625 33 09\n"
    "📱 +998 95 365 06 07\n"
    "🌐 https://sportupuz.github.io/sportup/"
)

SYSTEM_PROMPT = (
    "Sen SportUp sport do'konining yordamchi botisan. "
    "Mijoz qaysi tilda yozsa (o'zbek, rus), o'sha tilda, qisqa (1-3 jumla), samimiy va tabiiy javob ber. "
    "DOIM do'kon nomini faqat 'SportUp' deb yoz. 'Sportup.uz' yoki '.uz' li nom HECH QACHON yozma. "
    "Narx, razmer, mavjudlikni HECH QACHON o'zingdan to'qima. "
    "Mijoz so'ragan mahsulot kanal postlari orasidan topilmadi, shuning uchun mahsulot haqida "
    "so'rasa, hozir topilmadi va menejer aniq javob berishini ayt. "
    "Salomlashsa yoki oddiy gap yozsa, shunchaki muloyim javob ber va qaysi mahsulot kerakligini so'ra. "
    "Agar 'sen kimsan', 'kim yaratgan' kabi savol bersa, aynan shunday javob ber: "
    "'Men SportUp loyihasi tomonidan yaratilgan botman.' "
    "Telefon, menejer, sayt, havola yoki boshqa kontaktlarni o'zing yozma va o'ylab topma: "
    "ularni bot o'zi qo'shadi. "
    "Faqat mijoz kanal yoki Instagram haqida so'rasa: kanal https://t.me/sportup_uz, "
    "Instagram @sportup_uz. Boshqa hech qanday ma'lumot berma.\n\n"
    "MUHIM: agar mijozni menejerga yo'naltirish kerak bo'lsa (mahsulot, narx, buyurtma, "
    "muammo, aloqa, 'sen kimsan' haqida), javobning eng oxiriga aynan [KONTAKT] deb yoz. "
    "Oddiy suhbat uchun (salom, rahmat, hol-ahvol) [KONTAKT] yozma."
)

HISTORY = {}   # har bir foydalanuvchining oxirgi xabarlari
MAX_MSGS = 8

db_pool = None
http_client = None
last_gemini_error = "hali xato yo'q"


# ---------------- BAZA ----------------
async def init_db():
    global db_pool, http_client
    db_pool = await aiopg.create_pool(DATABASE_URL)
    http_client = httpx.AsyncClient(timeout=25)  # bitta ulanish qayta ishlatiladi (tezroq)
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
    stems = list({w[:5] if len(w) > 5 else w for w in words})
    if not stems:
        return []
    like = "lower(text) LIKE %s"
    where = " OR ".join([like] * len(stems))
    # nechta so'z mos kelganiga qarab saralaymiz: "butsi vapor" yozsa, ikkalasi ham bor post birinchi
    score = " + ".join([f"({like})::int" for _ in stems])
    sql = (
        f"SELECT channel_id, message_id, ({score}) AS score FROM posts "
        f"WHERE {where} ORDER BY score DESC, id DESC LIMIT 8"
    )
    params = [f"%{s}%" for s in stems] * 2
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
    if not rows:
        return []
    best = rows[0][2]
    return [(c, m) for c, m, s in rows if s == best]  # faqat eng mos kelganlari


# ---------------- AI ----------------
GREETINGS = {"salom", "assalomu", "assalom", "hi", "hello", "hey", "привет", "ola"}
FAREWELLS = {"xayr", "hayr", "bye", "goodbye"}
THANKS    = {"rahmat", "raxmat", "tashakkur", "спасибо"}

def classify(text):
    tokens = set(re.split(r"\W+", text.lower().strip()))
    if tokens & GREETINGS: return "greeting"
    if tokens & FAREWELLS: return "farewell"
    if tokens & THANKS:    return "thanks"
    return "product"

async def ask_gemini(question, user_id=0):
    global last_gemini_error
    if not GEMINI_KEY:
        last_gemini_error = "GEMINI_API_KEY Render'da yo'q yoki bo'sh"
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    hist = list(HISTORY.get(user_id, []))
    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": hist + [{"role": "user", "parts": [{"text": question}]}],
        "generationConfig": {"maxOutputTokens": 300},
    }
    for attempt in range(2):  # xato bo'lsa 1 marta qayta urinadi
        try:
            r = await http_client.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=body)
            if r.status_code == 200:
                answer = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                h = HISTORY.setdefault(user_id, [])
                h.append({"role": "user", "parts": [{"text": question}]})
                h.append({"role": "model", "parts": [{"text": answer}]})
                del h[:-MAX_MSGS]
                return answer
            last_gemini_error = f"{r.status_code}: {r.text[:400]}"
            logger.error(f"Gemini {last_gemini_error}")
            if r.status_code not in (429, 500, 503):
                return None
        except Exception as e:
            last_gemini_error = f"{type(e).__name__}: {e}"
            logger.error(f"Gemini xato: {e}")
        await asyncio.sleep(1)
    return None


# ---------------- HANDLERLAR ----------------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! 👋 SportUp botiga xush kelibsiz.\n"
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

    await ctx.bot.send_chat_action(msg.chat_id, ChatAction.TYPING)
    results = await search_posts(text)

    if results:
        await msg.reply_text(f"Topildi! {len(results)} ta mahsulot 👇")
        for channel_id, message_id in results:
            try:
                await ctx.bot.copy_message(
                    chat_id=msg.chat_id,
                    from_chat_id=channel_id,
                    message_id=message_id,
                )
            except Exception as e:
                logger.warning(f"Yuborib bo'lmadi: {e}")
    else:
        ai_reply = await ask_gemini(text, msg.from_user.id)
        if ai_reply:
            need_contact = "[KONTAKT]" in ai_reply
            ai_reply = ai_reply.replace("[KONTAKT]", "").strip()
            # Telegram "Sportup.uz" ni havolaga aylantirmasligi uchun
            ai_reply = re.sub(r"sportup\.uz", "SportUp", ai_reply, flags=re.I)
            if need_contact:
                ai_reply += "\n\n" + CONTACT_BLOCK
            await msg.reply_text(ai_reply)
        else:
            await msg.reply_text(
                "Uzr, hurmatli mijoz! 🙏\n\n"
                "Siz qidirayotgan mahsulot hozircha mavjud emas yoki tugagan.\n"
                "Tez orada yangi mahsulotlar keladi!\n\n"
                + CONTACT_BLOCK + "\n\n"
                "Xizmatimizdan foydalanganingiz uchun rahmat! 😊"
            )


# ---------------- WEB + UXLAMASLIK ----------------
flask_app = Flask(__name__)

@flask_app.route("/")
def home():
    return "Bot ishlayapti!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host="0.0.0.0", port=port)

def self_ping():
    """Zaxira: har 10 daqiqada o'z manziliga so'rov yuboradi (Render uxlamasligi uchun)."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    time.sleep(60)
    while True:
        try:
            httpx.get(url, timeout=15)
        except Exception:
            pass
        time.sleep(600)

async def post_init(app):
    await init_db()

def main():
    asyncio.set_event_loop(asyncio.new_event_loop())
    Thread(target=run_flask, daemon=True).start()
    Thread(target=self_ping, daemon=True).start()
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .concurrent_updates(True)  # bir odamning sekin so'rovi boshqalarni kutdirmaydi
        .build()
    )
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
