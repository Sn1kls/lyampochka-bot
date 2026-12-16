import logging
from collections.abc import Mapping

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat

from poweron.core.services.catalog import Catalog
from poweron.core.services.current_outages import CurrentOutages
from poweron.core.services.feedback import Feedback
from poweron.core.services.schedules import Schedules
from poweron.core.services.status import Status
from poweron.core.services.subscriptions import Subscriptions

from . import texts
from .handlers import router
from .middleware import ignore_late_answer

logger = logging.getLogger(__name__)


def create_bot(token: str, session: BaseSession | None = None) -> Bot:
    bot = Bot(
        token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    bot.session.middleware(ignore_late_answer)
    return bot


def build_dispatcher(
    subscriptions: Subscriptions,
    catalogs: Mapping[str, Catalog],
    schedules: Schedules,
    feedback: Feedback,
    *,
    status: Status | None = None,
    admin_chat_id: int | None = None,
    outages: CurrentOutages | None = None,
    router_pilot: frozenset[int] = frozenset(),
) -> Dispatcher:
    dispatcher = Dispatcher(
        storage=MemoryStorage(),
        subscriptions=subscriptions,
        catalogs=catalogs,
        schedules=schedules,
        status=status,
        admin_chat_id=admin_chat_id,
        feedback=feedback,
        outages=outages,
        router_pilot=router_pilot,
    )
    dispatcher.include_router(router)
    dispatcher.startup.register(publish_profile)
    return dispatcher


async def publish_profile(bot: Bot, router_pilot: frozenset[int] = frozenset()) -> None:
    """The "/" command menu and the profile texts; cosmetic, so never fatal, each on its own."""
    commands = [BotCommand(command=command, description=text) for command, text in texts.COMMANDS]
    for request in (
        bot.set_my_commands(commands),
        bot.set_my_short_description(short_description=texts.ABOUT),
        bot.set_my_description(description=texts.DESCRIPTION),
        *(
            bot.set_my_commands(
                [*commands, BotCommand(command="router", description=texts.ROUTER_COMMAND)],
                scope=BotCommandScopeChat(chat_id=chat_id),
            )
            for chat_id in router_pilot
        ),
    ):
        try:
            await request
        except TelegramAPIError as error:
            logger.warning("could not publish the bot profile: %r", error)
