import os
import logging
import asyncio
import re
from threading import Thread

import aiopg
import httpx
from flask import Flask
from telegram import Update, MessageOriginChannel, InputMediaPhoto, InputMediaVideo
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
            await cur.execute("ALTER TABLE posts ADD COLUMN IF NOT EXISTS file_id TEXT")
            await cur.execute("ALTER TABLE posts ADD COLUMN IF NOT EXISTS media_type TEXT")
    logger.info("DB tayyor.")

def extract_media(msg):
    if msg.photo:
        return msg.photo[-1].file_id, "photo"
    if msg.video:
        return msg.video.file_id, "video"
    return None, None

async def save_post(channel_id, message_id, text, group=None, file_id=None, media_type=None):
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                INSERT INTO posts (channel_id, message_id, text, media_group_id, file_id, media_type)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (channel_id, message_id)
                DO UPDATE SET
                    text = CASE WHEN EXCLUDED.text <> '' THEN EXCLUDED.text ELSE posts.text END,
                    media_group_id = COALESCE(EXCLUDED.media_group_id, posts.media_group_id),
                    file_id = COALESCE(EXCLUDED.file_id, posts.file_id),
                    media_type = COALESCE(EXCLUDED.media_type, posts.media_type)
            """, (channel_id, message_id, text or "", group, file_id, media_type))

STOP = {"bormi", "bor", "kerak", "qancha", "narxi", "necha", "pul", "bormikan", "menga", "iltimos"}

async def search_posts(query):
    """[(channel_id, [(message_id, text, file_id, media_type), ...]), ...] qaytaradi."""
    words = [w for w in re.split(r"\W+", query.lower()) if len(w) > 2 and w not in STOP]
    # butsi / butsa / butsilar hammasi topilishi uchun so'z boshini olamiz
    stems = list({w[:4] if len(w) >= 5 else w for w in words})
    if not stems:
        return []
    conditions = " OR ".join(["lower(text) LIKE %s"] * len(stems))
    sql = ("SELECT channel_id, message_id, text, file_id, media_type, media_group_id FROM posts "
           f"WHERE {conditions} ORDER BY id DESC LIMIT 8")
    params = [f"%{s}%" for s in stems]
    out, seen = [], set()
    async with db_pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
            for channel_id, message_id, text, file_id, mtype, group in rows:
                key = (channel_id, group) if group else (channel_id, message_id)
                if key in seen:
                    continue
                seen.add(key)
                items = [(message_id, text, file_id, mtype)]
                if group:
                    await cur.execute(
                        "SELECT message_id, text, file_id, media_type FROM posts "
                        "WHERE channel_id=%s AND media_group_id=%s ORDER BY message_id",
                        (channel_id, group),
                    )
                    items = await cur.fetchall()
                out.append((channel_id, items))
    return out

async def send_product(bot, chat_id, channel_id, items):
    """Avval kanaldan nusxalaydi; bo'lmasa saqlangan rasm (file_id) bilan yuboradi."""
    ids = [i[0] for i in items]
    try:
        await bot.copy_messages(chat_id=chat_id, from_chat_id=channel_id, message_ids=ids)
        return
    except Exception as e:
        logger.warning(f"copy_messages ishlamadi ({e}), file_id bilan yuboriladi")

    caption = next((i[1] for i in items if i[1]), "")[:1000]
    media = [(i[2], i[3]) for i in items if i[2]]
    try:
        if not media:
            await bot.send_message(chat_id=chat_id, text=caption or "—")
        elif len(media) == 1:
            fid, mtype = media[0]
            if mtype == "video":
                await bot.send_video(chat_id=chat_id, video=fid, caption=caption)
            else:
                await bot.send_photo(chat_id=chat_id, photo=fid, caption=caption)
        else:
            group = []
            for n, (fid, mtype) in enumerate(media[:10]):
                cls = InputMediaVideo if mtype == "video" else InputMediaPhoto
                group.append(cls(fid, caption=caption if n == 0 else None))
            await bot.send_media_group(chat_id=chat_id, media=group)
    except Exception as e:
        logger.error(f"Yuborib bo'lmadi: {e}")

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
        "Sen Sportup sport do'koni jamoasi tomonidan yaratilgan aqlli robot-yordamchisan. "
        "Kim yaratgani so'ralsa: 'Meni Sportup jamoasi yaratgan, men aqlli robotman' de. "
        "'sportup.uz' yoki boshqa sayt nomini aytma. "
        "O'zbek tilida (foydalanuvchi boshqa tilda yozsa, o'sha tilda), qisqa (2-4 jumla), do'stona va muloyim javob ber.\n"
        "Foydalanuvchi har qanday mavzuda so'rashi mumkin (telefon, texnika, sport, maslahat, umumiy savol): "
        "bilganingcha foydali va aniq javob ber, shunchaki rad etma.\n"
        "FAQAT bitta istisno: agar foydalanuvchi aynan DO'KONDAGI sport mahsuloti (butsi, kiyim, shapka, to'p va h.k.) "
        "bormi, narxi, o'lchami haqida so'rasa, boshqa hech narsa yozma, faqat bitta so'z yoz: NOPRODUCT.\n"
        "Do'kondagi narx, mavjudlik yoki aksiyani o'zingdan to'qima. "
        "Javob oxirida kerak bo'lsa 'Sport buyumlari kerak bo'lsa yozing yoki menejerlarimizga murojaat qiling.' deb qo'sh.\n\n"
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
    fid, mtype = extract_media(msg)
    await save_post(msg.chat_id, msg.message_id, text, group, fid, mtype)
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
        fid, mtype = extract_media(msg)
        await save_post(origin.chat.id, origin.message_id, text, group, fid, mtype)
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
        for channel_id, items in results:
            await send_product(ctx.bot, msg.chat_id, channel_id, items)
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
