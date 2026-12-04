import asyncio
import logging
import os
import re

import asyncpg
from aiohttp import web
from telegram import MessageOriginChannel, Update
from telegram.ext import (
    Application,
    ContextTypes,
    MessageHandler,
    CommandHandler,
    filters,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sportupuz")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))  # ixtiyoriy: eski postlarni forward qiluvchi admin
PORT = int(os.environ.get("PORT", "10000"))

NOT_FOUND = (
    "Uzr hurmatli mijoz, mahsulot tugabdi, tez orada yana keladi. "
    "Bog'lanish uchun @gayratof deb yozing."
)

# qidiruvda hisobga olinmaydigan so'zlar
STOP = {
    "menga", "kerak", "kere", "kerek", "bormi", "bor", "yoq", "yo'q", "deb",
    "iltimos", "bering", "beringlar", "manga", "shu", "bu", "ham", "va",
    "nima", "qanday", "narxi", "qancha", "salom", "assalomu", "alaykum",
    "menda", "uchun", "kerakedi", "edi", "bormikan", "bo'ladimi", "boladimi",
}

pool: asyncpg.Pool = None


async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, statement_cache_size=0)
    async with pool.acquire() as c:
        await c.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id SERIAL PRIMARY KEY,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                text TEXT NOT NULL,
                UNIQUE (channel_id, message_id)
            )
            """
        )


async def save_post(channel_id: int, message_id: int, text: str):
    if not text:
        return
    async with pool.acquire() as c:
        await c.execute(
            """
            INSERT INTO posts (channel_id, message_id, text)
            VALUES ($1, $2, $3)
            ON CONFLICT (channel_id, message_id) DO UPDATE SET text = EXCLUDED.text
            """,
            channel_id, message_id, text.lower(),
        )


def keywords(query: str):
    words = re.findall(r"[\w']+", query.lower())
    result = []
    for w in words:
        if w in STOP or len(w) < 3:
            continue
        # o'zbekcha qo'shimchalar uchun so'zning boshi (stem) bilan qidiramiz
        result.append(w[:5] if len(w) > 5 else w)
    return result


async def search(query: str, limit: int = 3):
    kws = keywords(query)
    if not kws:
        return []
    score = " + ".join(
        f"(CASE WHEN text LIKE ${i + 1} THEN 1 ELSE 0 END)" for i in range(len(kws))
    )
    sql = (
        f"SELECT channel_id, message_id, ({score}) AS score FROM posts "
        f"WHERE ({score}) > 0 ORDER BY score DESC, message_id DESC LIMIT {limit}"
    )
    async with pool.acquire() as c:
        return await c.fetch(sql, *[f"%{k}%" for k in kws])


# ---------- handlers ----------

async def on_channel_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.channel_post or update.edited_channel_post
    if m:
        await save_post(m.chat.id, m.message_id, m.text or m.caption or "")


async def on_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! Qaysi mahsulot kerakligini yozing, masalan: suzish shapkasi."
    )


async def on_admin_forward(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin kanaldan eski postni botga forward qilsa, u ham bazaga yoziladi."""
    m = update.message
    origin = m.forward_origin
    if isinstance(origin, MessageOriginChannel):
        await save_post(origin.chat.id, origin.message_id, m.text or m.caption or "")
        await m.reply_text("Post bazaga qo'shildi ✅")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.message
    rows = await search(m.text)
    if not rows:
        await m.reply_text(NOT_FOUND)
        return
    for r in rows:
        try:
            await ctx.bot.copy_message(
                chat_id=m.chat_id,
                from_chat_id=r["channel_id"],
                message_id=r["message_id"],
            )
        except Exception as e:  # post o'chirilgan bo'lishi mumkin
            log.warning("copy_message xato: %s", e)
    # hech biri yuborilmasa ham mijoz javobsiz qolmasin


# ---------- web server (Render port talab qiladi) ----------

async def health(_):
    return web.Response(text="ok")


async def main():
    await init_db()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", on_start))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POSTS | filters.UpdateType.EDITED_CHANNEL_POST, on_channel_post))
    if ADMIN_ID:
        app.add_handler(
            MessageHandler(filters.User(ADMIN_ID) & filters.FORWARDED & filters.ChatType.PRIVATE, on_admin_forward)
        )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))

    web_app = web.Application()
    web_app.router.add_get("/", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    async with app:
        await app.start()
        await app.updater.start_polling(
            allowed_updates=["message", "channel_post", "edited_channel_post"]
        )
        log.info("Bot ishga tushdi")
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
