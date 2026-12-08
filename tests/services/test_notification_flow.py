import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.models import Address, Building, City, DaySchedule, Street
from poweron.core.ports import DeliveryTargetGone
from poweron.core.services.notifications import Notifications
from poweron.core.services.polling import Polling
from poweron.core.services.reminders import Reminders
from poweron.core.services.schedules import Schedules
from poweron.core.services.subscriptions import NoScheduleForAddress, Subscriptions
from poweron.worker.runner import repeat
from tests.services.conftest import NOW, TODAY, TOMORROW, FakeNotifier, FakeSource, day_schedule

TERNOPIL = City(id=1032, name="Тернопіль", otg_name="Тернопільська")
SADOVA = Street(id=9985, name="вул. Садова")


async def subscribe(
    repository: SqlRepository,
    chat_id: str,
    queues: Sequence[str] = ("4.1",),
    tracked: Sequence[str] | None = None,
    at: datetime = NOW - timedelta(hours=1),
) -> None:
    subscriptions = Subscriptions(repository)
    user_id = await subscriptions.register("telegram", chat_id, "telegram", chat_id, now=NOW)
    building = Building(id=int(chat_id), name="1", cherg_gpv=queues[0])
    await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, building, queues, tracked or queues, at
    )


@pytest.fixture
def source() -> FakeSource:
    return FakeSource()


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


async def cycle(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier, now=NOW
) -> None:
    await Polling(repository, source).poll(now)
    await Notifications(repository, {"telegram": notifier}).dispatch(now)


async def test_new_version_reaches_each_subscriber_exactly_once(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    await subscribe(repository, "102")
    await subscribe(repository, "103", queues=("1.2",))

    source.schedules = {
        "4.1": [day_schedule(outages={"11:00": "1"})],
        "1.2": [day_schedule(cherg_gpv="1.2")],
    }
    await cycle(repository, source, notifier)
    assert notifier.sent == []  # the first load is not an update

    source.schedules["4.1"] = [day_schedule(outages={"12:00": "1"})]
    await cycle(repository, source, notifier)
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))
    await Notifications(repository, {"telegram": notifier}).dispatch(NOW + timedelta(hours=1))

    assert sorted(address for address, _, _ in notifier.sent) == ["101", "102"]
    _, kind, payload = notifier.sent[0]
    assert kind == "schedule_updated"
    assert payload["cherg_gpv"] == "4.1"
    assert payload["label"] == "Дім"
    assert payload["address_count"] == 1
    assert [interval["start"] for interval in payload["removed"]] == ["2026-10-17T08:00:00+00:00"]


async def test_published_tomorrow_is_announced(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    await cycle(repository, source, notifier)

    source.schedules["4.1"].append(day_schedule(TOMORROW, {"09:00": "1"}))
    await cycle(repository, source, notifier)

    [(_, _, payload)] = notifier.sent
    assert payload["day"] == TOMORROW.isoformat()
    assert payload["previous"] is None


async def test_new_publication_time_alone_is_silent(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"})]}
    await cycle(repository, source, notifier)

    later = NOW + timedelta(hours=1)
    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"}, created_at=later)]}
    await cycle(repository, source, notifier, later)

    assert notifier.sent == []


async def test_returning_to_an_earlier_version_is_announced(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    for minutes, outage in enumerate(["11:00", "12:00", "11:00"]):
        source.schedules = {"4.1": [day_schedule(outages={outage: "1"})]}
        await cycle(repository, source, notifier, NOW + timedelta(minutes=minutes))

    assert len(notifier.sent) == 2


async def test_failing_source_does_not_stop_other_subqueues(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101", queues=("1.2",))
    await subscribe(repository, "102")
    source.schedules = {"4.1": [day_schedule()]}
    source.failing = {"1.2"}

    await Polling(repository, source).poll(NOW)

    assert await repository.latest_version("4.1", TODAY) is not None


async def test_failed_delivery_is_retried_later(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    await cycle(repository, source, notifier)
    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"})]}
    notifier.errors = [RuntimeError("telegram is down")]

    await cycle(repository, source, notifier)
    notifications = Notifications(repository, {"telegram": notifier})
    await notifications.dispatch(NOW + timedelta(seconds=1))
    assert notifier.sent == []

    await notifications.dispatch(NOW + timedelta(minutes=5))
    assert len(notifier.sent) == 1


async def test_blocked_target_is_deactivated(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    await cycle(repository, source, notifier)
    notifier.errors = [DeliveryTargetGone("bot was blocked")]

    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"})]}
    await cycle(repository, source, notifier)

    user_id = 1
    assert await repository.delivery_targets(user_id) == []
    assert await repository.due_messages(NOW + timedelta(days=1), 10, 5) == []


async def test_address_without_schedule_cannot_be_subscribed(repository: SqlRepository) -> None:
    subscriptions = Subscriptions(repository)
    user_id = await subscriptions.register("telegram", "101", "telegram", "101", now=NOW)
    building = Building(id=350657, name="23", cherg_gpv=None)
    queues: list[str] = []

    with pytest.raises(NoScheduleForAddress):
        await subscriptions.add(user_id, "Дім", TERNOPIL, SADOVA, building, queues, queues, NOW)


async def test_registering_twice_returns_the_same_user(repository: SqlRepository) -> None:
    subscriptions = Subscriptions(repository)
    first = await subscriptions.register("telegram", "101", "telegram", "101", now=NOW)
    assert await subscriptions.register("telegram", "101", "telegram", "101", now=NOW) == first


async def test_a_subscriber_who_joined_while_the_source_was_empty_gets_the_first_schedule(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    await cycle(repository, source, notifier)  # the source has nothing yet

    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"})]}
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    assert [(address, kind) for address, kind, _ in notifier.sent] == [("101", "schedule_updated")]


async def test_new_subscriber_to_an_abandoned_subqueue_gets_no_stale_update(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"})]}
    await cycle(repository, source, notifier)
    assert await Subscriptions(repository).remove(user_id=1, subscription_id=1)

    week_later = NOW + timedelta(days=7)
    await subscribe(repository, "102", at=week_later)
    source.schedules = {"4.1": [day_schedule(outages={"12:00": "1"})]}
    await cycle(repository, source, notifier, week_later)
    assert notifier.sent == []

    source.schedules = {"4.1": [day_schedule(outages={"13:00": "1"})]}
    await cycle(repository, source, notifier, week_later + timedelta(minutes=5))
    assert [address for address, _, _ in notifier.sent] == ["102"]


async def test_two_queue_subscription_gets_one_push_per_changed_queue(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101", queues=("2.2", "4.1"))
    source.schedules = {
        "2.2": [day_schedule(cherg_gpv="2.2", outages={"11:00": "1"})],
        "4.1": [day_schedule(outages={"11:00": "1"})],
    }
    await cycle(repository, source, notifier)

    source.schedules["2.2"] = [day_schedule(cherg_gpv="2.2", outages={"12:00": "1"})]
    source.schedules["4.1"] = [day_schedule(outages={"11:00": "1"})]
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    [(_, _, payload)] = notifier.sent
    assert payload["cherg_gpv"] == "2.2"
    assert payload["queue_count"] == 2


async def test_update_counts_all_addresses_of_the_user(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    subscriptions = Subscriptions(repository)
    user_id = await subscriptions.register("telegram", "101", "telegram", "101", now=NOW)
    building = Building(id=202, name="2", cherg_gpv="1.2")
    await subscriptions.add(
        user_id, "Дача", TERNOPIL, SADOVA, building, ["1.2"], ["1.2"], NOW - timedelta(hours=1)
    )
    source.schedules = {"4.1": [day_schedule()], "1.2": [day_schedule(cherg_gpv="1.2")]}
    await cycle(repository, source, notifier)

    source.schedules["4.1"] = [day_schedule(outages={"12:00": "1"})]
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    [(_, _, payload)] = notifier.sent
    assert payload["address_count"] == 2


async def test_identical_changes_in_two_queues_are_both_announced(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101", queues=("2.2", "4.1"))
    source.schedules = {
        "2.2": [day_schedule(cherg_gpv="2.2")],
        "4.1": [day_schedule()],
    }
    await cycle(repository, source, notifier)

    source.schedules = {
        "2.2": [day_schedule(cherg_gpv="2.2", outages={"11:00": "1"})],
        "4.1": [day_schedule(outages={"11:00": "1"})],
    }
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    assert sorted(payload["cherg_gpv"] for _, _, payload in notifier.sent) == ["2.2", "4.1"]


async def test_untracked_queue_is_polled_but_never_pushed(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101", queues=("2.2", "4.1"), tracked=("4.1",))
    source.schedules = {"2.2": [day_schedule(cherg_gpv="2.2")], "4.1": [day_schedule()]}
    await cycle(repository, source, notifier)

    source.schedules = {
        "2.2": [day_schedule(cherg_gpv="2.2", outages={"11:00": "1"})],
        "4.1": [day_schedule(outages={"12:00": "1"})],
    }
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    assert await repository.latest_version("2.2", TODAY) is not None
    assert [payload["cherg_gpv"] for _, _, payload in notifier.sent] == ["4.1"]
    assert notifier.sent[0][2]["queue_count"] == 1


async def test_poll_new_fetches_only_subqueues_without_a_stored_version(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101")
    await subscribe(repository, "102", queues=("1.2", "2.2"))
    source.schedules = {"4.1": [day_schedule()]}
    await Polling(repository, source).poll(NOW)
    fetched = []
    original = source.fetch_schedules

    async def recording_fetch(address: Address, cherg_gpv: str) -> list[DaySchedule]:
        fetched.append(cherg_gpv)
        return await original(address, cherg_gpv)

    source.fetch_schedules = recording_fetch  # type: ignore[method-assign]
    source.schedules = {"1.2": [day_schedule(cherg_gpv="1.2")]}

    await Polling(repository, source).poll_new(NOW + timedelta(seconds=10))

    assert sorted(fetched) == ["1.2", "2.2"]
    assert await repository.latest_version("1.2", TODAY) is not None


async def test_poll_new_fetches_a_dormant_subqueue_for_its_new_subscriber(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    await Polling(repository, source).poll(NOW)
    [first] = await repository.all_subscriptions()
    await repository.remove_subscription(first.user_id, first.id)
    later = NOW + timedelta(days=2)  # nobody polled 4.1 meanwhile: it had no subscribers
    await subscribe(repository, "102", at=later)
    source.requested.clear()

    await Polling(repository, source).poll_new(later + timedelta(seconds=10))

    assert source.requested == ["4.1"]
    assert await repository.polled_at("4.1") == later + timedelta(seconds=10)


async def test_poll_new_skips_a_subqueue_polled_after_its_newest_subscriber(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    await Polling(repository, source).poll(NOW)
    source.requested.clear()

    await Polling(repository, source).poll_new(NOW + timedelta(seconds=10))

    assert source.requested == []


async def test_poll_new_retries_an_empty_subqueue_only_after_a_while(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101")
    polling = Polling(repository, source)

    for seconds in (0, 10, 20, 301):
        await polling.poll_new(NOW + timedelta(seconds=seconds))

    assert source.requested == ["4.1", "4.1"]


async def test_regular_and_new_polls_never_fetch_the_same_subqueue_together(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    polling = Polling(repository, source)

    await asyncio.gather(polling.poll(NOW), polling.poll_new(NOW))

    assert len(source.requested) == 1


async def test_restart_after_a_stop_sends_nothing_twice(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}
    await Polling(repository, source).poll(NOW)
    source.schedules = {"4.1": [day_schedule(outages={"11:00": "1"})]}
    await Polling(repository, source).poll(NOW + timedelta(minutes=1))

    stop = asyncio.Event()

    class StoppingNotifier(FakeNotifier):
        async def send(self, address: str, kind: str, payload: Mapping[str, Any]) -> str:
            stop.set()  # the stop signal arrives in the middle of the dispatch
            return await super().send(address, kind, payload)

    before_stop = StoppingNotifier()
    dispatch = Notifications(repository, {"telegram": before_stop})
    await asyncio.wait_for(
        repeat(lambda: dispatch.dispatch(NOW + timedelta(minutes=2)), stop, 5), timeout=5
    )

    after_restart = FakeNotifier()
    later = NOW + timedelta(hours=1)
    await Notifications(repository, {"telegram": after_restart}).dispatch(later)

    assert len(before_stop.sent) == 1
    assert after_restart.sent == []


async def test_poll_logs_a_summary_and_an_empty_dispatch_stays_quiet(
    repository: SqlRepository,
    source: FakeSource,
    notifier: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule()]}

    with caplog.at_level("INFO"):
        await Polling(repository, source).poll(NOW)
        await Notifications(repository, {"telegram": notifier}).dispatch(NOW)

    [summary] = [record.getMessage() for record in caplog.records if record.levelname == "INFO"]
    assert summary.startswith("poll subqueues=1 changed=1 messages=0 ms=")


async def test_polling_stops_between_subqueues_when_asked(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101", queues=("4.1", "1.2"))

    await Polling(repository, source).poll(NOW, lambda: len(source.requested) >= 1)

    assert len(source.requested) == 1


async def test_poll_fetches_only_the_providers_it_is_given(
    repository: SqlRepository, source: FakeSource
) -> None:
    await subscribe(repository, "101", queues=("4.1", "loe:5.1"))

    await Polling(repository, source).poll(NOW, providers=lambda provider: provider == "loe")

    assert source.requested == ["loe:5.1"]


async def test_update_flags_a_reminder_it_made_stale(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    reminded_at = "2026-10-17T15:30:00+00:00"  # 18:30 Kyiv, 30 min after NOW
    source.schedules = {"4.1": [day_schedule(outages={"18:30": "1", "21:00": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=10))
    await Reminders(repository, Schedules(repository)).tick(NOW)

    source.schedules = {"4.1": [day_schedule(outages={"19:00": "1", "21:00": "1"})]}
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    update = notifier.sent[-1][2]
    assert update["stale_reminders"] == [reminded_at]


async def test_update_without_a_sent_reminder_flags_nothing(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule(outages={"18:30": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=10))

    source.schedules = {"4.1": [day_schedule(outages={"19:00": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=5))

    assert notifier.sent[-1][2]["stale_reminders"] == []


async def test_a_reminded_outage_that_still_happens_is_not_flagged(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule(outages={"18:30": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=10))
    await Reminders(repository, Schedules(repository)).tick(NOW)

    source.schedules = {"4.1": [day_schedule(outages={"18:30": "1", "19:00": "1"})]}
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    assert notifier.sent[-1][2]["stale_reminders"] == []


async def test_update_flags_a_reminded_outage_moved_earlier(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule(outages={"18:30": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=10))
    await Reminders(repository, Schedules(repository)).tick(NOW)

    source.schedules = {"4.1": [day_schedule(outages={"18:00": "1", "18:30": "1"})]}
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    assert notifier.sent[-1][2]["stale_reminders"] == ["2026-10-17T15:30:00+00:00"]


async def test_rewriting_an_outage_that_already_began_flags_nothing(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    source.schedules = {"4.1": [day_schedule(outages={"18:30": "1", "21:00": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=10))
    await Reminders(repository, Schedules(repository)).tick(NOW)

    source.schedules = {"4.1": [day_schedule(outages={"21:00": "1"})]}
    await cycle(repository, source, notifier, NOW + timedelta(minutes=40))

    assert notifier.sent[-1][2]["stale_reminders"] == []


async def test_exact_mode_flags_a_reminded_sure_outage_that_became_switching(
    repository: SqlRepository, source: FakeSource, notifier: FakeNotifier
) -> None:
    await subscribe(repository, "101")
    [subscription] = await repository.all_subscriptions()
    await repository.update_settings(subscription.user_id, subscription.id, {"remind_exact": True})
    source.schedules = {"4.1": [day_schedule(outages={"18:00": "10", "18:30": "1"})]}
    await cycle(repository, source, notifier, NOW - timedelta(minutes=10))
    await Reminders(repository, Schedules(repository)).tick(NOW)  # «ВИМКНУТЬ о 18:30»

    # Every start is still there, but the sure outage now begins at 18:00, not 18:30.
    source.schedules = {"4.1": [day_schedule(outages={"18:00": "1", "18:30": "10"})]}
    await cycle(repository, source, notifier, NOW + timedelta(minutes=5))

    assert notifier.sent[-1][2]["stale_reminders"] == ["2026-10-17T15:30:00+00:00"]
