import asyncio
import contextlib
import logging
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeDefault, BotCommandScopeChat
from app.core.config import settings
from app.database.engine import init_models
from app.handlers.admin import admin_router
from app.handlers.play import play_router
from app.handlers.creator import creator_router


async def set_main_menu(bot: Bot):
    user_commands = [
        BotCommand(command="start", description="🏠 Bosh menyu"),
        BotCommand(command="mytests", description="📂 Mening testlarim"),
        BotCommand(command="help", description="❓ Qo'llanma va namuna"),
        BotCommand(command="clear", description="🧹 Tozalash"),
    ]
    await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())

    if settings.ADMIN_ID:
        admin_commands = user_commands + [
            BotCommand(command="stats", description="📊 Statistika"),
            BotCommand(command="admin_quizzes", description="📋 Top testlar"),
            BotCommand(command="export", description="💾 Excel hisobot"),
            BotCommand(command="send", description="📢 Xabar tarqatish"),
        ]
        with contextlib.suppress(Exception):
            await bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=settings.ADMIN_ID)
            )


async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
    )
    await init_models()

    bot = Bot(token=settings.BOT_TOKEN)
    dp = Dispatcher()

    dp.include_router(admin_router)
    dp.include_router(play_router)
    dp.include_router(creator_router)

    await bot.delete_webhook(drop_pending_updates=True)
    await set_main_menu(bot)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Bot to'xtatildi.")