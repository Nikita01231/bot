import asyncio
import logging
import os
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "8353870919"))

# Временное хранилище состояний и привязок в памяти (для продакшена заменяется на MySQL ediard_obrazovanie)
USER_STATE: dict[int, dict[str, str]] = {}
USER_LINKS: dict[int, list[dict[str, object]]] = {}


def main_keyboard(chat_id: int) -> ReplyKeyboardMarkup:
    links = USER_LINKS.get(chat_id, [])
    has_active = any(bool(item.get("active", True)) for item in links)
    pause_text = "Пауза уведомлений" if has_active else "Возобновить уведомления"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=pause_text), KeyboardButton(text="Мой статус")],
            [KeyboardButton(text="Добавить ученика"), KeyboardButton(text="Выйти")],
        ],
        resize_keyboard=True,
    )


def format_status(chat_id: int) -> str:
    links = USER_LINKS.get(chat_id, [])
    if not links:
        return "Аккаунт не привязан. Нажмите /start, чтобы привязать."
    lines = ["Привязано:"]
    for item in links:
        role_ru = "родитель" if item.get("role") == "parent" else "ученик"
        state_ru = "активно" if item.get("active", True) else "пауза"
        lines.append(f"• {item.get('name', 'Аккаунт')} ({role_ru}, {state_ru})")
    return "\n".join(lines)


async def cmd_start(message: Message) -> None:
    chat_id = message.chat.id
    USER_STATE.pop(chat_id, None)
    if USER_LINKS.get(chat_id):
        await message.answer(
            "Уведомления подключены.\n\n" + format_status(chat_id),
            reply_markup=main_keyboard(chat_id),
        )
        return
    USER_STATE[chat_id] = {"step": "login", "login": ""}
    await message.answer(
        "Привет! Я буду присылать сюда оценки из АИС Образование.\n\n"
        "Введите логин ученика или родителя для привязки.\nОтмена — /cancel"
    )


async def cmd_cancel(message: Message) -> None:
    USER_STATE.pop(message.chat.id, None)
    await message.answer("Отменено. Чтобы привязать аккаунт — /start.")


async def cmd_status(message: Message) -> None:
    chat_id = message.chat.id
    await message.answer(format_status(chat_id), reply_markup=main_keyboard(chat_id) if USER_LINKS.get(chat_id) else None)


async def cmd_unlink(message: Message) -> None:
    chat_id = message.chat.id
    USER_LINKS.pop(chat_id, None)
    USER_STATE.pop(chat_id, None)
    await message.answer("Аккаунты отвязаны, уведомления отключены.", reply_markup=ReplyKeyboardRemove())


async def handle_buttons_and_text(message: Message) -> None:
    chat_id = message.chat.id
    text = (message.text or "").strip()
    state = USER_STATE.get(chat_id)

    if state and state.get("step") == "login":
        USER_STATE[chat_id] = {"step": "pass", "login": text}
        await message.answer("Теперь введите пароль. После проверки я сразу удалю сообщение с паролем.")
        return

    if state and state.get("step") == "pass":
        try:
            await message.delete()
        except Exception:
            pass
        login = state.get("login", "")
        USER_STATE.pop(chat_id, None)
        # Здесь подключается проверка логина/пароля в БД ediard_obrazovanie
        USER_LINKS.setdefault(chat_id, []).append({"name": login, "role": "student", "active": True})
        await message.answer(f"Аккаунт «{login}» привязан.", reply_markup=main_keyboard(chat_id))
        return

    if text == "Мой статус":
        await cmd_status(message)
    elif text == "Пауза уведомлений":
        for item in USER_LINKS.get(chat_id, []):
            item["active"] = False
        await message.answer("Уведомления поставлены на паузу.", reply_markup=main_keyboard(chat_id))
    elif text == "Возобновить уведомления":
        for item in USER_LINKS.get(chat_id, []):
            item["active"] = True
        await message.answer("Уведомления возобновлены.", reply_markup=main_keyboard(chat_id))
    elif text == "Добавить ученика":
        USER_STATE[chat_id] = {"step": "login", "login": ""}
        await message.answer("Введите логин ещё одного аккаунта.\nОтмена — /cancel")
    elif text == "Выйти":
        await cmd_unlink(message)
    else:
        await message.answer("Используйте команды /start, /status, /unlink или кнопки меню.")


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_cancel, Command("cancel"))
    dp.message.register(cmd_status, Command("status"))
    dp.message.register(cmd_unlink, Command("unlink"))
    dp.message.register(handle_buttons_and_text, F.text)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
