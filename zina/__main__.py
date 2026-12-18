import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.types import BotCommand, BotCommandScopeAllChatAdministrators, BotCommandScopeAllPrivateChats

from aiogram.types import MenuButtonCommands
from . import approval
from .config import load_config
from .handlers import router
from pathlib import Path
from .storage import Memory, Storage


async def main() -> None:
    cfg = load_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Логи aiogram по каждому апдейту не нужны — в логах не должно быть следов пользователей.
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)

    bot = Bot(cfg.token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher(cfg=cfg, mem=Memory(), store=Storage(cfg.db_path))
    groups = {int(x) for x in Path('/run/groups').read_text().split(',')}
    if len(groups) != 1 or max(groups) >= 0:
        raise SystemExit('Private administration requires exactly one Telegram group')
    dp['group_id'] = next(iter(groups))
    dp['approvals'] = approval.Approvals(cfg.db_path)

    @dp.update.outer_middleware()
    async def restrict(handler, update, data):
        event = update.event
        message = getattr(event, 'message', None) if update.callback_query else event
        chat = getattr(message, 'chat', None)
        if not chat:
            return
        if chat.type == 'private':
            if update.message or (update.callback_query and (event.data or '').startswith(('u:', 's:'))):
                return await handler(update, data)
        elif chat.type == 'channel' and (update.channel_post or update.edited_channel_post):
            return await handler(update, data)
        elif chat.type in ('group', 'supergroup') and chat.id in groups:
            return await handler(update, data)

    dp.include_router(approval.router)
    dp.include_router(router)

    try:
        me = await bot.me()
    except TelegramUnauthorizedError:
        await bot.session.close()
        raise SystemExit("Telegram не принял токен. Проверьте его в @BotFather и запустите ./set_token.sh ещё раз.")

    await bot.delete_my_commands(scope=BotCommandScopeAllChatAdministrators())
    await bot.set_my_commands(
        [
            BotCommand(command="zina", description="Статус охраны"),
            BotCommand(command="poster", description="Подписи к постам · для владельца канала"),
            BotCommand(command="unban", description="Снять бан с тех, кого не пустила Зина"),
            BotCommand(command="addword", description="Добавить стоп-слова через запятую"),
            BotCommand(command="delword", description="Убрать стоп-слова"),
            BotCommand(command="words", description="Список стоп-слов"),
            BotCommand(command="channels", description="on/off — пускать ли комментарии каналов"),
        ],
        scope=BotCommandScopeAllPrivateChats(),
    )

    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    logging.getLogger("zina").info("Зина на посту: @%s", me.username)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
