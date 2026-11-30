import asyncio
from html import escape
import re
import unicodedata

from aiohttp import web

from aiogram.webhook.aiohttp_server import setup_application, SimpleRequestHandler
from aiogram.client.default import DefaultBotProperties
from aiogram import Bot, Dispatcher, types, Router
from aiogram.filters import Command
from aiogram.enums import ChatType, MessageEntityType, ParseMode
from aiogram.enums.chat_member_status import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from config import config, logger, APP_PATH

# Инициализация бота и диспетчера aiogram 3
bot = Bot(token=config.telegram_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)

SOME_TYPICAL_SPAM = re.compile(
    r'бонанз|играю в этом казино|КТО ХОЧЕТ ЗАРАБОТАТЬ|онлайн казик|\bинтим\b'
    r'|срочно.*требу.тся.*человек|лучшее казино|официальное казино|(?:доход|оплата).*от.*рублей.*(?:месяц|день)'
    r'|казино|доходность от|доход от.*день'
    r'|зараб.*без.*опыта'
    r'|ищешь способ заработать'
    r'|пассивный.*заработок.*день'
    r'|срочно.*ищу.*человек'
    r'|(?:пассивн|дополнит|требу.т).*(?:заработ|доход)'
    r'|(?:заработ|доход|прибыл|оплата).*(руб|\$|доллар|евро).*(ден|недел|месяц)'
    r'|удаленка.*\bл.?с\b'
    ,
    flags=re.IGNORECASE | re.UNICODE  # Добавлен флаг UNICODE для лучшей работы с кириллицей
)
BOT_LINK_PATTERN = re.compile(r"(?:t\.me/|\B@)(\w+(?:_bot|bot))\b", re.IGNORECASE | re.UNICODE | re.DOTALL)
MAX_HAN_SPAM_LENGTH = 120
HAN_SPAM_REASON = "короткое сообщение из иероглифов"


def is_short_han_spam(text: str | None, entities: list[types.MessageEntity] | None = None) -> bool:
    if not text:
        return False

    # Telegram задаёт границы ссылок в кодовых единицах UTF-16.
    links = [entity for entity in entities or () if entity.type in (MessageEntityType.URL, MessageEntityType.MENTION)]
    if links:
        encoded = bytearray(text, "utf-16-le")
        for link in sorted(links, key=lambda entity: entity.offset, reverse=True):
            del encoded[2 * link.offset:2 * (link.offset + link.length)]
        text = encoded.decode("utf-16-le")

    text = text.strip()
    if not 1 <= len(text) <= MAX_HAN_SPAM_LENGTH:
        return False

    has_ideograph = False
    for char in text:
        if unicodedata.name(char, "").startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")):
            has_ideograph = True
        elif not (char.isdecimal() or char.isspace() or unicodedata.category(char).startswith("P")):
            return False
    return has_ideograph


@router.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer("Hi! This is ShaAntiSpamBot")


def check_sos_channel(message: types.Message):
    return message.chat.id == config.sos_channel or '@' + str(message.chat.username) == config.sos_channel


async def log_bot_name(username):
    await asyncio.sleep(1)
    logger.info(f'Бот начал свою работу: https://t.me/{username}')


async def start_polling_bot():
    logger.info("Запуск бота в режиме polling...")
    await dp.start_polling(bot)


async def on_startup(bot: Bot) -> None:
    # If you have a self-signed SSL certificate, then you will need to send a public
    # certificate to Telegram
    bot.username = (await bot.me()).username
    url = f"{config.webhook_host}/{config.webhook_path}"
    await bot.set_webhook(url, secret_token=config.webhook_secret_token)
    asyncio.create_task(post_logging_message(f'Бот начал свою работу, {url=}'))
    asyncio.create_task(log_bot_name(bot.username))


def setup_tgbot_webhook(app: web.Application):
    # Формируем URL-путь для webhook (например, /webhook/<token>/)
    path = f"/{config.webhook_path}"
    dp.startup.register(on_startup)
    webhook_requests_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=config.webhook_secret_token,
    )
    # Register webhook handler on application
    webhook_requests_handler.register(app, path=path)
    setup_application(app, dp, bot=bot, path=path)
    logger.info(f"Webhook установлен по пути: {path}")


async def post_logging_message(msg):
    logger.debug('bot.post_logging_message')
    bot_type = 'PRODUCTION' if config.production_mode else 'DEV MODE'
    full_msg = f'{bot_type} @ShaAntiSpamBot\n{msg}'
    if len(full_msg) > 4096:
        full_msg = full_msg[:4096]
    try:
        res = await bot.send_message(config.exceptions_channel, full_msg)
        # У секрентного чата id — это число. А у открытого — это строка.
        if type(config.exceptions_channel) == str:
            await bot.send_message(config.exceptions_channel, f'(Exceptions chat id = {res.chat.id})')
    except Exception as e:
        logger.exception(f'SHIT: {e}')


def post_logging_message_in_task(msg):
    try:
        asyncio.create_task(post_logging_message(msg))
    except Exception:
        pass


async def run_tg_bot_in_polling_mode():
    # Запуск polling-бота как отдельной задачи
    bot.username = (await bot.me()).username
    await bot.delete_webhook(drop_pending_updates=False)
    polling_task = asyncio.create_task(start_polling_bot())
    asyncio.create_task(post_logging_message(f'Бот начал свою работу'))
    asyncio.create_task(log_bot_name(bot.username))
    return polling_task


member_status_cache = {}


async def remove_spam(message: types.Message, bot: Bot, sender: types.User | types.Chat,
                      reasons: list[str], *, ban: bool):
    chat = message.chat
    if isinstance(sender, types.User):
        sender_label = f"Пользователь {sender.mention_html()} (ID: {sender.id})"
    else:
        sender_label = f"Канал {escape(sender.title or str(sender.id))} (ID: {sender.id})"
    report = [f"{sender_label}, чат {escape(chat.title or str(chat.id))} (ID: {chat.id}).",
              f"Причина: {', '.join(reasons)}."]

    try:
        await bot.forward_message(chat_id=config.exceptions_channel, from_chat_id=chat.id,
                                  message_id=message.message_id, disable_notification=True)
    except TelegramAPIError as error:
        logger.warning("Failed to forward message %s from %s: %s", message.message_id, chat.id, error)
        report.append(f"Не удалось переслать исходное сообщение: {escape(error.message)}")

    if ban:
        try:
            if isinstance(sender, types.Chat):
                await bot.ban_chat_sender_chat(chat_id=chat.id, sender_chat_id=sender.id)
            else:
                await bot.ban_chat_member(chat_id=chat.id, user_id=sender.id)
            report.append("Отправитель ЗАБАНЕН.")
        except TelegramAPIError as error:
            logger.error("Failed to ban sender %s in %s: %s", sender.id, chat.id, error)
            report.append(f"Не удалось забанить отправителя: {escape(error.message)}")

    try:
        await message.delete()
        report.append("Сообщение УДАЛЕНО.")
    except TelegramAPIError as error:
        logger.warning("Failed to delete message %s in %s: %s", message.message_id, chat.id, error)
        report.append(f"Не удалось удалить исходное сообщение: {escape(error.message)}")

    logger.info("Moderation in %s for sender %s: %s", chat.id, sender.id, " ".join(report[1:]))
    await post_logging_message("\n".join(report))


@router.message()
@router.channel_post()
async def group_message_handler(message: types.Message, bot: Bot):
    """
    Обрабатывает сообщения групп, супергрупп и каналов.
    """
    user = message.from_user
    chat = message.chat

    log_channel = str(config.exceptions_channel).lower()
    short_han_spam = (
        chat.type in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL)
        and str(chat.id) != log_channel
        and not (chat.username and f"@{chat.username.lower()}" == log_channel)
        and is_short_han_spam(message.text or message.caption,
                              message.entities if message.text else message.caption_entities)
    )
    sender_chat = message.sender_chat
    if sender_chat is None and user is None and chat.type == ChatType.CHANNEL:
        sender_chat = chat
    if short_han_spam and sender_chat and (user is None or chat.type != ChatType.CHANNEL):
        if sender_chat.id == chat.id and chat.type != ChatType.CHANNEL:
            return  # Анонимный администратор группы.
        ban_channel = (
            sender_chat.id != chat.id
            and not message.is_automatic_forward
            and chat.type in (ChatType.SUPERGROUP, ChatType.CHANNEL)
        )
        await remove_spam(message, bot, sender_chat, [HAN_SPAM_REASON], ban=ban_channel)
        return

    if not user:
        return

    # 1. Проверка на админа группы
    key = (chat.id, user.id)
    if key in member_status_cache:
        member_status = member_status_cache[key]
    else:
        try:
            member = await bot.get_chat_member(chat.id, user.id)
            member_status = member.status
            member_status_cache[key] = member_status
        except TelegramAPIError as e:
            logger.warning(
                f"Could not get chat member status for {user.id} in {chat.id}: {e}. Bot might lack permissions.")
            return
    if member_status in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR]:
        logger.debug(f"Ignoring message from admin {user.id} in chat {chat.id}")
        return
    logger.info(f'{member_status=} {member_status_cache=}')

    # 2. Удаление сообщений о входе/выходе
    if message.new_chat_members or message.left_chat_member:
        try:
            await message.delete()
            logger.info(f"Deleted service message (join/leave) in chat {chat.id}")
        except TelegramAPIError as e:
            logger.error(f"Failed to delete service message in {chat.id}: {e}. Bot might lack permissions.")
        return  # Завершаем обработку

    # --- Инициализация флагов и сбор текста ---
    delete_message_flag = short_han_spam
    ban_user_flag = short_han_spam
    reasons = [HAN_SPAM_REASON] if short_han_spam else []

    # 3. Проверка на кнопки (inline keyboard)
    if message.reply_markup and isinstance(message.reply_markup, types.InlineKeyboardMarkup):
        logger.debug(f"Detected inline keyboard in message {message.message_id} from {user.id}")
        delete_message_flag = True
        ban_user_flag = True
        reasons.append("сообщение с кнопками")

    # 4. Сбор всего текста из сообщения
    text_parts = []
    if message.text:
        text_parts.append(message.text)
    if message.caption:  # Текст под медиа
        text_parts.append(message.caption)

    # Добавляем информацию о пользователе
    user_info_parts = []
    if user:
        if user.first_name:
            user_info_parts.append(user.first_name)
        if user.last_name:
            user_info_parts.append(user.last_name)
        if user.username:
            # Добавляем @ для более точного поиска ссылок и простоты чтения
            user_info_parts.append(f"@{user.username}")

    # Объединяем текст сообщения и информацию о пользователе для анализа
    # Приводим к нижнему регистру для регистронезависимого поиска
    full_text_to_check = " ".join(filter(None, text_parts + user_info_parts)).lower()
    logger.debug(f"Checking text (len={len(full_text_to_check)}): {full_text_to_check[:200]}...")

    # 5. Проверка текста регулярным выражением на спам
    if SOME_TYPICAL_SPAM.search(full_text_to_check):
        logger.debug(f"Matched typical spam regex in message {message.message_id} from {user.id}")
        delete_message_flag = True
        ban_user_flag = True
        reasons.append("типичный спам")

    # 6. Проверка на ссылки на других ботов
    own_username = bot.username
    found_external_bot = False
    for match in BOT_LINK_PATTERN.finditer(full_text_to_check):
        bot_link_username = match.group(1)
        # Сравниваем без учета регистра
        if bot_link_username.lower() != own_username.lower():
            logger.debug(
                f"Found link to another bot: {bot_link_username} in message {message.message_id} from {user.id}")
            delete_message_flag = True  # Только удаление, не бан
            found_external_bot = True
            break  # Достаточно найти одну ссылку

    if found_external_bot:
        reasons.append("ссылка на другого бота")

    if delete_message_flag:
        await remove_spam(message, bot, user, reasons, ban=ban_user_flag)
