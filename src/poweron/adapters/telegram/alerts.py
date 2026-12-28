from html import escape

from aiogram import Bot

from poweron.core.domain.models import AlertKind

from . import texts
from .notifier import message_ref

MAX_DETAILS = 500
ALERT_TEXTS = {
    AlertKind.API_SCHEMA: texts.ALERT_API_SCHEMA,
    AlertKind.API_DOWN: texts.ALERT_API_DOWN,
    AlertKind.SIDE_API_DOWN: texts.ALERT_SIDE_API_DOWN,
    AlertKind.SCHEDULE_STALE: texts.ALERT_SCHEDULE_STALE,
    AlertKind.NEW_USER: texts.ALERT_NEW_USER,
    AlertKind.BACKUP_FAILED: texts.ALERT_BACKUP_FAILED,
    AlertKind.VOE_CATALOG_STALE: texts.ALERT_VOE_CATALOG_STALE,
    AlertKind.VOE_CATALOG_IMPORTED: texts.ALERT_VOE_CATALOG_IMPORTED,
    AlertKind.VOE_OUTAGES_STALE: texts.ALERT_VOE_OUTAGES_STALE,
    AlertKind.VOE_DISTRICTS_UNREADABLE: texts.ALERT_VOE_DISTRICTS_UNREADABLE,
    AlertKind.SCHEDULE_SUSPENDED: texts.ALERT_SCHEDULE_SUSPENDED,
}


class TelegramAdminAlerter:
    def __init__(self, bot: Bot, chat_id: int) -> None:
        self._bot = bot
        self._chat_id = chat_id

    async def alert(self, kind: AlertKind, details: str) -> str:
        text = ALERT_TEXTS[kind].format(details=escape(details[:MAX_DETAILS]))
        sent = await self._bot.send_message(self._chat_id, text)
        return message_ref(self._chat_id, sent.message_id)
