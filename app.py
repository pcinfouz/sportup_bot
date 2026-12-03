import asyncio
import logging
import math
import os
import re
import sqlite3

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from aiohttp import web

# ================== SOZLAMALAR (Render > Environment) ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CONTACT = os.getenv("CONTACT", "@gayratof")
# Kanal ID (masalan -1001234567890). Bo'sh qolsa, bot admin bo'lgan barcha kanallar olinadi.
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0") or 0)
# Eski postlarni botga forward qila oladigan adminlar (Telegram ID, vergul bilan)
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
DB_PATH = os.getenv("DB_PATH", "posts.db")
PORT = int(os.getenv("PORT", "10000"))
MAX_RESULTS = 5

logging.basicConfig(level=logging.INFO)

# ================== BAZA ==================
db = sqlite3.connect(DB_PATH)
db.execute(
    """CREATE TABLE IF NOT EXISTS posts (
        chat_id INTEGER,
        message_id INTEGER,
        group_id TEXT,
        text TEXT,
        PRIMARY KEY (chat_id, message_id)
    )"""
)
db.commit()

# ================== SO'Z QIDIRUV ==================
# Bir xil narsani bildiradigan so'zlar -> bitta asosiy so'z
SYNONYMS = {
    "butsi": ["butsi", "butsa", "bootsi", "buts", "sarakanojka", "sarakonojka",
              "sarakanosha", "sarakonoshka", "sarakanoshka", "sorokonojka",
              "futbolka oyoq", "бутса", "бутсы", "сороконожка"],
    "shapka": ["shapka", "shapkasi", "shapochka", "шапка", "shapkalar"],
    "suzish": ["suzish", "suzush", "suzuv", "plavaniya", "plavanie", "плавания", "плавание", "басссейн", "basseyn"],
    "krasofka": ["krasofka", "krossovka", "krasovka", "krosofka", "кроссовки", "krossovkalar"],
    "futbolka": ["futbolka", "futbolkasi", "футболка"],
    "shim": ["shim", "shimi", "shortik", "shorti", "shorts", "шорты"],
    "forma": ["forma", "formasi", "форма"],
    "koptok": ["koptok", "koptogi", "myach", "myach", "мяч", "ball"],
}
STOPWORDS = {
    "kerak", "kere", "kerek", "keraak", "menga", "bormi", "bor", "bering", "iltimos",
    "va", "ham", "bo'lsa", "bolsa", "kerakedi", "edi", "uchun", "ushun", "akam",
    "aka", "salom", "assalomu", "alaykum", "bir", "narsa", "bala", "bolaga", "nomi",
}

CYR = dict(zip("абвгдежзийклмнопрстуфхцчшщыэюя",
               ["a", "b", "v", "g", "d", "e", "j", "z", "i", "y", "k", "l", "m", "n", "o", "p",
                "r", "s", "t", "u", "f", "x", "ts", "ch", "sh", "sh", "i", "e", "yu", "ya"]))

CANON = {}
for canon, words in SYNONYMS.items():
    CANON[canon] = canon
    for w in words:
        CANON[w.lower()] = canon


def normalize(text: str) -> str:
    text = (text or "").lower().replace("ё", "е")
    text = "".join(CYR.get(ch, ch) for ch in text)
    text = re.sub(r"[ʻ’`‘']", "", text)  # o' g' -> o g
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# Sinonimlarni ham bir xil ko'rinishga keltirib olamiz
CANON = {normalize(k): v for k, v in CANON.items() if normalize(k)}


def tokens(text: str) -> list[str]:
    out = []
    norm = normalize(text)
    for t in norm.split():
        if t in STOPWORDS or len(t) < 2:
            continue
        out.append(CANON.get(t, t))
    return out


def search(query: str):
    q = tokens(query)
    if not q:
        return []
    q = list(dict.fromkeys(q))
    results = []
    rows = db.execute(
        "SELECT chat_id, message_id, group_id, text FROM posts WHERE text != ''"
    ).fetchall()
    for chat_id, message_id, group_id, text in rows:
        post_tokens = set(tokens(text))
        post_norm = normalize(text)
        hits = 0
        for t in q:
            # to'liq so'z yoki so'z boshi mos kelsa (masalan "vapor" ~ "vapors")
            if t in post_tokens or any(p.startswith(t) or t.startswith(p) for p in post_tokens if len(p) >= 4 and len(t) >= 4):
                hits += 1
            elif t.isdigit() and re.search(rf"\b{t}\b", post_norm):
                hits += 1
        score = hits / len(q)
        # kamida yarmi mos kelishi kerak
        if hits and score >= 0.5:
            results.append((score, chat_id, message_id, group_id))
    results.sort(key=lambda r: -r[0])
    return results[:MAX_RESULTS]


def group_message_ids(chat_id, message_id, group_id):
    if not group_id:
        return [message_id]
    rows = db.execute(
        "SELECT message_id FROM posts WHERE chat_id=? AND group_id=? ORDER BY message_id",
        (chat_id, group_id),
    ).fetchall()
    return [r[0] for r in rows] or [message_id]


# ================== BOT ==================
dp = Dispatcher()


def save_post(chat_id, message_id, group_id, text):
    old = db.execute(
        "SELECT text FROM posts WHERE chat_id=? AND message_id=?", (chat_id, message_id)
    ).fetchone()
    if old and not text:
        text = old[0]  # tahrirda matn bo'sh kelsa, eskisini yo'qotmaymiz
    db.execute(
        "INSERT OR REPLACE INTO posts VALUES (?,?,?,?)",
        (chat_id, message_id, group_id, text or ""),
    )
    db.commit()


def post_text(m: Message) -> str:
    return m.caption or m.text or ""


def album_text(chat_id, group_id, text):
    """Albomda caption faqat bitta rasmda bo'ladi, qolganlarga ham ulashamiz."""
    if group_id and text:
        db.execute(
            "UPDATE posts SET text=? WHERE chat_id=? AND group_id=? AND text=''",
            (text, chat_id, group_id),
        )
        db.commit()


@dp.channel_post()
@dp.edited_channel_post()
async def on_channel_post(m: Message):
    if CHANNEL_ID and m.chat.id != CHANNEL_ID:
        return
    text = post_text(m)
    save_post(m.chat.id, m.message_id, m.media_group_id, text)
    album_text(m.chat.id, m.media_group_id, text)
    logging.info("Post saqlandi: %s/%s", m.chat.id, m.message_id)


@dp.message(Command("start"))
async def start(m: Message):
    await m.answer(
        "Assalomu alaykum! 👋\n"
        "Qanday mahsulot kerakligini yozing, masalan:\n"
        "• Nike Vapor 17 butsi\n"
        "• suzish shapkasi\n\n"
        "Mavjud bo'lsa, rasmi va narxini yuboraman."
    )


@dp.message(Command("id"))
async def my_id(m: Message):
    await m.answer(f"Sizning ID: {m.from_user.id}")


@dp.message(Command("count"))
async def count(m: Message):
    if m.from_user.id in ADMIN_IDS:
        n = db.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        await m.answer(f"Bazada {n} ta post bor.")


@dp.message(F.forward_origin.type == "channel")
async def import_forward(m: Message):
    """Admin eski postni botga forward qilsa, bazaga qo'shiladi."""
    if m.from_user.id not in ADMIN_IDS:
        return
    origin = m.forward_origin
    if CHANNEL_ID and origin.chat.id != CHANNEL_ID:
        return
    text = post_text(m)
    save_post(origin.chat.id, origin.message_id, m.media_group_id, text)
    album_text(origin.chat.id, m.media_group_id, text)
    await m.answer("✅ Qo'shildi", disable_notification=True)


@dp.message(F.text)
async def on_text(m: Message, bot: Bot):
    found = search(m.text)
    if not found:
        await m.answer(
            "Uzr, hurmatli mijoz, mahsulot tugabdi, tez orada yana keladi.\n"
            f"Bog'lanish uchun {CONTACT}"
        )
        return
    await m.answer("Mana shulardan bor 👇")
    sent = set()
    for _, chat_id, message_id, group_id in found:
        key = (chat_id, group_id or message_id)
        if key in sent:
            continue
        sent.add(key)
        ids = group_message_ids(chat_id, message_id, group_id)
        try:
            await bot.copy_messages(m.chat.id, chat_id, ids)
        except Exception as e:
            logging.warning("Yuborib bo'lmadi %s/%s: %s", chat_id, message_id, e)
    await m.answer(f"Buyurtma uchun: {CONTACT}")


# ================== RENDER UCHUN VEB-SERVER ==================
async def health(_):
    return web.Response(text="ok")


async def run_web():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN topilmadi (Render > Environment ga qo'shing)")
    bot = Bot(BOT_TOKEN)
    await run_web()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=["message", "channel_post", "edited_channel_post"])


if __name__ == "__main__":
    asyncio.run(main())
