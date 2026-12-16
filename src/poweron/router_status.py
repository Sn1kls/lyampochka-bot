"""Print when the owner's routers are expected to lose power, as JSON.

    python -m poweron.router_status

`scripts/router_hook.py` calls it over ssh every few minutes inside the running bot container
(`docker compose exec`), whose memory limit it shares, so it stays light: no aiogram, no
migrations (the bot ran them on start).
"""

import asyncio
import json
import sys
from datetime import UTC, datetime

from poweron.adapters.db.repository import SqlRepository, create_engine
from poweron.config import Settings
from poweron.core.domain.models import KYIV
from poweron.core.services.router import RouterPower
from poweron.core.services.schedules import Schedules


def main() -> None:
    settings = Settings()  # values come from the environment
    if settings.admin_chat_id is None:
        sys.exit("set ADMIN_CHAT_ID: the report is about the owner's addresses")
    owner = str(settings.admin_chat_id)
    states = asyncio.run(report(settings.database_url, owner, datetime.now(UTC)))
    print(json.dumps(states, ensure_ascii=False))


async def report(database_url: str, telegram_id: str, now: datetime) -> list[dict[str, str | None]]:
    engine = create_engine(database_url)
    try:
        repository = SqlRepository(engine)
        user_id = await repository.find_user("telegram", telegram_id)
        if user_id is None:
            return []
        return [
            {
                "label": state.label,
                "on_powerbank_since": _kyiv(state.on_powerbank_since),
                "offline_from": _kyiv(state.offline_from),
                "offline_until": _kyiv(state.offline_until),
            }
            for state in await RouterPower(repository, Schedules(repository)).watched(user_id, now)
        ]
    finally:
        await engine.dispose()


def _kyiv(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(KYIV).isoformat()


if __name__ == "__main__":
    main()
