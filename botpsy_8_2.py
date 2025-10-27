import os
import asyncio
import logging
from datetime import datetime

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp_socks import ProxyConnector
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton
)

from fastapi import FastAPI, Request
import uvicorn

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from baza import Base, User, Message, Rating, Log  # модели SQLAlchemy

from neuro_psy1_6 import (
    proxy_url, index, model, main_agent, clarification_agent, advice_agent,
    chat_log, neuropsychologist_chat, update_summary
)

# --- Логирование ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger("bot")

# --- Подключение к PostgreSQL ---
# Берём DATABASE_URL из .env (если он задан), иначе используем хардкод (твоё текущее значение)
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg2://postgres:Darty2025@localhost:5432/neuroconsultant_db")
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)
Base.metadata.create_all(engine)


# --- Функции для работы с БД ---
def save_message(user_id: int, sender: str, text: str, label: str = None, is_training=False, username: str = None):
    """Сохраняет сообщение пользователя или бота"""
    try:
        with SessionLocal() as session:
            user = session.query(User).filter_by(id=user_id).first()
            if not user:
                user = User(id=user_id, username=username or f"user_{user_id}")
                session.add(user)
                session.commit()
                logger.info(f"👤 Новый пользователь: {user.username}")

            msg = Message(
                user_id=user_id,
                sender=sender,
                text=text,
                label=label,
                is_training=is_training
            )
            session.add(msg)
            session.commit()
            session.refresh(msg)  # Принудительно обновляем объект, чтобы получить id
            message_id = msg.id  # Сохраняем id до закрытия сессии
            logger.info(f"💾 Сообщение сохранено: {sender} -> {text[:50]}...")
            return message_id
    except Exception as e:
        logger.exception(f"Ошибка при сохранении сообщения: {e}")
        return None


def save_rating(user_id: int, message_id: int, score: float, username: str = None):
    """Сохраняет оценку сообщения"""
    try:
        with SessionLocal() as session:
            user = session.query(User).filter_by(id=user_id).first()
            if not user:
                user = User(id=user_id, username=username or f"user_{user_id}")
                session.add(user)
                session.commit()

            rating = Rating(user_id=user_id, message_id=message_id, score=score)
            session.add(rating)
            session.commit()
            logger.info(f"⭐ Оценка сохранена: {score}")
    except Exception as e:
        logger.exception(f"Ошибка при сохранении рейтинга: {e}")


def save_log(user_id: int, event: str, username: str = None):
    """Сохраняет лог события"""
    try:
        with SessionLocal() as session:
            log_entry = Log(
                level="INFO",
                message=event,
                user_id=user_id
            )
            session.add(log_entry)
            session.commit()
            logger.info(f"📝 Лог сохранён: {event[:50]}...")
    except Exception as e:
        logger.exception(f"Ошибка при сохранении лога: {e}")


# --- Telegram Bot setup ---
# Используем прокси-сессию для исходящих запросов к Telegram/OpenAI (если задан proxy_url)
# В neuro_psy1_6.proxy_url уже задана переменная; используем её
session = None
try:
    # для aiogram AiohttpSession можно передать параметры proxy
    # Если proxy_url пустой или None — AiohttpSession корректно создастся без прокси
    if proxy_url:
        # AiohttpSession принимает аргумент 'proxy' в конструкторе, или можно сделать Connector
        session = AiohttpSession(proxy=proxy_url, timeout=60)
    else:
        session = AiohttpSession(timeout=60)
except Exception:
    # fallback без прокси
    session = AiohttpSession(timeout=60)

bot = Bot(token=os.getenv("TELEGRAM_BOT_TOKEN"), session=session)
dp = Dispatcher()

# --- Клавиатуры ---
def rating_keyboard(message_id: int) -> InlineKeyboardMarkup:
    """Кнопки для оценки"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👍", callback_data=f"rate_{message_id}_1"),
                InlineKeyboardButton(text="👎", callback_data=f"rate_{message_id}_0")
            ]
        ]
    )


def control_keyboard() -> ReplyKeyboardMarkup:
    """Главная клавиатура"""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="/restart"), KeyboardButton(text="/stop"), KeyboardButton(text="/history")]
        ],
        resize_keyboard=True
    )


# --- Сохранение диалога в файл ---
def save_dialog(chat_log):
    os.makedirs("BD", exist_ok=True)
    filename = datetime.now().strftime("BD/dialog_%Y%m%d_%H%M%S.txt")
    try:
        with open(filename, "w", encoding="utf-8") as f:
            for entry in chat_log:
                f.write(f"Вопрос: {entry['Вопрос']}\n")
                f.write(f"Ответ: {entry['Ответ']}\n\n")
        logger.info(f"Диалог сохранён в {filename}")
    except Exception as e:
        logger.exception(f"Ошибка при сохранении диалога: {e}")
    return filename


# --- Команда /start ---
@dp.message(Command("start"))
async def send_welcome(message: types.Message):
    save_message(message.from_user.id, "system", "Пользователь запустил бота", username=message.from_user.username)
    await message.answer(
        "Привет! Я эмпатичный бот-психолог 🌿 Напиши свой вопрос.",
        reply_markup=control_keyboard()
    )


# --- Команда /restart ---
@dp.message(Command("restart"))
async def restart_command(message: types.Message):
    chat_log.clear()
    save_message(message.from_user.id, "system", "Пользователь перезапустил бота", username=message.from_user.username)
    await message.answer(
        "🔄 Диалог был перезапущен. Начните заново!",
        reply_markup=control_keyboard()
    )


# --- Команда /stop ---
@dp.message(Command("stop"))
async def stop_command(message: types.Message):
    user_id = message.from_user.id
    username = message.from_user.username

    save_message(user_id, "system", "Пользователь остановил бота", username=username)

    # Получаем итоговый совет
    summary = update_summary(chat_log)
    advice = advice_agent.invoke(
        {"summary": summary},
        config={"configurable": {"session_id": "advice_session"}}
    ).content.strip()

    # Сохраняем диалог
    save_dialog(chat_log)

    # Отправляем итоговый совет
    advice_message = await message.answer(f"🌟 Итоговый совет:\n{advice}", reply_markup=control_keyboard())

    # Сохраняем сообщение с советом и предлагаем оценку
    bot_msg = save_message(user_id, "bot", advice, "final_advice", username=username)
    if bot_msg:
        await message.answer("Оцените, пожалуйста, итоговый совет:", reply_markup=rating_keyboard(bot_msg.id))


# --- Команда /advice ---
@dp.message(Command("advice"))
async def final_advice(message: types.Message):
    summary = update_summary(chat_log)
    advice = advice_agent.invoke(
        {"summary": summary},
        config={"configurable": {"session_id": "advice_session"}}
    ).content.strip()

    save_dialog(chat_log)
    await message.answer(f"🌟 Итоговый совет:\n{advice}", reply_markup=control_keyboard())


# --- Команда /history ---
@dp.message(Command("history"))
async def show_history(message: types.Message):
    user_id = message.from_user.id
    username = message.from_user.username
    try:
        with SessionLocal() as session:
            msgs = session.query(Message).filter_by(user_id=user_id).order_by(Message.created_at).all()
            if not msgs:
                await message.answer("❌ У вас пока нет сохранённых сообщений.", reply_markup=control_keyboard())
                return

            history_text = ""
            for m in msgs:
                prefix = "👤 Вы:" if m.sender == "user" else "🤖 Бот:"
                history_text += f"{prefix} {m.text}\n"

            for i in range(0, len(history_text), 4000):
                await message.answer(history_text[i:i + 4000], reply_markup=control_keyboard())

        save_log(user_id, "Показана история диалогов", username)
    except Exception as e:
        logger.exception(f"Ошибка при показе истории: {e}")
        await message.answer("⚠️ Не удалось получить историю.", reply_markup=control_keyboard())


# --- Обработчик текстовых сообщений ---
@dp.message(F.text)
async def handle_message(message: types.Message):
    try:
        user_input = message.text
        user_id = message.from_user.id
        username = message.from_user.username

        # Игнорируем текстовые команды, которые уже обрабатываются отдельно
        if user_input in ["/restart", "/stop", "/history", "🔄 Restart", "🛑 Stop"]:
            return

        user_msg_id = save_message(user_id, "user", user_input, "question", username=username)

        response = await neuropsychologist_chat(
            user_input, index, model, main_agent, clarification_agent, chat_log
        )

        bot_msg_id = save_message(user_id, "bot", response, "answer", username=username)

        if bot_msg_id:
            await message.answer(response, reply_markup=control_keyboard())
            await message.answer("Оцените, пожалуйста, ответ:", reply_markup=rating_keyboard(bot_msg_id))
        else:
            await message.answer(response, reply_markup=control_keyboard())

    except Exception:
        logger.exception("Ошибка при обработке сообщения")
        await message.answer("⚠️ Произошла ошибка при обработке. Попробуйте ещё раз.", reply_markup=control_keyboard())


# --- Команда /stop (второй обработчик в файле — оставлен как в оригинале) ---
@dp.message(Command("stop"))
async def stop_command_duplicate(message: types.Message):
    user_id = message.from_user.id
    username = message.from_user.username

    save_message(user_id, "system", "Пользователь остановил бота", username=username)

    # Получаем итоговый совет
    summary = update_summary(chat_log)
    advice = advice_agent.invoke(
        {"summary": summary},
        config={"configurable": {"session_id": "advice_session"}}
    ).content.strip()

    # Сохраняем диалог
    save_dialog(chat_log)

    # Отправляем итоговый совет
    advice_message = await message.answer(f"🌟 Итоговый совет:\n{advice}", reply_markup=control_keyboard())

    # Сохраняем сообщение с советом и предлагаем оценку
    bot_msg_id = save_message(user_id, "bot", advice, "final_advice", username=username)
    if bot_msg_id:
        await message.answer("Оцените, пожалуйста, итоговый совет:", reply_markup=rating_keyboard(bot_msg_id))


# --- Оценка ответа ---
@dp.callback_query(F.data.startswith("rate_"))
async def handle_rating(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    username = callback.from_user.username
    try:
        parts = callback.data.split("_")
        message_id = int(parts[1])
        score = float(parts[2]) * 5  # 👍 = 5, 👎 = 0

        save_rating(user_id, message_id, score, username=username)
        await callback.answer("✅ Спасибо за вашу оценку!", show_alert=True)
        await callback.message.edit_reply_markup(None)
    except Exception as e:
        logger.exception(f"Ошибка при сохранении рейтинга: {e}")
        await callback.answer("⚠️ Не удалось сохранить оценку.", show_alert=True)


# --- Обработчики inline кнопок ---
@dp.callback_query(F.data == "stop")
async def stop_handler(callback: types.CallbackQuery):
    await final_advice(callback.message)


@dp.callback_query(F.data == "restart")
async def restart_handler(callback: types.CallbackQuery):
    chat_log.clear()
    await callback.message.answer(
        "🔄 Диалог был перезапущен. Начните заново!",
        reply_markup=control_keyboard()
    )


# --- FastAPI app + webhook endpoint ---
app = FastAPI()


@app.on_event("startup")
async def on_startup():
    logger.info("FastAPI startup: приложение запущено. Ожидается webhook от Telegram.")


@app.on_event("shutdown")
async def on_shutdown():
    logger.info("FastAPI shutdown: закрываем сессии.")
    try:
        await bot.session.close()
    except Exception:
        logger.exception("Ошибка при закрытии сессии бота.")


@app.post("/webhook")
async def telegram_webhook(request: Request):
    """
    Точка входа для webhook Telegram.
    Telegram POST-ит сюда JSON; мы превращаем его в aiogram.types.Update и прокидываем в Dispatcher.
    """
    try:
        data = await request.json()
        update = types.Update(**data)
        # feed_update пропускает обновление в диспетчер для обработки зарегистрированных хендлеров
        await dp.feed_update(bot, update)
        return {"ok": True}
    except Exception as e:
        logger.exception(f"Ошибка в webhook: {e}")
        return {"ok": False, "error": str(e)}


# --- Запуск приложения через uvicorn (если запускать файл напрямую) ---
if __name__ == '__main__':
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))

    uvicorn.run(
        "botpsy_8_2:app",
        host=host,
        port=port,
        log_level="info",
        #ssl_keyfile="D:/python_work/pythonProject/Psy/private_key.key",
        ssl_certfile="D:/python_work/pythonProject/Psy/certificate.crt"
    )

