from datetime import datetime, timedelta

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.models import Building, MessageKind, OutboxMessage, Subscription
from poweron.core.services.reminders import Reminders
from poweron.core.services.router import RouterPower
from poweron.core.services.schedules import Schedules
from poweron.core.services.subscriptions import Subscriptions
from tests.services.conftest import NOW, TODAY, TOMORROW, day_schedule, subscribe
from tests.services.test_reminders import OUTAGE_AT_20, SADOVA, TERNOPIL, save
from tests.services.test_schedules import kyiv

ROUTER_KINDS = {
    MessageKind.ROUTER_TO_POWERBANK,
    MessageKind.ROUTER_TO_MAINS,
    MessageKind.ROUTER_POWERBANK_LOW,
}


@pytest.fixture
def subscriptions(repository: SqlRepository) -> Subscriptions:
    return Subscriptions(repository)


@pytest.fixture
def router_power(repository: SqlRepository) -> RouterPower:
    return RouterPower(repository, Schedules(repository))


@pytest.fixture
def reminders(repository: SqlRepository) -> Reminders:
    return Reminders(repository, Schedules(repository))


@pytest.fixture
async def subscription(repository: SqlRepository, subscriptions: Subscriptions) -> Subscription:
    """A watched address whose router runs from the mains."""
    user_id = await subscribe(repository, "1")
    [added] = await repository.user_subscriptions(user_id)
    watched = await subscriptions.watch_router(user_id, added.id, enabled=True)
    assert watched is not None
    return watched


async def router_messages(repository: SqlRepository) -> list[OutboxMessage]:
    """Only the router's: the usual reminder of the same outage is queued next to them."""
    queued = await repository.due_messages(NOW + timedelta(days=2), 100, 5)
    return [item.message for item in queued if item.message.kind in ROUTER_KINDS]


async def switch(
    subscriptions: Subscriptions, subscription: Subscription, since: datetime | None
) -> Subscription:
    switched = await subscriptions.set_powerbank(subscription.user_id, subscription.id, since)
    assert switched is not None
    return switched


async def test_router_is_reminded_ten_and_five_minutes_before_an_outage(
    repository: SqlRepository, reminders: Reminders, subscription: Subscription
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))

    await reminders.tick(kyiv(TODAY, 19, 49))
    assert await router_messages(repository) == []

    for minute in range(50, 60):
        await reminders.tick(kyiv(TODAY, 19, minute))
    await reminders.tick(kyiv(TODAY, 20))

    messages = await router_messages(repository)
    assert [message.kind for message in messages] == [MessageKind.ROUTER_TO_POWERBANK] * 2
    assert [message.payload for message in messages] == [
        {
            "subscription_id": subscription.id,
            "label": "Дім",
            "address_count": 1,
            "minutes": minutes,
            "at": kyiv(TODAY, 20).isoformat(),
        }
        for minutes in (10, 5)
    ]


async def test_an_outage_that_appears_late_is_reminded_once(
    repository: SqlRepository, reminders: Reminders, subscription: Subscription
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))

    await reminders.tick(kyiv(TODAY, 19, 57))
    await reminders.tick(kyiv(TODAY, 19, 58))

    [message] = await router_messages(repository)
    assert message.payload["minutes"] == 3


async def test_router_reminder_ignores_exact_mode_and_the_usual_reminder_setting(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    """A possible outage cuts the router off as well as a sure one."""
    await subscriptions.update_settings(
        subscription.user_id, subscription.id, remind_before_off_min=0, remind_exact=True
    )
    await save(repository, day_schedule(outages={"20:00": "10"}))

    await reminders.tick(kyiv(TODAY, 19, 50))

    assert len(await router_messages(repository)) == 1


async def test_unwatched_address_gets_no_router_reminders(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))
    await subscriptions.watch_router(subscription.user_id, subscription.id, enabled=False)

    await reminders.tick(kyiv(TODAY, 19, 50))

    assert await router_messages(repository) == []


async def test_router_on_powerbank_is_reminded_only_of_the_return_of_power(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))
    await switch(subscriptions, subscription, kyiv(TODAY, 19))

    for minute in range(50, 60):
        await reminders.tick(kyiv(TODAY, 19, minute))
    await reminders.tick(kyiv(TODAY, 20, 24))
    assert await router_messages(repository) == []

    for minute in range(25, 31):
        await reminders.tick(kyiv(TODAY, 20, minute))

    [message] = await router_messages(repository)
    assert message.kind is MessageKind.ROUTER_TO_MAINS
    assert message.payload["at"] == kyiv(TODAY, 20, 30).isoformat()


async def test_a_forgotten_powerbank_does_not_silence_the_next_outage(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    """It is empty by then, so the router needs it charged and switched again."""
    await save(repository, day_schedule(outages=OUTAGE_AT_20))
    await switch(subscriptions, subscription, kyiv(TODAY, 9))

    await reminders.tick(kyiv(TODAY, 19, 50))

    [message] = await router_messages(repository)
    assert message.kind is MessageKind.ROUTER_TO_POWERBANK

    again = await switch(subscriptions, subscription, kyiv(TODAY, 19, 51))
    assert again.on_powerbank_since == kyiv(TODAY, 19, 51)


async def test_an_outage_longer_than_the_powerbank_still_ends_with_a_reminder(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    hours = {f"{hour:02d}:{minute}": "1" for hour in range(12, 18) for minute in ("00", "30")}
    await save(repository, day_schedule(outages=hours))
    await switch(subscriptions, subscription, kyiv(TODAY, 11, 55))

    await reminders.tick(kyiv(TODAY, 17, 55))

    [message] = await router_messages(repository)
    assert message.kind is MessageKind.ROUTER_TO_MAINS


async def test_a_possible_outage_also_ends_with_a_reminder(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await save(repository, day_schedule(outages={"20:00": "10"}))
    await switch(subscriptions, subscription, kyiv(TODAY, 19, 50))

    await reminders.tick(kyiv(TODAY, 20, 25))

    [message] = await router_messages(repository)
    assert message.kind is MessageKind.ROUTER_TO_MAINS


async def test_a_powerbank_about_to_run_out_is_told_once(
    repository: SqlRepository,
    reminders: Reminders,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    """Whatever the schedule says: a cancelled outage or a forgotten button ends here too."""
    await save(repository, day_schedule())
    await switch(subscriptions, subscription, kyiv(TODAY, 9))

    await reminders.tick(kyiv(TODAY, 12, 49))
    assert await router_messages(repository) == []

    for minute in range(50, 60):
        await reminders.tick(kyiv(TODAY, 12, minute))
    await reminders.tick(kyiv(TODAY, 13))

    [message] = await router_messages(repository)
    assert message.kind is MessageKind.ROUTER_POWERBANK_LOW
    assert message.payload["at"] == kyiv(TODAY, 13).isoformat()


async def test_an_empty_powerbank_does_not_hide_the_next_outage(
    repository: SqlRepository,
    router_power: RouterPower,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))
    await switch(subscriptions, subscription, kyiv(TODAY, 9))

    states = await router_power.watched(subscription.user_id, kyiv(TODAY, 14))

    assert [(state.on_powerbank_since, state.offline_from) for state in states] == [
        (kyiv(TODAY, 9), kyiv(TODAY, 13)),
        (None, kyiv(TODAY, 20)),
    ]


async def test_power_is_not_promised_for_a_time_the_schedule_does_not_know(
    repository: SqlRepository, router_power: RouterPower, subscription: Subscription
) -> None:
    await save(
        repository, day_schedule(outages={"18:00": "1", "18:30": "?", "19:00": "?", "21:00": "1"})
    )

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 17))

    assert (state.offline_from, state.offline_until) == (kyiv(TODAY, 18), kyiv(TODAY, 19, 30))


@pytest.fixture
async def two_queues(repository: SqlRepository, subscriptions: Subscriptions) -> Subscription:
    """Queue 2.2 is off 20:00–21:00, 4.1 is off 20:00–22:00."""
    user_id = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    building = Building(2, "2", "4.1")
    queues = ["2.2", "4.1"]
    added = await subscriptions.add(user_id, "Дім", TERNOPIL, SADOVA, building, queues, queues, NOW)
    watched = await subscriptions.watch_router(user_id, added.id, enabled=True)
    assert watched is not None
    hour = {"20:00": "1", "20:30": "1"}
    await save(repository, day_schedule(cherg_gpv="2.2", outages=hour))
    two_hours = hour | {"21:00": "1", "21:30": "1"}
    await save(repository, day_schedule(cherg_gpv="4.1", outages=two_hours))
    return watched


async def test_two_queues_going_off_together_are_one_router_reminder(
    repository: SqlRepository, reminders: Reminders, two_queues: Subscription
) -> None:
    await reminders.tick(kyiv(TODAY, 19, 50))

    assert len(await router_messages(repository)) == 1


async def test_power_is_back_only_when_every_queue_has_it(
    repository: SqlRepository,
    reminders: Reminders,
    router_power: RouterPower,
    subscriptions: Subscriptions,
    two_queues: Subscription,
) -> None:
    [state] = await router_power.watched(two_queues.user_id, kyiv(TODAY, 19))
    assert (state.offline_from, state.offline_until) == (kyiv(TODAY, 20), kyiv(TODAY, 22))

    await switch(subscriptions, two_queues, kyiv(TODAY, 19, 50))
    await reminders.tick(kyiv(TODAY, 20, 55))
    assert await router_messages(repository) == []

    await reminders.tick(kyiv(TODAY, 21, 55))
    [message] = await router_messages(repository)
    assert message.payload["at"] == kyiv(TODAY, 22).isoformat()


async def test_the_end_is_unknown_while_tomorrow_is_not_published(
    repository: SqlRepository,
    reminders: Reminders,
    router_power: RouterPower,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await save(repository, day_schedule(outages={"23:30": "1"}))

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 22))
    assert (state.offline_from, state.offline_until) == (kyiv(TODAY, 23, 30), None)

    await switch(subscriptions, subscription, kyiv(TODAY, 23))
    await reminders.tick(kyiv(TODAY, 23, 56))
    assert await router_messages(repository) == []


async def test_router_on_mains_goes_offline_with_the_next_outage(
    repository: SqlRepository, router_power: RouterPower, subscription: Subscription
) -> None:
    await save(
        repository,
        day_schedule(outages={"08:00": "1", "20:00": "10", "20:30": "1", "21:00": "10"}),
    )

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 12))

    assert state.label == "Дім"
    assert state.on_powerbank_since is None
    assert (state.offline_from, state.offline_until) == (kyiv(TODAY, 20), kyiv(TODAY, 21, 30))


async def test_an_outage_already_going_on_counts(
    repository: SqlRepository, router_power: RouterPower, subscription: Subscription
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 20, 10))

    assert (state.offline_from, state.offline_until) == (kyiv(TODAY, 20), kyiv(TODAY, 20, 30))


async def test_an_outage_over_midnight_is_one_window(
    repository: SqlRepository, router_power: RouterPower, subscription: Subscription
) -> None:
    await save(repository, day_schedule(outages={"23:30": "1"}))
    await save(repository, day_schedule(day=TOMORROW, outages={"00:00": "1"}))

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 12))

    assert (state.offline_from, state.offline_until) == (
        kyiv(TODAY, 23, 30),
        kyiv(TOMORROW, 0, 30),
    )


async def test_no_outage_ahead_means_no_offline_time(
    repository: SqlRepository, router_power: RouterPower, subscription: Subscription
) -> None:
    await save(repository, day_schedule())

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 12))

    assert (state.offline_from, state.offline_until) == (None, None)


async def test_powerbank_lasts_four_hours_whatever_the_schedule_says(
    repository: SqlRepository,
    router_power: RouterPower,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await save(repository, day_schedule(outages=OUTAGE_AT_20))
    await switch(subscriptions, subscription, kyiv(TODAY, 18))

    [state] = await router_power.watched(subscription.user_id, kyiv(TODAY, 18, 5))

    assert state.on_powerbank_since == kyiv(TODAY, 18)
    assert (state.offline_from, state.offline_until) == (kyiv(TODAY, 22), None)


async def test_a_repeated_press_keeps_the_time_of_the_first(
    subscriptions: Subscriptions, subscription: Subscription
) -> None:
    await switch(subscriptions, subscription, kyiv(TODAY, 18))
    again = await switch(subscriptions, subscription, kyiv(TODAY, 18, 5))
    assert again.on_powerbank_since == kyiv(TODAY, 18)

    back = await switch(subscriptions, subscription, None)
    assert back.on_powerbank_since is None


async def test_unwatching_forgets_the_powerbank_and_an_old_button_does_not_bring_it_back(
    repository: SqlRepository,
    router_power: RouterPower,
    subscriptions: Subscriptions,
    subscription: Subscription,
) -> None:
    await switch(subscriptions, subscription, kyiv(TODAY, 18))
    await subscriptions.watch_router(subscription.user_id, subscription.id, enabled=False)
    pressed = await switch(subscriptions, subscription, kyiv(TODAY, 19))

    assert pressed.on_powerbank_since is None
    assert await router_power.watched(subscription.user_id, kyiv(TODAY, 19)) == []


async def test_another_users_router_cannot_be_changed(
    subscriptions: Subscriptions, subscription: Subscription
) -> None:
    stranger = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)

    assert await subscriptions.watch_router(stranger, subscription.id, enabled=False) is None
    assert await subscriptions.set_powerbank(stranger, subscription.id, NOW) is None
    assert await subscriptions.get(subscription.user_id, subscription.id) == subscription
