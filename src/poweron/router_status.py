"""Print when the owner's routers are expected to lose power, as JSON.

    python -m poweron.router_status

`scripts/router_hook.py` calls it over ssh every few minutes inside the running bot container
(`docker compose exec`), whose memory limit it shares, so it stays light: no aiogram, no
migrations (the bot ran them on start).
"""

import asyncio
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime

from poweron.adapters.db.repository import SqlRepository, create_engine
from poweron.config import Settings
from poweron.core.domain.models import KYIV
from poweron.core.services.router import RouterPower, RouterState
from poweron.core.services.schedules import Schedules


def main() -> None:
    settings = Settings()  # values come from the environment
    if settings.admin_chat_id is None:
        sys.exit("set ADMIN_CHAT_ID: the report is about the owner's addresses")
    owner = str(settings.admin_chat_id)
    states = asyncio.run(report(settings.database_url, owner, datetime.now(UTC)))
    print(to_json(states))


async def report(database_url: str, telegram_id: str, now: datetime) -> list[RouterState]:
    engine = create_engine(database_url)
    try:
        repository = SqlRepository(engine)
        user_id = await repository.find_user("telegram", telegram_id)
        if user_id is None:
            return []
        return await RouterPower(repository, Schedules(repository)).watched(user_id, now)
    finally:
        await engine.dispose()


def to_json(states: list[RouterState]) -> str:
    """Times go out as Kyiv time, so the hook can show them as they are."""
    return json.dumps(
        [asdict(state) for state in states],
        ensure_ascii=False,
        default=lambda moment: moment.astimezone(KYIV).isoformat(),
    )


if __name__ == "__main__":
    main()
