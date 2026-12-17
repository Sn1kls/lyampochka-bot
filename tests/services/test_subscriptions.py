import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.diff import data_hash
from poweron.core.domain.models import (
    Building,
    City,
    MessageKind,
    OutboxMessage,
    ScheduleVersion,
    Street,
    Subscription,
)
from poweron.core.services.subscriptions import (
    AddressAlreadyAdded,
    LastTrackedQueue,
    Subscriptions,
)
from tests.services.conftest import NOW

TERNOPIL = City(id=1032, name="Тернопіль", otg_name=None)
SADOVA = Street(id=9985, name="вул. Садова")


@pytest.fixture
def subscriptions(repository: SqlRepository) -> Subscriptions:
    return Subscriptions(repository)


async def test_of_user_and_get_are_scoped_to_the_user(subscriptions: Subscriptions) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    bob = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    home = await subscriptions.add(
        alice, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )
    await subscriptions.add(
        bob, "Робота", TERNOPIL, SADOVA, Building(2, "2", "1.2"), ["1.2"], ["1.2"], NOW
    )

    assert await subscriptions.of_user(alice) == [home]
    assert await subscriptions.get(alice, home.id) == home
    assert await subscriptions.get(bob, home.id) is None
    assert await subscriptions.get(alice, home.id + 100) is None


async def test_forget_removes_everything_of_the_user_only(
    repository: SqlRepository, subscriptions: Subscriptions
) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    bob = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    await subscriptions.add(
        alice, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )
    bobs = await subscriptions.add(
        bob, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )
    slots = {"00:00": "0"}
    version = ScheduleVersion("4.1", NOW.date(), NOW, data_hash(slots), slots, NOW)
    await repository.save_version(
        version,
        [
            OutboxMessage(alice, MessageKind.SCHEDULE_UPDATED, {}, "alice"),
            OutboxMessage(bob, MessageKind.SCHEDULE_UPDATED, {}, "bob"),
        ],
    )

    await subscriptions.forget(alice)

    assert await subscriptions.of_user(alice) == []
    assert await repository.delivery_targets(alice) == []
    assert [item.message.dedupe_key for item in await repository.due_messages(NOW, 10, 5)] == [
        "bob"
    ]
    assert await subscriptions.of_user(bob) == [bobs]
    assert len(await repository.delivery_targets(bob)) == 1


async def test_register_does_not_rebind_a_target_of_another_user(
    repository: SqlRepository, subscriptions: Subscriptions
) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "chat-1", now=NOW)
    mallory = await subscriptions.register("telegram", "2", "telegram", "chat-1", now=NOW)

    assert mallory != alice
    assert [target.address for target in await repository.delivery_targets(alice)] == ["chat-1"]
    assert await repository.delivery_targets(mallory) == []


async def test_register_reactivates_the_own_target(
    repository: SqlRepository, subscriptions: Subscriptions
) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "chat-1", now=NOW)
    (target,) = await repository.delivery_targets(alice)
    await repository.deactivate_target(target.id)

    assert await subscriptions.register("telegram", "1", "telegram", "chat-1", now=NOW) == alice
    assert len(await repository.delivery_targets(alice)) == 1


async def test_find_user_is_read_only_and_does_not_register(subscriptions: Subscriptions) -> None:
    assert await subscriptions.find_user("telegram", "1") is None
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    assert await subscriptions.find_user("telegram", "1") == alice
    assert await subscriptions.find_user("telegram", "2") is None


async def test_subscription_keeps_all_queues_with_the_tracked_ones_first(
    subscriptions: Subscriptions,
) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "96", "4.1")

    added = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, building, ["2.2", "4.1"], ["4.1"], NOW
    )

    assert added.subqueues == ("4.1", "2.2")
    assert added.tracked_subqueues == ("4.1",)
    assert await subscriptions.get(user_id, added.id) == added


async def test_tracked_queues_must_be_a_non_empty_subset(subscriptions: Subscriptions) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "96", "4.1")

    for tracked in ([], ["9.9"]):
        with pytest.raises(ValueError):
            await subscriptions.add(
                user_id, "Дім", TERNOPIL, SADOVA, building, ["4.1"], tracked, NOW
            )


async def test_the_same_address_is_not_added_twice(subscriptions: Subscriptions) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    bob = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    building = Building(1, "26", "1.1")
    home = await subscriptions.add(alice, "Дім", TERNOPIL, SADOVA, building, ["1.1"], ["1.1"], NOW)

    with pytest.raises(AddressAlreadyAdded) as refused:
        await subscriptions.add(alice, "Робота", TERNOPIL, SADOVA, building, ["1.1"], ["1.1"], NOW)

    assert refused.value.existing == home
    assert await subscriptions.of_user(alice) == [home]
    await subscriptions.add(bob, "Дім", TERNOPIL, SADOVA, building, ["1.1"], ["1.1"], NOW)
    assert len(await subscriptions.of_user(bob)) == 1


async def test_the_same_address_is_known_after_its_queue_changed(
    subscriptions: Subscriptions,
) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "26", None)
    await subscriptions.add(user_id, "Дім", TERNOPIL, SADOVA, building, ["1.1"], ["1.1"], NOW)

    with pytest.raises(AddressAlreadyAdded):
        await subscriptions.add(user_id, "Дім", TERNOPIL, SADOVA, building, ["3.2"], ["3.2"], NOW)


async def test_two_streets_of_one_name_are_different_addresses(
    subscriptions: Subscriptions,
) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "26", None)

    for street in (Street(10, "вул. Садова"), Street(17, "вул. Садова")):
        await subscriptions.add(user_id, "Дім", TERNOPIL, street, building, ["1.1"], ["1.1"], NOW)

    assert len(await subscriptions.of_user(user_id)) == 2


async def test_catalogue_ids_shared_by_two_regions_are_different_addresses(
    subscriptions: Subscriptions,
) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "26", None)

    for queue in ("1.1", "voe:1.1"):
        await subscriptions.add(user_id, "Дім", TERNOPIL, SADOVA, building, [queue], [queue], NOW)

    assert len(await subscriptions.of_user(user_id)) == 2


def settings_of(subscription: Subscription) -> tuple[bool, int, int]:
    return (
        subscription.notify_on_update,
        subscription.remind_before_off_min,
        subscription.remind_before_on_min,
    )


async def test_update_settings_changes_only_the_given_fields(subscriptions: Subscriptions) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    home = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )
    assert settings_of(home) == (True, 30, 0)

    updated = await subscriptions.update_settings(user_id, home.id, remind_before_on_min=15)
    assert updated is not None
    assert settings_of(updated) == (True, 30, 15)

    muted = await subscriptions.update_settings(user_id, home.id, notify_on_update=False)
    assert muted is not None
    assert settings_of(muted) == (False, 30, 15)


async def test_update_settings_cannot_touch_another_users_subscription(
    subscriptions: Subscriptions,
) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    bob = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    home = await subscriptions.add(
        alice, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )

    assert await subscriptions.update_settings(bob, home.id, remind_before_off_min=60) is None
    assert await subscriptions.get(alice, home.id) == home


async def test_update_settings_rejects_unsupported_minutes(subscriptions: Subscriptions) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    home = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )

    with pytest.raises(ValueError):
        await subscriptions.update_settings(
            user_id, home.id, notify_on_update=False, remind_before_off_min=45
        )
    with pytest.raises(ValueError):
        await subscriptions.update_settings(user_id, home.id, remind_before_on_min=-15)
    assert await subscriptions.get(user_id, home.id) == home


async def test_set_tracked_stops_and_resumes_one_queue(subscriptions: Subscriptions) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "96", "4.1")
    home = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, building, ["2.2", "4.1"], ["2.2", "4.1"], NOW
    )

    stopped = await subscriptions.set_tracked(user_id, home.id, "2.2", tracked=False)
    assert stopped is not None
    assert (stopped.subqueues, stopped.tracked_subqueues) == (("4.1", "2.2"), ("4.1",))

    resumed = await subscriptions.set_tracked(user_id, home.id, "2.2", tracked=True)
    assert resumed is not None
    assert resumed.tracked_subqueues == ("2.2", "4.1")


async def test_set_tracked_keeps_at_least_one_queue(subscriptions: Subscriptions) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "96", "4.1")
    home = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, building, ["2.2", "4.1"], ["4.1"], NOW
    )

    with pytest.raises(LastTrackedQueue):
        await subscriptions.set_tracked(user_id, home.id, "4.1", tracked=False)
    with pytest.raises(ValueError):
        await subscriptions.set_tracked(user_id, home.id, "9.9", tracked=True)
    assert await subscriptions.get(user_id, home.id) == home


async def test_set_tracked_cannot_touch_another_users_subscription(
    subscriptions: Subscriptions,
) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    bob = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    building = Building(1, "96", "4.1")
    home = await subscriptions.add(
        alice, "Дім", TERNOPIL, SADOVA, building, ["2.2", "4.1"], ["2.2", "4.1"], NOW
    )

    assert await subscriptions.set_tracked(bob, home.id, "2.2", tracked=False) is None
    assert await subscriptions.get(alice, home.id) == home


async def test_concurrent_untracks_still_leave_one_queue(
    subscriptions: Subscriptions, repository: SqlRepository
) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    building = Building(1, "96", "4.1")
    home = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, building, ["2.2", "4.1"], ["2.2", "4.1"], NOW
    )

    # Both callbacks read the subscription before either writes.
    first = await repository.set_queue_tracked(home.id, "2.2", False)
    second = await repository.set_queue_tracked(home.id, "4.1", False)

    assert (first, second) == (True, False)
    updated = await subscriptions.get(user_id, home.id)
    assert updated is not None and updated.tracked_subqueues == ("4.1",)


async def test_rename_changes_the_label_of_the_users_own_address(
    subscriptions: Subscriptions,
) -> None:
    alice = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    bob = await subscriptions.register("telegram", "2", "telegram", "2", now=NOW)
    home = await subscriptions.add(
        alice, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )

    renamed = await subscriptions.rename(alice, home.id, "Терник")

    assert renamed is not None
    assert renamed.label == "Терник"
    assert await subscriptions.get(alice, home.id) == renamed
    assert await subscriptions.rename(bob, home.id, "Чуже") is None
    assert await subscriptions.get(alice, home.id) == renamed


async def test_rename_rejects_a_blank_label(subscriptions: Subscriptions) -> None:
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    home = await subscriptions.add(
        user_id, "Дім", TERNOPIL, SADOVA, Building(1, "1", "4.1"), ["4.1"], ["4.1"], NOW
    )

    with pytest.raises(ValueError):
        await subscriptions.rename(user_id, home.id, "   ")
    assert await subscriptions.get(user_id, home.id) == home
