import asyncio
import os
from datetime import datetime
import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
)

# Конфигурация бота на bothost.ru (Python 3.11)
BOT_TOKEN = os.getenv("BOT_TOKEN", "9016371933:AAEmJnqH_1Zc6885mfLvu4c6cOdCU4euVRE")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "nik0")
API_SECRET = os.getenv("API_SECRET", "ais_grade_secret_2026")
API_PORT = int(os.getenv("PORT", os.getenv("API_PORT", "8080")))

DATA_DIR = os.getenv("DATA_DIR", "/app/data")
if not os.path.isdir(DATA_DIR):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except OSError:
        DATA_DIR = "."

DB_PATH = os.path.join(DATA_DIR, "ais_grade_bot.db")


def make_inline_btn(text: str, callback_data: str, style: str | None = None) -> InlineKeyboardButton:
    if style:
        try:
            return InlineKeyboardButton(text=text, callback_data=callback_data, style=style)
        except TypeError:
            pass
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def make_reply_btn(text: str, style: str | None = None) -> KeyboardButton:
    if style:
        try:
            return KeyboardButton(text=text, style=style)
        except TypeError:
            pass
    return KeyboardButton(text=text)


class AuthStates(StatesGroup):
    waiting_student_code = State()
    waiting_admin_pass = State()


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                student_id INTEGER NOT NULL,
                student_label TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                linked_at TEXT NOT NULL,
                UNIQUE(tg_user_id, student_id)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                tg_user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                auth_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS grade_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                subject TEXT NOT NULL,
                grade_val TEXT NOT NULL,
                grade_date TEXT NOT NULL,
                sent_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.commit()


async def link_student(tg_user_id: int, chat_id: int, student_id: int, student_label: str) -> None:
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO subscribers (tg_user_id, chat_id, student_id, student_label, active, linked_at)
            VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(tg_user_id, student_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                student_label = CASE
                    WHEN excluded.student_label != '' THEN excluded.student_label
                    ELSE subscribers.student_label
                END,
                active = 1
            """,
            (int(tg_user_id), int(chat_id), int(student_id), student_label, now_str),
        )
        await db.commit()


async def toggle_subscriptions(tg_user_id: int, active: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE subscribers SET active = ? WHERE tg_user_id = ?",
            (1 if active else 0, int(tg_user_id)),
        )
        await db.commit()


async def unlink_all(tg_user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM subscribers WHERE tg_user_id = ?", (int(tg_user_id),))
        await db.execute("DELETE FROM admins WHERE tg_user_id = ?", (int(tg_user_id),))
        await db.commit()


async def get_user_links(tg_user_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM subscribers WHERE tg_user_id = ? ORDER BY id DESC",
            (int(tg_user_id),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def is_admin(tg_user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM admins WHERE tg_user_id = ? LIMIT 1",
            (int(tg_user_id),),
        ) as cur:
            return (await cur.fetchone()) is not None


async def set_admin(tg_user_id: int, chat_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO admins (tg_user_id, chat_id, auth_at) VALUES (?, ?, ?)",
            (int(tg_user_id), int(chat_id), datetime.now().strftime("%d.%m.%Y %H:%M")),
        )
        await db.commit()


async def get_targets_for_student(student_id: int) -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT DISTINCT chat_id FROM subscribers WHERE student_id = ? AND active = 1",
            (int(student_id),),
        ) as cur:
            return [int(r[0]) for r in await cur.fetchall()]


def auth_choice_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                make_reply_btn("Войти по ID ученика", style="primary"),
                make_reply_btn("Вход администратора", style="success"),
            ],
            [
                make_reply_btn("Мой статус", style="primary"),
            ],
        ],
        resize_keyboard=True,
    )


def active_menu_kb(is_paused: bool = False) -> ReplyKeyboardMarkup:
    toggle_text = "Включить уведомления" if is_paused else "Пауза уведомлений"
    toggle_style = "success" if is_paused else "primary"
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                make_reply_btn(toggle_text, style=toggle_style),
                make_reply_btn("Добавить ученика", style="primary"),
            ],
            [
                make_reply_btn("Мой статус", style="primary"),
                make_reply_btn("Выйти", style="danger"),
            ],
        ],
        resize_keyboard=True,
    )


def quick_actions_kb(student_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                make_inline_btn("Обновить привязку", f"relink:{student_id}", style="primary"),
                make_inline_btn("Отключить", f"off:{student_id}", style="danger"),
            ]
        ]
    )


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    links = await get_user_links(message.from_user.id)
    admin_flag = await is_admin(message.from_user.id)

    if links or admin_flag:
        is_paused = bool(links) and all(int(x.get("active", 1)) == 0 for x in links)
        await message.answer(
            "Авторизация в боте активна. Вы будете получать уведомления о новых оценках напрямую с сайта.",
            reply_markup=active_menu_kb(is_paused=is_paused),
        )
        return

    await message.answer(
        "Пройдите авторизацию через бота, чтобы привязать ученика и получать уведомления о новых оценках напрямую с сайта:",
        reply_markup=auth_choice_kb(),
    )


@dp.message(F.text.in_(["Войти по ID ученика", "Добавить ученика"]))
async def ask_student_code(message: Message, state: FSMContext) -> None:
    await state.set_state(AuthStates.waiting_student_code)
    await message.answer(
        "Введите ID ученика из системы (например: <code>12</code>) "
        "или формат <code>ID:Имя Фамилия</code> (например: <code>12:Иван Иванов</code>):",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(AuthStates.waiting_student_code)
async def process_student_code(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    digits = "".join(ch for ch in raw.split(":", 1)[0] if ch.isdigit())
    if not digits:
        await message.answer("Введите числовой ID ученика (например: <code>12</code>):", parse_mode="HTML")
        return

    student_id = int(digits)
    label = raw.split(":", 1)[1].strip() if ":" in raw else ""

    await link_student(
        tg_user_id=message.from_user.id,
        chat_id=message.chat.id,
        student_id=student_id,
        student_label=label,
    )
    await state.clear()
    await message.answer(
        f"Авторизация выполнена. Уведомления о новых оценках для ученика <b>#{student_id}</b>"
        + (f" ({label})" if label else "")
        + " подключены.",
        parse_mode="HTML",
        reply_markup=active_menu_kb(is_paused=False),
    )


@dp.message(F.text == "Вход администратора")
async def ask_admin_pass(message: Message, state: FSMContext) -> None:
    await state.set_state(AuthStates.waiting_admin_pass)
    await message.answer("Введите пароль администратора:", reply_markup=ReplyKeyboardRemove())


@dp.message(AuthStates.waiting_admin_pass)
async def process_admin_pass(message: Message, state: FSMContext) -> None:
    if (message.text or "").strip() == ADMIN_PASSWORD:
        await set_admin(message.from_user.id, message.chat.id)
        await state.clear()
        await message.answer(
            "Доступ администратора подтверждён.",
            reply_markup=active_menu_kb(is_paused=False),
        )
    else:
        await message.answer("Неверный пароль. Попробуйте ещё раз:")


@dp.message(F.text == "Мой статус")
async def show_status(message: Message) -> None:
    links = await get_user_links(message.from_user.id)
    admin_flag = await is_admin(message.from_user.id)

    if not links and not admin_flag:
        await message.answer("Вы ещё не авторизованы в боте.", reply_markup=auth_choice_kb())
        return

    lines = ["<b>Статус авторизации в боте</b>"]
    if admin_flag:
        lines.append("Роль: <b>Администратор</b>")
    if links:
        for r in links:
            st_label = "активны" if int(r.get("active", 1)) == 1 else "на паузе"
            lbl = f" ({r['student_label']})" if r.get("student_label") else ""
            lines.append(f"Ученик <b>#{r['student_id']}</b>{lbl} — уведомления {st_label}")

    is_paused = bool(links) and all(int(x.get("active", 1)) == 0 for x in links)
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=active_menu_kb(is_paused=is_paused))


@dp.message(F.text.in_(["Пауза уведомлений", "Включить уведомления"]))
async def toggle_notif(message: Message) -> None:
    enable = message.text == "Включить уведомления"
    await toggle_subscriptions(message.from_user.id, active=enable)
    await message.answer(
        "Уведомления о новых оценках включены." if enable else "Уведомления поставлены на паузу.",
        reply_markup=active_menu_kb(is_paused=not enable),
    )


@dp.message(F.text == "Выйти")
async def logout_user(message: Message, state: FSMContext) -> None:
    await unlink_all(message.from_user.id)
    await state.clear()
    await message.answer("Авторизация сброшена. Выберите способ входа:", reply_markup=auth_choice_kb())


@dp.callback_query(F.data.startswith("off:"))
async def cb_off_student(callback: CallbackQuery) -> None:
    student_id = int(callback.data.split(":", 1)[1])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE subscribers SET active = 0 WHERE tg_user_id = ? AND student_id = ?",
            (int(callback.from_user.id), student_id),
        )
        await db.commit()
    await callback.answer("Уведомления по ученику отключены")


@dp.callback_query(F.data.startswith("relink:"))
async def cb_relink_student(callback: CallbackQuery, state: FSMContext) -> None:
    student_id = int(callback.data.split(":", 1)[1])
    await link_student(callback.from_user.id, callback.message.chat.id, student_id, "")
    await callback.answer("Привязка обновлена")


@dp.message()
async def fallback_msg(message: Message, state: FSMContext) -> None:
    links = await get_user_links(message.from_user.id)
    admin_flag = await is_admin(message.from_user.id)
    if not links and not admin_flag:
        await message.answer("Для получения оценок пройдите авторизацию:", reply_markup=auth_choice_kb())
        return
    is_paused = bool(links) and all(int(x.get("active", 1)) == 0 for x in links)
    await message.answer("Используйте кнопки меню.", reply_markup=active_menu_kb(is_paused=is_paused))


async def handle_grade_notify(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    if payload.get("secret") != API_SECRET:
        return web.json_response({"ok": False, "error": "Forbidden"}, status=403)

    student_id = int(payload.get("student_id") or 0)
    if student_id < 1:
        return web.json_response({"ok": False, "error": "Invalid student_id"}, status=400)

    student_name = str(payload.get("student_name") or f"Ученик #{student_id}").strip()
    class_name = str(payload.get("class_name") or "").strip()
    subject = str(payload.get("subject") or "Предмет").strip()
    grade_val = str(payload.get("grade") or "").strip()
    grade_date = str(payload.get("grade_date") or "").strip()
    lesson_num = str(payload.get("lesson_number") or "").strip()
    weight = str(payload.get("weight") or "").strip()
    attendance = str(payload.get("attendance") or "").strip()
    note = str(payload.get("note") or "").strip()
    teacher_name = str(payload.get("teacher_name") or "").strip()

    badge = grade_val if grade_val else (attendance if attendance else "Запись")
    lines = [
        "<b>Новая оценка в журнале</b>",
        f"<b>Ученик:</b> {student_name}" + (f" ({class_name})" if class_name else ""),
        f"<b>Предмет:</b> {subject}",
        f"<b>Оценка / отметка:</b> <code>{badge}</code>",
    ]
    if grade_date:
        lines.append(f"<b>Дата:</b> {grade_date}" + (f" · урок {lesson_num}" if lesson_num else ""))
    if weight and weight != "1":
        lines.append(f"<b>Вес оценки:</b> {weight}")
    if teacher_name:
        lines.append(f"<b>Учитель:</b> {teacher_name}")
    if note:
        lines.append(f"<b>Комментарий:</b> {note}")

    msg_text = "\n".join(lines)
    targets = await get_targets_for_student(student_id)
    sent_count = 0

    for chat_id in targets:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=msg_text,
                parse_mode="HTML",
                reply_markup=quick_actions_kb(student_id),
            )
            sent_count += 1
        except Exception:
            pass

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO grade_logs (student_id, student_name, subject, grade_val, grade_date, sent_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                student_id,
                student_name,
                subject,
                badge,
                grade_date,
                sent_count,
                datetime.now().strftime("%d.%m.%Y %H:%M"),
            ),
        )
        await db.commit()

    return web.json_response({"ok": True, "sent_count": sent_count})


async def start_http() -> None:
    app = web.Application()
    app.router.add_post("/api/grade-notify", handle_grade_notify)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", API_PORT).start()


async def main() -> None:
    await init_db()
    await start_http()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
