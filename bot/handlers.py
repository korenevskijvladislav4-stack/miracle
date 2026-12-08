import logging
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .db import Database
from .texts import Texts

log = logging.getLogger(__name__)

MEMBER_STATUSES = {"member", "administrator", "creator"}
REF_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")  # допустимый параметр deep link в Telegram
CODE_RE = re.compile(r"\S{3,32}")
CAPTION_LIMIT = 1024  # лимит подписи к фото в Telegram


async def send_text(
    message: Message,
    texts: Texts,
    language: str,
    key: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Отправляет фразу; если к ней в админке привязана картинка — вместе с ней.

    Длинный текст (больше лимита подписи) уходит отдельным сообщением после картинки.
    Картинка загружается в Telegram один раз на бота, дальше шлётся по file_id.
    """
    text = texts.get(language, key)
    image = texts.image(language, key)
    if image is None:
        await message.answer(text, reply_markup=reply_markup)
        return
    fits = len(text) <= CAPTION_LIMIT
    caption, markup = (text, reply_markup) if fits else (None, None)
    cache_key = (message.bot.id, language, key)
    sent = None
    if file_id := texts.file_ids.get(cache_key):
        try:
            sent = await message.answer_photo(file_id, caption=caption, reply_markup=markup)
        except TelegramBadRequest:  # file_id устарел — загрузим заново
            texts.file_ids.pop(cache_key, None)
    if sent is None:
        sent = await message.answer_photo(
            BufferedInputFile(image, "image.jpg"), caption=caption, reply_markup=markup
        )
        if sent.photo:
            texts.file_ids[cache_key] = sent.photo[-1].file_id
    if not fits:
        await message.answer(text, reply_markup=reply_markup)


INSTAGRAM = "instagram"


def sub_key(platform: str, key: str) -> str:
    """Ключ фразы для площадки: у Instagram свои тексты шага подписки."""
    if platform != INSTAGRAM:
        return key
    return {"sub_prompt": "ig_sub_prompt", "subscribed": "ig_subscribed",
            "btn_subscribe": "btn_ig_subscribe", "btn_check": "btn_ig_check"}.get(key, key)


def subscribe_kb(
    texts: Texts, language: str, channel_url: str, platform: str = "telegram"
) -> InlineKeyboardMarkup:
    def label(key: str) -> str:
        return texts.get(language, sub_key(platform, key))

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label("btn_subscribe"), url=channel_url)],
            [InlineKeyboardButton(text=label("btn_check"), callback_data="check")],
        ]
    )


async def is_subscribed(bot: Bot, channel_id: int | str, user_id: int) -> bool:
    member = await bot.get_chat_member(channel_id, user_id)
    return member.status in MEMBER_STATUSES or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )


def parse_ref(args: str | None) -> str | None:
    """Метка источника из ссылки t.me/bot?start=<метка>."""
    return args if args and REF_RE.fullmatch(args) else None


def parse_code(text: str | None) -> str | None:
    """Код с лендинга. Содержимое не проверяется — только то, что это похоже на код."""
    code = (text or "").strip()
    if code.startswith("/") or not CODE_RE.fullmatch(code):
        return None
    return code.upper()


def build_user_router() -> Router:
    """Роутер бота розыгрыша. Создаётся заново для каждого бота (свой Dispatcher).

    Шаги: подписка на канал -> код с лендинга -> регистрация.
    Язык (language) и площадка (platform) — настройки самого бота.
    Для Instagram подписка не проверяется: «Я подписался» сразу ведёт к шагу кода.
    """
    router = Router()
    router.message.filter(F.chat.type == "private")

    def ask_subscription(
        message: Message, texts: Texts, language: str, channel_url: str, platform: str
    ):
        return send_text(
            message, texts, language, sub_key(platform, "sub_prompt"),
            subscribe_kb(texts, language, channel_url, platform),
        )

    @router.message(CommandStart())
    async def on_start(
        message: Message,
        command: CommandObject,
        db: Database,
        texts: Texts,
        source: str,
        language: str,
        channel_url: str,
        platform: str = "telegram",
    ) -> None:
        try:
            user = message.from_user
            await db.touch_user(user.id, source, user.username, parse_ref(command.args))
            if await db.get_participant(user.id):
                # Участвует (в этом или в другом боте) — повторная регистрация не создаётся
                await send_text(message, texts, language, "already")
            elif (await db.get_user(user.id, source))["awaiting_code"]:
                await send_text(message, texts, language, sub_key(platform, "subscribed"))
            else:
                await ask_subscription(message, texts, language, channel_url, platform)
        except Exception:
            log.exception("start failed (pool %s)", source)
            await send_text(message, texts, language, "error")

    @router.callback_query(F.data == "check")
    async def on_check(
        callback: CallbackQuery,
        bot: Bot,
        db: Database,
        texts: Texts,
        source: str,
        language: str,
        channel_id: int | str,
        channel_url: str,
        platform: str = "telegram",
    ) -> None:
        user = callback.from_user
        try:
            await db.touch_user(user.id, source, user.username)
            if await db.get_participant(user.id):
                await send_text(callback.message, texts, language, "already")
            elif platform != INSTAGRAM and not await is_subscribed(bot, channel_id, user.id):
                await send_text(
                    callback.message, texts, language, "not_subscribed",
                    subscribe_kb(texts, language, channel_url, platform),
                )
            else:
                await db.set_awaiting_code(user.id, source)
                await send_text(callback.message, texts, language, sub_key(platform, "subscribed"))
        except Exception:
            log.exception("subscription check failed (pool %s)", source)
            await send_text(
                callback.message, texts, language, "error",
                subscribe_kb(texts, language, channel_url, platform),
            )
        await callback.answer()

    @router.message()
    async def on_message(
        message: Message,
        db: Database,
        texts: Texts,
        source: str,
        language: str,
        channel_url: str,
        platform: str = "telegram",
    ) -> None:
        """Любое сообщение, кроме /start: это либо код, либо повтор текущего шага."""
        try:
            user = message.from_user
            await db.touch_user(user.id, source, user.username)
            if await db.get_participant(user.id):
                await send_text(message, texts, language, "already")
                return
            row = await db.get_user(user.id, source)
            if not row["awaiting_code"]:
                await ask_subscription(message, texts, language, channel_url, platform)
                return
            code = parse_code(message.text)
            if not code:
                await send_text(message, texts, language, "code_invalid")
            elif await db.register(
                user.id, user.username, user.full_name, language, source, code, row["ref"]
            ):
                await send_text(message, texts, language, "registered")
            else:  # параллельная регистрация в другом боте успела раньше
                await send_text(message, texts, language, "already")
        except Exception:
            # При ошибке участие не создаётся: register() — последняя операция
            log.exception("message handling failed (pool %s)", source)
            await send_text(message, texts, language, "error")

    return router
