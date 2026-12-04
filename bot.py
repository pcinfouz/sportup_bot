import os
import logging
import asyncio
import re
from threading import Thread

import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters
)
import google.generativeai as genai

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Muhit o'zgaruvchilari ─────────────────────────────────────────────────────
BOT_TOKEN    = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_KEY   = os.environ.get("GEMINI_API_KEY", "")   # ixtiyoriy
ADMIN_ID     = int(os.environ.get("ADMIN_ID", "0"))    # ixtiyoriy

CONTACT_USERNAME = "@gayratof"

# ── Gemini ────────────────────────────────────────────────────────────────────
if GEMINI_KEY:
    genai.configure(api_key=GEMINI_KEY)
    gemini_model = genai.GenerativeModel("gemini-1.5-flash")
else:
    gemini_model = None

# ── PostgreSQL ────────────────────────────────────────────────────────────────
def get_conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS posts (
                    id          SERIAL PRIMARY KEY,
                    channel_id  BIGINT,
                    message_id  BIGINT,
                    text        TEXT,
                    created_at  TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE(channel_id, message_id)
                );
            """)
        conn.commit()
    logger.info("DB tayyor.")

# ── Yordamchi funksiyalar ─────────────────────────────────────────────────────
GREETINGS = {"salom", "assalomu", "assalom", "hi", "hello", "hey", "привет",
              "olaaaa", "ola"}
FAREWELLS  = {"xayr", "hayr", "ko'rishguncha", "ko'rishguncha", "bye", "goodbye"}
THANKS     = {"rahmat", "raxmat", "rahmatlar", "tashakkur", "спасибо"}

def classify(text: str) -> str:
    """Xabarni turkumlash: greeting / farewell / thanks / product"""
    low = text.lower().strip()
    tokens = set(re.split(r"\W+", low))
    if tokens & GREETINGS:
        return "greeting"
    if tokens & FAREWELLS:
        return "farewell"
    if tokens & THANKS:
        return "thanks"
    return "product"

def search_posts(query: str) -> list:
    """Kanal postlaridan so'z qidirish."""
    words = [w for w in re.split(r"\W+", query.lower()) if len(w) > 2]
    if not words:
        return []
    conditions = " OR ".join([f"lower(text) LIKE %s" for _ in words])
    sql = f"SELECT channel_id, message_id FROM posts WHERE {conditions} LIMIT 5"
    params = [f"%{w}%" for w in words]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

def save_post(channel_id: int, message_id: int, text: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO posts (channel_id, message_id, text)
                VALUES (%s, %s, %s)
                ON CONFLICT (channel_id, message_id) DO UPDATE SET text = EXCLUDED.text
            """, (channel_id, message_id, text or ""))
        conn.commit()

async def ask_gemini(question: str) -> str:
    """Gemini orqali javob olish."""
    if not gemini_model:
        return None
    try:
        prompt = (
            "Sen sportup.uz do'konining yordamchi botisan. "
            "Foydalanuvchi sportsport buyumlari haqida so'raydi. "
            "Qisqa va do'stona javob ber (o'zbek tilida, 2-3 jumla).\n\n"
            f"Savol: {question}"
        )
        response = await asyncio.to_thread(gemini_model.generate_content, prompt)
        return response.text.strip()
    except Exception as e:
        logger.error(f"Gemini xato: {e}")
        return None

# ── Handlerlar ────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! 👋 Sportup.uz botiga xush kelibsiz.\n"
        "Qaysi mahsulot kerakligini yozing, men kanaldan topib beraman."
    )

async def handle_channel_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Kanal postini bazaga yozish."""
    msg = update.channel_post or update.edited_channel_post
    if not msg:
        return
    text = msg.caption or msg.text or ""
    save_post(msg.chat_id, msg.message_id, text)
    logger.info(f"Post saqlandi: {msg.chat_id}/{msg.message_id}")

async def handle_forward(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin forward qilgan eski postlarni bazaga yozish."""
    msg = update.message
    if not msg or msg.from_user.id != ADMIN_ID:
        return
    if msg.forward_from_chat:
        text = msg.caption or msg.text or ""
        save_post(msg.forward_from_chat.id, msg.forward_from_message_id, text)
        await msg.reply_text("✅ Post bazaga saqlandi.")

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Foydalanuvchi xabarini qayta ishlash."""
    msg = update.message
    if not msg or not msg.text:
        return

    text = msg.text.strip()

    # Admin forward qilgan bo'lsa
    if ADMIN_ID and msg.from_user.id == ADMIN_ID and msg.forward_from_chat:
        await handle_forward(update, ctx)
        return

    category = classify(text)

    if category == "greeting":
        await msg.reply_text(
            "Assalomu alaykum! 😊 Qaysi mahsulot kerakligini ayting, "
            "kanaldan topib beraman."
        )
        return

    if category == "farewell":
        await msg.reply_text("Xayr! Yana murojaat qiling. 👋")
        return

    if category == "thanks":
        await msg.reply_text("Arzimaydi! 😊 Boshqa mahsulot kerak bo'lsa ayting.")
        return

    # Mahsulot qidirish
    results = search_posts(text)

    if results:
        await msg.reply_text(f"Topildi! {len(results)} ta post:")
        for row in results:
            try:
                await ctx.bot.forward_message(
                    chat_id=msg.chat_id,
                    from_chat_id=row["channel_id"],
                    message_id=row["message_id"]
                )
            except Exception:
                try:
                    await ctx.bot.copy_message(
                        chat_id=msg.chat_id,
                        from_chat_id=row["channel_id"],
                        message_id=row["message_id"]
                    )
                except Exception as e:
                    logger.warning(f"Post yuborib bo'lmadi: {e}")
    else:
        # Gemini bilan urinib ko'rish
        ai_reply = await ask_gemini(text)
        if ai_reply:
            await msg.reply_text(
                f"{ai_reply}\n\n"
                f"📦 Mahsulot haqida batafsil: {CONTACT_USERNAME}"
            )
        else:
            await msg.reply_text(
                "Uzr, hurmatli mijoz! 🙏\n\n"
                "Siz qidirayotgan mahsulot hozircha mavjud emas yoki tugagan.\n"
                "Tez orada yangi mahsulotlar keladi!\n\n"
                "📞 Bog'lanish uchun:\n"
                "👤 @gayratov\n"
                "📱 +998 95 630 80 00\n\n"
                "Xizmatimizdan foydalanganingiz uchun rahmat! 😊"
            )

# ── Flask (Render uyg'oq tutish uchun) ───────────────────────────────────────
flask_app = Flask(__name__)

@flask_app.route("/")
def home():
    return "Bot ishlayapti!", 200

@flask_app.route("/health")
def health():
    return "OK", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    flask_app.run(host="0.0.0.0", port=port)

# ── Asosiy ───────────────────────────────────────────────────────────────────
def main():
    init_db()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    # Kanal postlari
    app.add_handler(MessageHandler(
        filters.ChatType.CHANNEL, handle_channel_post
    ))
    # Oddiy xabarlar (shaxsiy chat)
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        handle_message
    ))

    # Flask ni parallel ishga tushirish
    Thread(target=run_flask, daemon=True).start()

    logger.info("Bot ishga tushdi.")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
