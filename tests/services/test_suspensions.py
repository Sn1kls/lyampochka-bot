"""Emergency shutdowns: the operator says the schedule of a day does not apply."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.models import Building, City, DaySchedule, Street, Subscription
from poweron.core.domain.schedule import SUSPENDED_DAY
from poweron.core.services.notifications import Notifications
from poweron.core.services.polling import Polling
from poweron.core.services.reminders import Reminders
from poweron.core.services.schedules import Schedules
from poweron.core.services.subscriptions import Subscriptions
from tests.services.conftest import NOW, TODAY, TOMORROW, FakeNotifier, FakeSource, day_schedule
from tests.services.test_schedules import kyiv

QUEUE = "dnem:17.1"
OTHER_QUEUE = "cek:1.2"


def applies(day: date = TODAY, queue: str = QUEUE, at: str = "20:00") -> DaySchedule:
    return day_schedule(day, {at: "1"}, cherg_gpv=queue)


def suspended(day: date = TODAY, queue: str = QUEUE) -> DaySchedule:
    return DaySchedule(queue, day, NOW, SUSPENDED_DAY)


@dataclass
class World:
    repository: SqlRepository
    source: FakeSource = field(default_factory=FakeSource)
    notifier: FakeNotifier = field(default_factory=FakeNotifier)

    async def subscribe(self, *queues: str) -> Subscription:
        created_at = NOW - timedelta(hours=1)
        subscriptions = Subscriptions(self.repository)
        user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=created_at)
        city, street, building = (
            City(8, "Дніпро", None),
            Street(1, "Садова"),
            Building(1, "1", None),
        )
        return await subscriptions.add(
            user_id, "Дім", city, street, building, list(queues), list(queues), created_at
        )

    async def poll(self, now: datetime, *schedules: DaySchedule) -> list[str]:
        """Returns the kinds this poll sent."""
        self.source.schedules = {}
        for schedule in schedules:
            self.source.schedules.setdefault(schedule.cherg_gpv, []).append(schedule)
        await Polling(self.repository, self.source).poll(now)
        return await self._sent(now)

    async def remind(self, now: datetime) -> list[str]:
        await Reminders(self.repository, Schedules(self.repository)).tick(now)
        return await self._sent(now)

    async def _sent(self, now: datetime) -> list[str]:
        before = len(self.notifier.sent)
        await Notifications(self.repository, {"telegram": self.notifier}).dispatch(now)
        return [kind for _, kind, _ in self.notifier.sent[before:]]


@pytest.fixture
def world(repository: SqlRepository) -> World:
    return World(repository)


def later(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


async def test_one_push_when_it_starts_and_one_when_the_schedule_is_back(world: World) -> None:
    subscription = await world.subscribe(QUEUE)
    assert await world.poll(NOW, applies()) == []

    assert await world.poll(later(5), suspended()) == ["schedule_suspended"]
    assert world.notifier.sent[0][2] == {
        "cherg_gpv": QUEUE,
        "day": TODAY.isoformat(),
        "subscription_id": subscription.id,
        "label": "Дім",
        "queue_count": 1,
        "address_count": 1,
    }
    assert await world.poll(later(10), suspended()) == []

    assert await world.poll(later(15), applies()) == ["schedule_updated"]
    payload = world.notifier.sent[1][2]
    assert payload["resumed"] is True
    assert payload["previous"] is None
    assert len(payload["current"]) == 1
    assert await world.poll(later(20), applies()) == []


async def test_a_second_suspension_the_same_day_is_news_again(world: World) -> None:
    await world.subscribe(QUEUE)
    await world.poll(NOW, applies())
    await world.poll(later(5), suspended())
    await world.poll(later(10), applies())

    assert await world.poll(later(15), suspended()) == ["schedule_suspended"]


async def test_the_next_day_of_the_same_shutdowns_is_not_news(world: World) -> None:
    """Otherwise everyone would get a push just after midnight."""
    await world.subscribe(QUEUE)
    await world.poll(NOW, applies())
    await world.poll(later(5), suspended())

    assert await world.poll(kyiv(TOMORROW, 0, 5), suspended(TOMORROW)) == []
    assert await world.poll(kyiv(TOMORROW, 9), applies(TOMORROW)) == ["schedule_updated"]


async def test_the_first_load_is_silent(world: World) -> None:
    await world.subscribe(QUEUE)

    assert await world.poll(NOW, suspended()) == []
    assert await world.remind(kyiv(TODAY, 19, 40)) == []


async def test_each_queue_speaks_for_itself(world: World) -> None:
    await world.subscribe(QUEUE, OTHER_QUEUE)
    await world.poll(NOW, applies(), applies(queue=OTHER_QUEUE))

    assert await world.poll(later(5), suspended(), applies(queue=OTHER_QUEUE)) == [
        "schedule_suspended"
    ]
    assert await world.remind(kyiv(TODAY, 19, 40)) == ["reminder_off"]
    assert world.notifier.sent[-1][2]["cherg_gpv"] == OTHER_QUEUE


async def test_reminders_stop_until_the_schedule_is_back(world: World) -> None:
    await world.subscribe(QUEUE)
    await world.poll(NOW, applies())
    await world.poll(later(5), suspended())
    assert await world.remind(kyiv(TODAY, 19, 35)) == []

    await world.poll(kyiv(TODAY, 19, 40), applies())
    assert await world.remind(kyiv(TODAY, 19, 41)) == ["reminder_off"]


async def test_a_published_tomorrow_is_reminded_of_before_midnight(world: World) -> None:
    await world.subscribe(QUEUE)
    await world.poll(NOW, suspended(), applies(TOMORROW, at="00:00"))

    assert await world.remind(kyiv(TODAY, 23, 45)) == ["reminder_off"]


async def test_a_suspended_tomorrow_is_not_reminded_of(world: World) -> None:
    await world.subscribe(QUEUE)
    await world.poll(NOW, applies(), applies(TOMORROW, at="00:00"))
    assert await world.poll(later(5), applies(), suspended(TOMORROW)) == ["schedule_suspended"]

    assert await world.remind(kyiv(TODAY, 23, 45)) == []


async def test_the_router_knows_of_no_outage(world: World) -> None:
    subscription = await world.subscribe(QUEUE)
    await world.poll(NOW, applies())
    await world.poll(later(5), suspended())

    assert await Schedules(world.repository).outages(subscription, later(6)) == []


async def test_the_day_says_it_is_suspended(world: World) -> None:
    subscription = await world.subscribe(QUEUE)
    await world.poll(NOW, suspended(), applies(TOMORROW))
    schedules = Schedules(world.repository)

    [today] = await schedules.day(subscription, TODAY, NOW)
    [tomorrow] = await schedules.day(subscription, TOMORROW, NOW)

    assert (today.suspended, tomorrow.suspended) == (True, False)


@pytest.mark.parametrize("remind_min", [15, 0])
async def test_reminders_alone_are_enough_to_hear_why_they_stop_and_that_they_are_back(
    world: World, remind_min: int
) -> None:
    subscription = await world.subscribe(QUEUE)
    await Subscriptions(world.repository).update_settings(
        subscription.user_id,
        subscription.id,
        notify_on_update=False,
        remind_before_off_min=remind_min,
    )
    await world.poll(NOW, applies())

    started = await world.poll(later(5), suspended())
    ended = await world.poll(later(10), applies())
    plain_update = await world.poll(later(15), applies(at="21:00"))

    assert started == (["schedule_suspended"] if remind_min else [])
    assert ended == (["schedule_updated"] if remind_min else [])
    assert plain_update == []  # they turned these off


async def test_a_cancelled_tomorrow_is_news_even_while_today_is_suspended(world: World) -> None:
    await world.subscribe(QUEUE)
    await world.poll(NOW, applies(), applies(TOMORROW))
    await world.poll(later(5), suspended(), applies(TOMORROW))

    assert await world.poll(later(10), suspended(), suspended(TOMORROW)) == ["schedule_suspended"]
    assert await world.poll(kyiv(TOMORROW, 0, 5), suspended(TOMORROW)) == []


async def test_a_tomorrow_that_never_had_a_schedule_goes_on_with_the_shutdowns(
    world: World,
) -> None:
    """YASNO suspends today and tomorrow at once, so midnight brings a new suspended tomorrow."""
    await world.subscribe(QUEUE)
    await world.poll(NOW, applies(), applies(TOMORROW))
    await world.poll(later(5), suspended(), suspended(TOMORROW))
    day_after = TOMORROW + timedelta(days=1)

    midnight = kyiv(TOMORROW, 0, 5)
    assert await world.poll(midnight, suspended(TOMORROW), suspended(day_after)) == []
    back = await world.poll(kyiv(TOMORROW, 20), suspended(TOMORROW), applies(day_after))
    assert back == ["schedule_updated"]
