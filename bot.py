import asyncio
import hashlib
import logging
import os
import re
from html import escape
from typing import Any

import aiomysql
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ais_tg_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "8353870919"))

DB_HOST = os.getenv("DB_HOST", "").strip()
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_NAME = os.getenv("DB_NAME", "ediard_obrazovanie").strip()
DB_USER = os.getenv("DB_USER", "").strip()
DB_PASS = os.getenv("DB_PASS", "").strip()

DB_POOL: aiomysql.Pool | None = None


def cut_text(value: str, limit: int) -> str:
    value = (value or "").strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def grade_label(value: Any) -> str:
    s = str(value or "").strip()
    return "Н/А" if s == "0" else s


def pick_name(row: dict[str, Any]) -> str:
    for key in ("full_name", "fio", "name"):
        val = str(row.get(key) or "").strip()
        if val:
            return val
    parts = [str(row.get("last_name") or "").strip(), str(row.get("first_name") or "").strip()]
    return " ".join(p for p in parts if p).strip()


def role_label(role: str) -> str:
    return "родитель" if role == "parent" else "ученик"


def main_keyboard(links: list[dict[str, Any]]) -> ReplyKeyboardMarkup:
    has_active = any(int(item.get("active", 1)) == 1 for item in links)
    pause_btn = "Пауза уведомлений" if has_active else "Возобновить уведомления"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=pause_btn), KeyboardButton(text="Мой статус")],
            [KeyboardButton(text="Добавить ученика"), KeyboardButton(text="Выйти")],
        ],
        resize_keyboard=True,
    )


def help_text() -> str:
    return (
        "Я присылаю уведомления о новых оценках из АИС Образование.\n\n"
        "/start — привязать аккаунт или открыть меню\n"
        "/status — что сейчас привязано\n"
        "/unlink — отключить уведомления\n"
        "/cancel — отменить ввод"
    )


async def get_pool() -> aiomysql.Pool | None:
    global DB_POOL
    if DB_POOL is not None and not DB_POOL.closed:
        return DB_POOL
    if not (DB_HOST and DB_NAME and DB_USER):
        return None
    DB_POOL = await aiomysql.create_pool(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASS,
        db=DB_NAME,
        charset="utf8mb4",
        autocommit=True,
        minsize=1,
        maxsize=5,
    )
    return DB_POOL


async def ensure_schema() -> None:
    pool = await get_pool()
    if pool is None:
        return
    tail = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    sqls = [
        f"""
        CREATE TABLE IF NOT EXISTS `tg_links` (
            `chat_id`      BIGINT       NOT NULL,
            `role`         VARCHAR(10)  NOT NULL,
            `account_id`   BIGINT       NOT NULL,
            `display_name` VARCHAR(190) NOT NULL DEFAULT '',
            `active`       TINYINT(1)   NOT NULL DEFAULT 1,
            `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (`chat_id`, `role`, `account_id`),
            KEY `idx_account` (`role`, `account_id`, `active`)
        ) {tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS `tg_state` (
            `chat_id`    BIGINT       NOT NULL,
            `step`       VARCHAR(10)  NOT NULL DEFAULT '',
            `login`      VARCHAR(190) NOT NULL DEFAULT '',
            `updated_at` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (`chat_id`)
        ) {tail}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS `tg_attempts` (
            `id`         INT          NOT NULL AUTO_INCREMENT,
            `chat_id`    BIGINT       NOT NULL,
            `login`      VARCHAR(100) NOT NULL DEFAULT '',
            `created_at` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (`id`),
            KEY `idx_chat` (`chat_id`, `created_at`),
            KEY `idx_login` (`login`, `created_at`)
        ) {tail}
        """,
    ]
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            for sql in sqls:
                await cur.execute(sql)


async def get_state(chat_id: int) -> dict[str, str]:
    pool = await get_pool()
    if pool is None:
        return {"step": "", "login": ""}
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT `step`, `login` FROM `tg_state` WHERE `chat_id` = %s AND `updated_at` > DATE_SUB(NOW(), INTERVAL 10 MINUTE)",
                (chat_id,),
            )
            row = await cur.fetchone()
    return {"step": str(row["step"] or ""), "login": str(row["login"] or "")} if row else {"step": "", "login": ""}


async def set_state(chat_id: int, step: str, login: str = "") -> None:
    pool = await get_pool()
    if pool is None:
        return
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO `tg_state` (`chat_id`, `step`, `login`, `updated_at`)
                VALUES (%s, %s, %s, NOW())
                ON DUPLICATE KEY UPDATE `step` = VALUES(`step`), `login` = VALUES(`login`), `updated_at` = NOW()
                """,
                (chat_id, step, login),
            )


async def clear_state(chat_id: int) -> None:
    pool = await get_pool()
    if pool is None:
        return
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM `tg_state` WHERE `chat_id` = %s", (chat_id,))


async def get_links(chat_id: int, only_active: bool = False) -> list[dict[str, Any]]:
    pool = await get_pool()
    if pool is None:
        return []
    sql = "SELECT `role`, `account_id`, `display_name`, `active` FROM `tg_links` WHERE `chat_id` = %s"
    if only_active:
        sql += " AND `active` = 1"
    sql += " ORDER BY `created_at`"
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(sql, (chat_id,))
            rows = await cur.fetchall()
    return list(rows or [])


async def set_active_links(chat_id: int, active: int) -> None:
    pool = await get_pool()
    if pool is None:
        return
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("UPDATE `tg_links` SET `active` = %s WHERE `chat_id` = %s", (active, chat_id))


async def unlink_chat_db(chat_id: int) -> None:
    pool = await get_pool()
    if pool is None:
        return
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM `tg_links` WHERE `chat_id` = %s", (chat_id,))
            await cur.execute("DELETE FROM `tg_state` WHERE `chat_id` = %s", (chat_id,))


async def attempts_blocked(chat_id: int, login: str) -> bool:
    pool = await get_pool()
    if pool is None:
        return False
    norm_login = cut_text(login, 100)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM `tg_attempts` WHERE `chat_id` = %s AND `created_at` > DATE_SUB(NOW(), INTERVAL 15 MINUTE)",
                (chat_id,),
            )
            c1 = int((await cur.fetchone() or [0])[0])
            if c1 >= 5:
                return True
            await cur.execute(
                "SELECT COUNT(*) FROM `tg_attempts` WHERE `login` = %s AND `created_at` > DATE_SUB(NOW(), INTERVAL 15 MINUTE)",
                (norm_login,),
            )
            c2 = int((await cur.fetchone() or [0])[0])
            return c2 >= 10


async def record_failed_attempt(chat_id: int, login: str) -> None:
    pool = await get_pool()
    if pool is None:
        return
    norm_login = cut_text(login, 100)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("INSERT INTO `tg_attempts` (`chat_id`, `login`) VALUES (%s, %s)", (chat_id, norm_login))


def password_matches(row: dict[str, Any], raw_pass: str) -> bool:
    db_pass = ""
    for key in ("password", "pass", "password_hash"):
        if row.get(key) is not None and str(row.get(key)) != "":
            db_pass = str(row.get(key))
            break
    if not db_pass or not raw_pass:
        return False
    md5_hex = hashlib.md5(raw_pass.encode("utf-8")).hexdigest()
    if db_pass == md5_hex or db_pass == raw_pass:
        return True
    # Поддержка bcrypt / argon2 хешей через опциональный passlib при наличии
    if db_pass.startswith(("$2a$", "$2b$", "$2y$", "$argon2")):
        try:
            from passlib.hash import bcrypt  # type: ignore

            if db_pass.startswith(("$2a$", "$2b$", "$2y$")):
                return bool(bcrypt.verify(raw_pass, db_pass))
        except Exception:
            return False
    return False


async def auth_lookup(login: str, raw_pass: str) -> dict[str, Any] | None:
    pool = await get_pool()
    if pool is None:
        return None
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            for role, table in (("student", "students"), ("parent", "parents")):
                try:
                    await cur.execute(f"SELECT * FROM `{table}` WHERE `login` = %s OR `email` = %s LIMIT 1", (login, login))
                    row = await cur.fetchone()
                except Exception:
                    continue
                if row and password_matches(row, raw_pass):
                    return {
                        "role": role,
                        "id": int(row["id"]),
                        "name": pick_name(row),
                    }
    return None


async def children_of_parent(parent_id: int) -> list[dict[str, str]]:
    pool = await get_pool()
    if pool is None:
        return []
    kids: dict[int, dict[str, str]] = {}
    queries = [
        ("SELECT s.* FROM `students` s JOIN `parent_children` pc ON pc.student_id = s.id WHERE pc.parent_id = %s", (parent_id,)),
        ("SELECT * FROM `students` WHERE `parent_id` = %s", (parent_id,)),
        ("SELECT s.* FROM `students` s JOIN `parents_students` ps ON ps.student_id = s.id WHERE ps.parent_id = %s", (parent_id,)),
    ]
    async with pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            for sql, params in queries:
                try:
                    await cur.execute(sql, params)
                    rows = await cur.fetchall()
                    for row in rows or []:
                        sid = int(row["id"])
                        kids[sid] = {
                            "name": pick_name(row),
                            "class": str(row.get("class_name") or "").strip(),
                        }
                except Exception:
                    continue
    return list(kids.values())


async def save_link(chat_id: int, role: str, account_id: int, display_name: str) -> None:
    pool = await get_pool()
    if pool is None:
        return
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO `tg_links` (`chat_id`, `role`, `account_id`, `display_name`, `active`)
                VALUES (%s, %s, %s, %s, 1)
                ON DUPLICATE KEY UPDATE `display_name` = VALUES(`display_name`), `active` = 1
                """,
                (chat_id, role, account_id, cut_text(display_name, 190)),
            )
            await cur.execute("DELETE FROM `tg_state` WHERE `chat_id` = %s", (chat_id,))
            await cur.execute("DELETE FROM `tg_attempts` WHERE `chat_id` = %s", (chat_id,))


def format_links(links: list[dict[str, Any]]) -> str:
    out = []
    for item in links:
        name = str(item.get("display_name") or "").strip() or f"ID {item.get('account_id')}"
        state_ru = "активно" if int(item.get("active", 1)) == 1 else "пауза"
        out.append(f"• {escape(name)} ({role_label(str(item.get('role') or 'student'))}, {state_ru})")
    return "\n".join(out)


async def send_status(message: Message) -> None:
    chat_id = message.chat.id
    links = await get_links(chat_id, only_active=False)
    if not links:
        await message.answer("Аккаунт не привязан. Нажмите /start, чтобы привязать.")
        return
    await message.answer(
        "Привязано:\n" + format_links(links),
        parse_mode="HTML",
        reply_markup=main_keyboard(links),
    )


async def start_login(message: Message) -> None:
    chat_id = message.chat.id
    await set_state(chat_id, "login", "")
    await message.answer(
        "Привет! Я буду присылать сюда оценки из АИС Образование.\n\n"
        "Для начала привяжем аккаунт. Введите <b>логин</b> ученика или родителя — тот же, что вы используете для входа на сайт.\n\n"
        "Отмена — /cancel",
        parse_mode="HTML",
    )


async def cmd_start(message: Message) -> None:
    if message.chat.type != "private":
        return
    chat_id = message.chat.id
    await clear_state(chat_id)
    links = await get_links(chat_id, only_active=False)
    if links:
        await message.answer(
            "✅ Уведомления подключены:\n"
            + format_links(links)
            + "\n\nЧтобы добавить ещё один аккаунт — нажмите «Добавить ученика».",
            parse_mode="HTML",
            reply_markup=main_keyboard(links),
        )
        return
    await start_login(message)


async def cmd_cancel(message: Message) -> None:
    if message.chat.type != "private":
        return
    await clear_state(message.chat.id)
    await message.answer("Отменено. Чтобы привязать аккаунт — /start.")


async def cmd_status(message: Message) -> None:
    if message.chat.type != "private":
        return
    await send_status(message)


async def cmd_unlink(message: Message) -> None:
    if message.chat.type != "private":
        return
    chat_id = message.chat.id
    await unlink_chat_db(chat_id)
    await message.answer(
        "Готово, аккаунты отвязаны и уведомления отключены. Чтобы подключить снова — /start.",
        reply_markup=ReplyKeyboardRemove(),
    )


async def cmd_help(message: Message) -> None:
    if message.chat.type != "private":
        return
    await message.answer(help_text())


async def finish_link(message: Message, login: str, raw_pass: str) -> None:
    chat_id = message.chat.id
    if await attempts_blocked(chat_id, login):
        await clear_state(chat_id)
        await message.answer("⛔ Слишком много неудачных попыток. Попробуйте через 15 минут.")
        return

    acc = await auth_lookup(login, raw_pass)
    if not acc:
        await record_failed_attempt(chat_id, login)
        await set_state(chat_id, "login", "")
        await message.answer(
            "❌ Неверный логин или пароль.\n\nВведите <b>логин</b> ещё раз или нажмите /cancel.",
            parse_mode="HTML",
        )
        return

    display_name = acc["name"] or login
    await save_link(chat_id, acc["role"], acc["id"], display_name)

    safe_name = escape(display_name)
    if acc["role"] == "parent":
        kids = await children_of_parent(acc["id"])
        txt = f"✅ Готово! Аккаунт родителя <b>{safe_name}</b> привязан.\n\n"
        if kids:
            txt += "Дети:\n"
            for kid in kids:
                cls_part = f" ({escape(kid['class'])})" if kid["class"] else ""
                txt += f"• {escape(kid['name'])}{cls_part}\n"
            txt += "\nО новых оценках будет приходить сообщение сюда."
        else:
            txt += "Пока к аккаунту не привязаны дети. Как только школа их добавит — уведомления начнут приходить сами."
    else:
        txt = f"✅ Готово! Аккаунт ученика <b>{safe_name}</b> привязан.\n\nО новых оценках будет приходить сообщение сюда."

    links = await get_links(chat_id, only_active=False)
    await message.answer(
        txt + "\n\n/status — что привязано, /unlink — отключить",
        parse_mode="HTML",
        reply_markup=main_keyboard(links),
    )


async def handle_text(message: Message) -> None:
    if message.chat.type != "private":
        return
    chat_id = message.chat.id
    text = (message.text or "").strip()
    state = await get_state(chat_id)

    if state["step"] == "pass":
        try:
            await message.delete()
        except Exception:
            pass
        if not text:
            await message.answer("Отправьте пароль текстом или /cancel для отмены.")
            return
        await finish_link(message, state["login"], text)
        return

    if state["step"] == "login":
        if not text:
            await message.answer("Отправьте логин текстом или /cancel для отмены.")
            return
        norm_login = cut_text(text, 100)
        await set_state(chat_id, "pass", norm_login)
        await message.answer(
            "Теперь введите <b>пароль</b>.\n\n"
            "🔒 Я сразу удалю ваше сообщение с паролем из чата и нигде его не сохраняю.",
            parse_mode="HTML",
        )
        return

    if text == "Мой статус":
        await send_status(message)
        return
    if text == "Пауза уведомлений":
        await set_active_links(chat_id, 0)
        links = await get_links(chat_id, only_active=False)
        await message.answer(
            "⏸ Уведомления поставлены на паузу. Нажмите «Возобновить уведомления», чтобы включить снова.",
            reply_markup=main_keyboard(links),
        )
        return
    if text == "Возобновить уведомления":
        await set_active_links(chat_id, 1)
        links = await get_links(chat_id, only_active=False)
        await message.answer("▶️ Уведомления возобновлены.", reply_markup=main_keyboard(links))
        return
    if text == "Добавить ученика":
        await start_login(message)
        return
    if text == "Выйти":
        await cmd_unlink(message)
        return

    links = await get_links(chat_id, only_active=False)
    if links:
        await message.answer(
            "Всё подключено ✅ Новые оценки придут сюда автоматически.\n\n" + help_text(),
            reply_markup=main_keyboard(links),
        )
    else:
        await message.answer("Чтобы получать уведомления об оценках, привяжите аккаунт: /start")


async def notify_grade(bot: Bot, item: dict[str, Any]) -> int:
    pool = await get_pool()
    if pool is None:
        return 0
    sid = int(item.get("student_id") or 0)
    if sid < 1:
        return 0

    chat_ids: set[int] = set()
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT `chat_id` FROM `tg_links` WHERE `active` = 1 AND `role` = 'student' AND `account_id` = %s",
                (sid,),
            )
            for (cid,) in await cur.fetchall() or []:
                chat_ids.add(int(cid))

            parent_ids: list[int] = []
            for sql in (
                "SELECT `parent_id` FROM `parent_children` WHERE `student_id` = %s",
                "SELECT `parent_id` FROM `students` WHERE `id` = %s",
                "SELECT `parent_id` FROM `parents_students` WHERE `student_id` = %s",
            ):
                try:
                    await cur.execute(sql, (sid,))
                    for (pid,) in await cur.fetchall() or []:
                        if pid and int(pid) > 0:
                            parent_ids.append(int(pid))
                except Exception:
                    continue

            if parent_ids:
                placeholders = ", ".join(["%s"] * len(parent_ids))
                await cur.execute(
                    f"SELECT `chat_id` FROM `tg_links` WHERE `active` = 1 AND `role` = 'parent' AND `account_id` IN ({placeholders})",
                    tuple(parent_ids),
                )
                for (cid,) in await cur.fetchall() or []:
                    chat_ids.add(int(cid))

        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM `students` WHERE `id` = %s LIMIT 1", (sid,))
            st_row = await cur.fetchone() or {}

    if not chat_ids:
        return 0

    student_name = pick_name(st_row) or f"ID {sid}"
    class_name = str(item.get("class_name") or "").strip() or str(st_row.get("class_name") or "").strip()
    grade = grade_label(item.get("grade"))
    old_grade = str(item.get("old_grade") or "").strip()
    changed = old_grade != ""
    old_label = grade_label(old_grade) if changed else ""

    lines = [
        "✏️ <b>Оценка изменена</b>" if changed else "🆕 <b>Новая оценка</b>",
        f"👤 {escape(student_name)}" + (f" ({escape(class_name)})" if class_name else ""),
        f"📚 {escape(str(item.get('subject') or '').strip() or 'Предмет')}",
        f"⭐ Оценка: <b>{escape(f'{old_label} → {grade}' if changed else grade)}</b>",
    ]
    weight = int(item.get("weight") or 1)
    if weight > 1:
        lines.append(f"⚖️ Вес: {weight}")

    grade_date = str(item.get("grade_date") or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", grade_date)
    if m:
        lesson = int(item.get("lesson_number") or 0)
        lines.append(f"📅 {m.group(3)}.{m.group(2)}.{m.group(1)}" + (f" · урок {lesson}" if lesson > 1 else ""))

    teacher = str(item.get("teacher_name") or "").strip()
    if teacher:
        lines.append(f"👩‍🏫 {escape(teacher)}")

    note = str(item.get("note") or "").strip()
    if note:
        lines.append(f"💬 {escape(cut_text(note, 300))}")

    text = "\n".join(lines)
    sent = 0
    for cid in chat_ids:
        try:
            await bot.send_message(cid, text, parse_mode="HTML", disable_web_page_preview=True)
            sent += 1
        except Exception as exc:
            logger.warning("Не удалось отправить уведомление в chat_id=%s: %s", cid, exc)
    return sent


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_cancel, Command("cancel"))
    dp.message.register(cmd_status, Command("status"))
    dp.message.register(cmd_unlink, Command("unlink"))
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(handle_text, F.text)

    try:
        await ensure_schema()
    except Exception as exc:
        logger.warning("Ошибка инициализации таблиц БД при старте: %s", exc)

    await bot.delete_webhook(drop_pending_updates=False)
    logger.info("Вебхук удалён, запускаем polling для ADMIN_CHAT_ID=%s", ADMIN_CHAT_ID)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
