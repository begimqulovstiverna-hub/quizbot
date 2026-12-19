import asyncio, io, logging, os, random, re
from dataclasses import dataclass
from urllib.parse import quote_plus
import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from bs4 import BeautifulSoup
from docx import Document
from dotenv import load_dotenv
from pypdf import PdfReader

load_dotenv()
logging.basicConfig(level=logging.INFO)
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SEARCH_DELAY_SEC = float(os.getenv("SEARCH_DELAY_SEC", "1.2"))
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN topilmadi. .env faylga kiriting.")
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

@dataclass
class QuizItem:
    question: str
    options: list[str]
    correct_index: int
    explanation: str

def extract_text_from_txt(data: bytes) -> str:
    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="ignore")

def extract_text_from_pdf(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join(p.extract_text() or "" for p in reader.pages)

def extract_text_from_docx(data: bytes) -> str:
    doc = Document(io.BytesIO(data))
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())

def parse_questions(raw_text: str) -> list[str]:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    questions, current = [], []
    pat = re.compile(r"^(\d+[\).\]]\s*|savol\s*\d+[:.)-]\s*)", re.IGNORECASE)
    for ln in lines:
        if pat.match(ln) and current:
            questions.append(" ".join(current).strip())
            current = [pat.sub("", ln).strip()]
        else:
            current.append(pat.sub("", ln).strip() if not current else ln)
    if current:
        questions.append(" ".join(current).strip())
    if len(questions) <= 1 and "?" in raw_text:
        questions = [f"{c.strip()}?" for c in raw_text.split("?") if c.strip()][:20]
    return [q[:280] for q in questions if len(q) > 4][:20]

async def search_duckduckgo(session: aiohttp.ClientSession, query: str) -> str:
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return ""
            html = await resp.text()
    except Exception:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    snippets = [" ".join(r.get_text().split()) for r in soup.select(".result__snippet")[:3]]
    return " | ".join(s for s in snippets if s)

def build_quiz_item(question: str, snippet: str) -> QuizItem:
    s = snippet.strip()
    if s:
        ans = (s.split(".")[0][:95].strip() or s[:95])
        distractors = ["Manbada aniq ko'rsatilmagan", "Qisman to'g'ri ma'lumot", "Barcha javoblar noto'g'ri"]
        exp = s[:195]
    else:
        ans = "Qo'lda tekshirish kerak"
        distractors = ["Internetdan javob topilmadi", "Savol noaniq", "Qayta urinib ko'ring"]
        exp = "Qidiruv natijasi bo'sh qaytdi."
    pool = [(ans, True)] + [(d, False) for d in distractors]
    random.shuffle(pool)
    return QuizItem(
        question=question[:295],
        options=[t for t, _ in pool[:4]],
        correct_index=next(i for i, (_, ok) in enumerate(pool[:4]) if ok),
        explanation=exp,
    )

@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer("Salom! Savollar ro'yxatini matn yoki .txt / .pdf / .docx fayl ko'rinishida yuboring.")

@dp.message(F.document)
async def handle_document(message: Message) -> None:
    doc = message.document
    if not doc:
        return
    name = (doc.file_name or "").lower()
    if not name.endswith((".txt", ".pdf", ".docx")):
        await message.answer("Faqat .txt, .pdf yoki .docx fayllarni qo'llab-quvvatlayman.")
        return
    status = await message.answer("Fayl o'qilmoqda...")
    tg_file = await bot.get_file(doc.file_id)
    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, destination=buf)
    data = buf.getvalue()
    text = extract_text_from_txt(data) if name.endswith(".txt") else extract_text_from_pdf(data) if name.endswith(".pdf") else extract_text_from_docx(data)
    await process_questions_and_send(message, text, status)

@dp.message(F.text)
async def handle_text(message: Message) -> None:
    status = await message.answer("Savollar tahlil qilinmoqda...")
    await process_questions_and_send(message, message.text or "", status)

async def process_questions_and_send(message: Message, raw_text: str, status: Message) -> None:
    questions = parse_questions(raw_text)
    if not questions:
        await status.edit_text("Matndan savol topilmadi.")
        return
    await status.edit_text(f"{len(questions)} ta savol topildi. Quiz tayyorlanmoqda...")
    async with aiohttp.ClientSession() as session:
        for idx, q in enumerate(questions, start=1):
            item = build_quiz_item(q, await search_duckduckgo(session, q))
            try:
                await bot.send_poll(
                    chat_id=message.chat.id,
                    question=f"{idx}. {item.question}"[:300],
                    options=item.options,
                    type="quiz",
                    correct_option_id=item.correct_index,
                    explanation=item.explanation[:200],
                    is_anonymous=False,
                )
            except Exception as exc:
                logging.error("Poll xato: %s", exc)
            await asyncio.sleep(SEARCH_DELAY_SEC)
    await status.edit_text("Tayyor!")

async def main() -> None:
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
