import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, TelegramMethod
from aiogram.types import CallbackQuery, Message, TelegramObject

from . import texts

logger = logging.getLogger(__name__)

QUERY_TOO_OLD = "query is too old"


class KnownUser(BaseMiddleware):
    """Passes the internal id of a registered sender to handlers as `user_id`.

    Registration happens only on /start; everyone else is asked to press it first.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from_user = data.get("event_from_user")
        user_id = None
        if from_user is not None:
            user_id = await data["subscriptions"].find_user("telegram", str(from_user.id))
        if user_id is not None:
            data["user_id"] = user_id
        elif not _is_start_command(event):
            if isinstance(event, CallbackQuery):
                await alert(event, texts.START_FIRST)
            elif isinstance(event, Message):
                await event.answer(texts.START_FIRST)
            return None
        return await handler(event, data)


def _is_start_command(event: TelegramObject) -> bool:
    if not isinstance(event, Message) or not event.text:
        return False
    return event.text.split()[0].partition("@")[0] == "/start"


async def ignore_late_answer(
    make_request: NextRequestMiddlewareType[Any], bot: Bot, method: TelegramMethod[Any]
) -> Any:
    """Telegram takes the answer to a button press only for a short while. A press that waited
    out a deploy is past it, but the rest of its handler must still run. Returns False then."""
    try:
        return await make_request(bot, method)
    except TelegramBadRequest as error:
        if not isinstance(method, AnswerCallbackQuery) or QUERY_TOO_OLD not in error.message:
            raise
        logger.info("a button press was answered too late")
        return False


async def alert(callback: CallbackQuery, text: str) -> None:
    """A popup, or a message when the press is too old for one."""
    shown = await callback.answer(text, show_alert=True)
    if not shown and callback.message is not None:
        await callback.message.answer(text)
