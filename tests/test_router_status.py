import json

from poweron.adapters.db.repository import SqlRepository
from poweron.core.services.subscriptions import Subscriptions
from poweron.router_status import report, to_json
from tests.services.conftest import TODAY, day_schedule, subscribe
from tests.services.test_reminders import OUTAGE_AT_20, save
from tests.services.test_schedules import kyiv


async def test_reports_the_owners_watched_addresses_in_kyiv_time(
    repository: SqlRepository, database_url: str
) -> None:
    user_id = await subscribe(repository, "101")
    await subscribe(repository, "202")
    [subscription] = await repository.user_subscriptions(user_id)
    await save(repository, day_schedule(outages=OUTAGE_AT_20))
    now = kyiv(TODAY, 19, 45)

    assert await report(database_url, "101", now) == []

    subscriptions = Subscriptions(repository)
    await subscriptions.watch_router(user_id, subscription.id, enabled=True)
    assert json.loads(to_json(await report(database_url, "101", now))) == [
        {
            "label": "Дім",
            "on_powerbank_since": None,
            "offline_from": "2026-10-17T20:00:00+03:00",
            "offline_until": "2026-10-17T20:30:00+03:00",
        }
    ]

    await subscriptions.set_powerbank(user_id, subscription.id, now)
    assert json.loads(to_json(await report(database_url, "101", now))) == [
        {
            "label": "Дім",
            "on_powerbank_since": "2026-10-17T19:45:00+03:00",
            "offline_from": "2026-10-17T23:45:00+03:00",
            "offline_until": None,
        }
    ]


async def test_an_unknown_owner_has_no_addresses(
    repository: SqlRepository, database_url: str
) -> None:
    assert await report(database_url, "404", kyiv(TODAY, 12)) == []
