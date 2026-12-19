import asyncio
import io
import json
import logging
import os
import random
import re
from dataclasses import dataclass

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from docx import Document
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from pypdf import PdfReader

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
SEARCH_DELAY_SEC = float(os.getenv("SEARCH_DELAY_SEC", "0.6"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN topilmadi. .env faylga kiriting.")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


class QuizPayload(BaseModel):
    question: str = Field(max_length=280)
    options: list[str] = Field(min_length=4, max_length=4)
    correct_index: int = Field(ge=0, le=3)
    explanation: str = Field(max_length=500)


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


async def build_quiz_with_gemini(question: str) -> QuizItem | None:
    if not gemini_client:
        return None

    prompt = (
        "Quyidagi savol uchun Telegram Quiz test tuz.\n"
        "Qoidalar:\n"
        "- Javob va variantlar savol tilida (ko'pincha o'zbekcha) bo'lsin.\n"
        "- Aynan 4 ta qisqa, tushunarli variant ber (har biri <= 95 belgi).\n"
        "- correct_index 0..3 oralig'ida bo'lsin.\n"
        "- explanation qisqa va aniq bo'lsin (<= 190 belgi).\n\n"
        f"Savol: {question}"
    )

    def _call() -> QuizPayload:
        resp = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=QuizPayload,
                temperature=0.2,
            ),
        )
        if resp.parsed:
            return resp.parsed
        data = json.loads(resp.text or "{}")
        return QuizPayload.model_validate(data)

    try:
        payload = await asyncio.to_thread(_call)
        options = [o.strip()[:95] for o in payload.options[:4]]
        if len(options) != 4:
            return None
        return QuizItem(
            question=payload.question.strip()[:290] or question[:290],
	    options=[o.strip()[:95] for o in payload.options[:4]],
            correct_index=payload.correct_index,
            explanation=payload.explanation.strip()[:195],
        )
    except Exception as exc:
        logger.warning("Gemini xatosi: %s", exc)
        return None


async def fetch_wiki_fallback(session: aiohttp.ClientSession, question: str) -> QuizItem | None:
    headers = {"User-Agent": "SiriusQuizBot/1.0"}
    for lang in ("uz", "en"):
        try:
            async with session.get(
                f"https://{lang}.wikipedia.org/w/api.php",
                params={"action": "opensearch", "search": question, "limit": 1, "format": "json"},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    continue
                data = await resp.json()
            titles = data[1] if isinstance(data, list) and len(data) > 1 else []
            if not titles:
                continue
            title = titles[0]
            async with session.get(
                f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{aiohttp.utils.quote(title)}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    continue
                summary = await resp.json()
            extract = (summary.get("extract") or "").strip()
            if not extract:
                continue
            first_sent = extract.split(".")[0].strip()[:90] or title[:90]
            pool = [
                (first_sent, True),
                ("Manbada boshqacha ko'rsatilgan", False),
                ("Qisman mos ma'lumot", False),
                ("Aniqlanmagan", False),
            ]
            random.shuffle(pool)
            return QuizItem(
                question=question[:290],
                options=[t for t, _ in pool],
                correct_index=next(i for i, (_, ok) in enumerate(pool) if ok),
                explanation=extract[:195],
            )
        except Exception:
            continue
    return None


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    mode = "Gemini AI" if gemini_client else "Wikipedia fallback"
    await message.answer(
        f"Salom! Rejim: {mode}.\n"
        "Savollar ro'yxatini matn yoki .txt / .pdf / .docx fayl ko'rinishida yuboring."
    )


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
    text = (
        extract_text_from_txt(data)
        if name.endswith(".txt")
        else extract_text_from_pdf(data)
        if name.endswith(".pdf")
        else extract_text_from_docx(data)
    )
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
    sent_count = 0

    async with aiohttp.ClientSession() as session:
        for idx, q in enumerate(questions, start=1):
            item = await build_quiz_with_gemini(q)
            if not item:
                item = await fetch_wiki_fallback(session, q)
            if not item:
                await message.answer(f"{idx}. {q}\n❌ Javob tayyorlab bo'lmadi.")
                continue

            try:
                await bot.send_poll(
                    chat_id=message.chat.id,
                    question=f"{idx}. {item.question}"[:300],
                    options=item.options,
                    type="quiz",
                    correct_option_id=item.correct_index,
                    explanation=item.explanation[:200] or None,
                    is_anonymous=False,
                )
                sent_count += 1
            except Exception as exc:
                logger.error("Poll xato: %s", exc)
            await asyncio.sleep(SEARCH_DELAY_SEC)

    await status.edit_text(f"Tayyor! {sent_count}/{len(questions)} ta quiz yuborildi.")


async def main() -> None:
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
