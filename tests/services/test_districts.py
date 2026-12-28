"""Volyn: a day's schedule may apply only in some districts of the oblast."""

from datetime import date, datetime, timedelta

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.models import (
    AlertKind,
    Building,
    City,
    DaySchedule,
    MessageKind,
    SlotState,
    Street,
    Subscription,
)
from poweron.core.domain.providers import (
    VOE_DISTRICTS_KEY,
    VOE_OUTAGES_MAX_AGE,
    VOE_SETTLEMENTS_KEY,
)
from poweron.core.services.alerts import Alerts
from poweron.core.services.districts import DistrictNoticesCheck
from poweron.core.services.polling import Polling
from poweron.core.services.reminders import Reminders
from poweron.core.services.schedules import Schedules
from poweron.core.services.subscriptions import Subscriptions
from tests.fakes import FakeAlerter
from tests.services.conftest import NOW, TODAY, TOMORROW, FakeSource, day_schedule
from tests.services.test_outages_age import store_snapshot
from tests.services.test_schedules import kyiv, save

QUEUE = "voe:2.1"
KIVERTSI, KOVEL, VOLODYMYR = City(1, "Ківерці", None), City(2, "Ковель", None), City(3, "В", None)
# The site spells «Володимирcький» with a Latin «c».
SETTLEMENTS = [
    [1, "Ківерці", "Луцький"],
    [2, "Ковель", "Ковельський"],
    [3, "Володимир", "Володимир\u0063ький"],
]
ONLY_KOVEL = ["Камінь-Каширський", "Ковельський"]
BY_QUEUE = City(0, "Волинська", None)
OUTAGE = {"20:00": "1", "20:30": "1"}


async def limit(
    repository: SqlRepository, districts: list[str], day: date = TODAY, at: datetime = NOW
) -> None:
    await repository.store_catalog(VOE_SETTLEMENTS_KEY, SETTLEMENTS, at)
    value = {"days": {day.isoformat(): districts}, "unreadable": []}
    await repository.store_catalog(VOE_DISTRICTS_KEY, value, at)


async def subscribe(repository: SqlRepository, city: City, queue: str = QUEUE) -> Subscription:
    subscriptions = Subscriptions(repository)
    created_at = NOW - timedelta(hours=1)
    user_id = await subscriptions.register(
        "telegram", city.name, "telegram", city.name, now=created_at
    )
    street = Street(0, "") if city is BY_QUEUE else Street(7, "Сагайдачного")
    building = Building(1, "18", queue)
    return await subscriptions.add(
        user_id, "Дім", city, street, building, [queue], [queue], created_at
    )


async def poll(repository: SqlRepository, *schedules: DaySchedule, at: datetime = NOW) -> None:
    await Polling(repository, FakeSource({QUEUE: list(schedules)})).poll(at)


async def sent(repository: SqlRepository) -> list[tuple[int, MessageKind]]:
    queued = await repository.due_messages(NOW + timedelta(days=2), 100, 5)
    return [(item.message.user_id, item.message.kind) for item in queued]


def volyn(day: date = TODAY, outages: dict[str, str] | None = None) -> DaySchedule:
    return day_schedule(day, OUTAGE if outages is None else outages, cherg_gpv=QUEUE)


async def test_only_the_listed_districts_are_reminded(repository: SqlRepository) -> None:
    await subscribe(repository, KIVERTSI)
    kovel = await subscribe(repository, KOVEL)
    await save(repository, volyn())
    await limit(repository, ONLY_KOVEL, at=kyiv(TODAY, 19, 40))

    await Reminders(repository, Schedules(repository)).tick(kyiv(TODAY, 19, 45))

    assert await sent(repository) == [(kovel.user_id, MessageKind.REMINDER_OFF)]


async def test_only_the_listed_districts_hear_of_a_changed_schedule(
    repository: SqlRepository,
) -> None:
    await subscribe(repository, KIVERTSI)
    kovel = await subscribe(repository, KOVEL)
    await limit(repository, ONLY_KOVEL)
    await poll(repository, volyn())

    await poll(repository, volyn(outages={"21:00": "1"}), at=NOW + timedelta(minutes=5))

    assert await sent(repository) == [(kovel.user_id, MessageKind.SCHEDULE_UPDATED)]


async def test_the_day_of_a_spared_address_is_all_light(repository: SqlRepository) -> None:
    subscription = await subscribe(repository, KIVERTSI)
    await save(repository, volyn())
    await limit(repository, ONLY_KOVEL)

    [view] = await Schedules(repository).day(subscription, TODAY, NOW)

    assert view.spared
    assert view.limited_to == tuple(ONLY_KOVEL)
    assert [interval.state for interval in view.intervals] == [SlotState.ON]
    assert await Schedules(repository).next_event(subscription, NOW) == []
    assert await Schedules(repository).outages(subscription, NOW) == []


async def test_a_listed_address_sees_the_plain_schedule(repository: SqlRepository) -> None:
    subscription = await subscribe(repository, KOVEL)
    await save(repository, volyn())
    await limit(repository, ONLY_KOVEL)

    [view] = await Schedules(repository).day(subscription, TODAY, NOW)

    assert (view.spared, view.limited_to) == (False, ())
    assert await Schedules(repository).outages(subscription, NOW) == [
        (kyiv(TODAY, 20), kyiv(TODAY, 21))
    ]


async def test_a_district_the_site_spells_with_a_latin_letter_is_listed(
    repository: SqlRepository,
) -> None:
    subscription = await subscribe(repository, VOLODYMYR)
    await save(repository, volyn())
    await limit(repository, ["Володимирський"])

    [view] = await Schedules(repository).day(subscription, TODAY, NOW)

    assert not view.spared


async def test_a_queue_without_an_address_keeps_the_schedule_and_names_the_districts(
    repository: SqlRepository,
) -> None:
    subscription = await subscribe(repository, BY_QUEUE)
    await save(repository, volyn())
    await limit(repository, ONLY_KOVEL)

    [view] = await Schedules(repository).day(subscription, TODAY, NOW)
    await limit(repository, ONLY_KOVEL, at=kyiv(TODAY, 19, 40))
    await Reminders(repository, Schedules(repository)).tick(kyiv(TODAY, 19, 45))

    assert (view.spared, view.limited_to) == (False, tuple(ONLY_KOVEL))
    assert await sent(repository) == [(subscription.user_id, MessageKind.REMINDER_OFF)]


async def test_the_limits_of_one_day_say_nothing_of_the_next(repository: SqlRepository) -> None:
    subscription = await subscribe(repository, KIVERTSI)
    await save(repository, volyn())
    await save(repository, volyn(TOMORROW))
    await limit(repository, ONLY_KOVEL)

    [(_, event)] = await Schedules(repository).next_event(subscription, NOW)

    assert (event.power_on, event.earliest) == (False, kyiv(TOMORROW, 20))


async def test_an_old_notice_is_not_trusted(repository: SqlRepository) -> None:
    subscription = await subscribe(repository, KIVERTSI)
    await save(repository, volyn())
    await limit(repository, ONLY_KOVEL, at=NOW - VOE_OUTAGES_MAX_AGE - timedelta(seconds=1))

    [view] = await Schedules(repository).day(subscription, TODAY, NOW)

    assert (view.spared, view.limited_to) == (False, ())


async def test_other_regions_do_not_care(repository: SqlRepository) -> None:
    subscription = await subscribe(repository, KIVERTSI, "loe:2.1")
    await save(repository, day_schedule(TODAY, OUTAGE, cherg_gpv="loe:2.1"))
    await limit(repository, ONLY_KOVEL)

    [view] = await Schedules(repository).day(subscription, TODAY, NOW)

    assert (view.spared, view.limited_to) == (False, ())


NOON = kyiv(TODAY, 12)


async def store_unreadable(repository: SqlRepository, *texts: str, at: datetime = NOON) -> None:
    value = {"days": {}, "unreadable": list(texts)}
    await repository.store_catalog(VOE_DISTRICTS_KEY, value, at)


@pytest.fixture
def alerter() -> FakeAlerter:
    return FakeAlerter()


async def test_the_admin_hears_once_of_a_notice_we_cannot_read(
    repository: SqlRepository, alerter: FakeAlerter
) -> None:
    check = DistrictNoticesCheck(repository, Alerts(alerter))
    await store_unreadable(repository, "у всіх районах")

    await check.check(NOON)
    await check.check(NOON + timedelta(minutes=5))
    await store_unreadable(repository, "крім Луцького району")
    await check.check(NOON + timedelta(minutes=10))

    assert alerter.alerts == [
        (AlertKind.VOE_DISTRICTS_UNREADABLE, "у всіх районах"),
        (AlertKind.VOE_DISTRICTS_UNREADABLE, "крім Луцького району"),
    ]


async def test_the_admin_hears_once_that_the_page_is_not_read_any_more(
    repository: SqlRepository, alerter: FakeAlerter
) -> None:
    check = DistrictNoticesCheck(repository, Alerts(alerter))
    await limit(repository, ONLY_KOVEL, at=NOON)

    async def outages_come(minutes: int) -> None:
        at = NOON + timedelta(minutes=minutes)
        await store_snapshot(repository, at)
        await check.check(at)

    await outages_come(60)
    assert alerter.alerts == []

    await outages_come(61)
    await outages_come(66)
    assert alerter.alerts == [
        (AlertKind.VOE_DISTRICTS_UNREADABLE, "not read since 17.10 12:00"),
    ]


async def test_the_admin_hears_that_the_page_was_never_read(
    repository: SqlRepository, alerter: FakeAlerter
) -> None:
    check = DistrictNoticesCheck(repository, Alerts(alerter))
    await check.check(NOON)  # nothing from the Mac yet
    assert alerter.alerts == []

    await store_snapshot(repository, NOON)
    await check.check(NOON)
    await check.check(NOON + timedelta(minutes=5))

    assert alerter.alerts == [(AlertKind.VOE_DISTRICTS_UNREADABLE, "never read")]


async def test_a_sleeping_mac_is_reported_by_the_outages_alone(
    repository: SqlRepository, alerter: FakeAlerter
) -> None:
    await limit(repository, ONLY_KOVEL, at=NOON)
    await store_snapshot(repository, NOON)

    await DistrictNoticesCheck(repository, Alerts(alerter)).check(NOON + timedelta(hours=5))

    assert alerter.alerts == []


async def test_an_undelivered_alert_is_tried_again(repository: SqlRepository) -> None:
    alerter = FakeAlerter(error=RuntimeError("telegram is down"))
    check = DistrictNoticesCheck(repository, Alerts(alerter))
    await store_unreadable(repository, "у всіх районах")

    await check.check(NOON)
    alerter.error = None
    await check.check(NOON + timedelta(minutes=5))

    assert alerter.alerts == [(AlertKind.VOE_DISTRICTS_UNREADABLE, "у всіх районах")]
