import asyncio
import os
import time

import asyncpg
from aiogram import Bot, Dispatcher
from aiogram.types import Message, ChatMemberUpdated
from aiogram.filters import Command

from config import BOT_TOKEN

DATABASE_URL = os.getenv("DATABASE_URL")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
pool = None


async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)

    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users(
                chat_id BIGINT,
                user_id BIGINT,
                username TEXT,
                first_name TEXT,
                PRIMARY KEY(chat_id, user_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS managers(
                admin_id BIGINT,
                group_id BIGINT,
                group_title TEXT,
                PRIMARY KEY(admin_id, group_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS selected_group(
                admin_id BIGINT PRIMARY KEY,
                group_id BIGINT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_kicks(
                id SERIAL PRIMARY KEY,
                chat_id BIGINT,
                user_id BIGINT,
                kick_at DOUBLE PRECISION
            )
        """)


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer("Бот работает")


@dp.chat_member()
async def user_join(event: ChatMemberUpdated):
    user = event.new_chat_member.user
    chat_id = event.chat.id
    user_id = user.id
    username = user.username
    first_name = user.first_name
    status = event.new_chat_member.status

    async with pool.acquire() as conn:
        if status == "member":
            await conn.execute("""
                INSERT INTO users (chat_id, user_id, username, first_name)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (chat_id, user_id)
                DO UPDATE SET username=$3, first_name=$4
            """, chat_id, user_id, username, first_name)

        elif status in ("left", "kicked"):
            await conn.execute(
                "DELETE FROM users WHERE chat_id=$1 AND user_id=$2",
                chat_id, user_id
            )


@dp.message(Command("link"))
async def link_group(message: Message):
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Эта команда работает только в группе")
        return

    member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    if member.status not in ("administrator", "creator"):
        await message.answer("Только администратор может привязать группу")
        return

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO managers (admin_id, group_id, group_title)
            VALUES ($1, $2, $3)
            ON CONFLICT (admin_id, group_id)
            DO UPDATE SET group_title=$3
        """, message.from_user.id, message.chat.id, message.chat.title)

    await message.answer("Группа привязана. Теперь можно управлять ей из лички с ботом.")


@dp.message(Command("groups"))
async def groups_list(message: Message):
    if message.chat.type != "private":
        return

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT group_id, group_title FROM managers WHERE admin_id=$1",
            message.from_user.id
        )

    if not rows:
        await message.answer("У вас нет привязанных групп. Добавьте бота в группу и выполните там /link")
        return

    text = "Ваши группы:\n"
    for row in rows:
        text += f"{row['group_title']} — `{row['group_id']}`\n"

    await message.answer(text, parse_mode="Markdown")


@dp.message(Command("select"))
async def select_group(message: Message):
    if message.chat.type != "private":
        return

    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("Использование: /select group_id")
        return

    try:
        group_id = int(parts[1])
    except ValueError:
        await message.answer("group_id должен быть числом")
        return

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM managers WHERE admin_id=$1 AND group_id=$2",
            message.from_user.id, group_id
        )

    if not row:
        await message.answer("Эта группа вам не привязана")
        return

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO selected_group (admin_id, group_id)
            VALUES ($1, $2)
            ON CONFLICT (admin_id)
            DO UPDATE SET group_id=$2
        """, message.from_user.id, group_id)

    await message.answer("Группа выбрана")


@dp.message(Command("add"))
async def add_user(message: Message):
    if message.chat.type != "private":
        await message.answer("Эта команда работает в личке с ботом")
        return

    async with pool.acquire() as conn:
        selected = await conn.fetchrow(
            "SELECT group_id FROM selected_group WHERE admin_id=$1",
            message.from_user.id
        )

    if not selected:
        await message.answer("Сначала выберите группу через /select group_id")
        return

    group_id = selected["group_id"]

    parts = message.text.split()
    if len(parts) != 3:
        await message.answer("/add @username seconds")
        return

    username = parts[1].replace("@", "")

    try:
        seconds = int(parts[2])
    except ValueError:
        await message.answer("seconds должен быть числом")
        return

    member = await bot.get_chat_member(group_id, message.from_user.id)
    if member.status not in ("administrator", "creator"):
        await message.answer("Вы не администратор выбранной группы")
        return

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id FROM users WHERE username=$1 AND chat_id=$2",
            username, group_id
        )

    if not row:
        await message.answer("Пользователь не найден в базе этой группы")
        return

    user_id = row["user_id"]
    kick_at = time.time() + seconds

    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO pending_kicks (chat_id, user_id, kick_at) VALUES ($1, $2, $3)",
            group_id, user_id, kick_at
        )

    await message.answer(
        f"Пользователь @{username} будет удалён из группы через {seconds} сек"
    )


async def kick_loop():
    while True:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, chat_id, user_id FROM pending_kicks WHERE kick_at <= $1",
                time.time()
            )

            for row in rows:
                try:
                    await bot.ban_chat_member(row["chat_id"], row["user_id"])
                    await bot.unban_chat_member(row["chat_id"], row["user_id"])
                except Exception as e:
                    print("Ошибка удаления:", e)

                await conn.execute(
                    "DELETE FROM pending_kicks WHERE id=$1",
                    row["id"]
                )

        await asyncio.sleep(30)


async def main():
    await init_db()
    asyncio.create_task(kick_loop())
    await dp.start_polling(
        bot,
        allowed_updates=["message", "chat_member"]
    )


if __name__ == "__main__":
    asyncio.run(main())