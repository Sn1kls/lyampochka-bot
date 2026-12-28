from dataclasses import replace
from datetime import timedelta

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.models import AlertKind, MessageKind, Subscription
from poweron.core.domain.providers import HOE, LOE, TOE, VOE
from poweron.core.ports import SourceUnavailable
from poweron.core.services.alerts import Alerts
from poweron.core.services.outage_pushes import OutagePushes
from poweron.core.services.subscriptions import Subscriptions
from tests.fakes import FakeAlerter
from tests.services.conftest import NOW
from tests.services.test_current_outages import OUTAGE, WORK, FakeOutages, FakeSwitchings
from tests.services.test_planned_works import STUSA, messages, subscribe


async def live_at(
    repository: SqlRepository, queue: str, chat_id: str = "1", **address: object
) -> Subscription:
    """A subscription whose queue says which region it is in."""
    home = await subscribe(repository, chat_id, **address)  # type: ignore[arg-type]
    await repository.replace_subqueues(home.id, [queue], [queue], NOW, [])
    return replace(home, subqueues=(queue,), tracked_subqueues=(queue,))


async def test_an_emergency_on_the_building_is_pushed_once(repository: SqlRepository) -> None:
    home = await live_at(repository, "voe:6.1")
    pushes = OutagePushes(repository, {VOE: FakeOutages()})

    await pushes.check(NOW)
    await pushes.check(NOW + timedelta(minutes=15))

    [message] = await messages(repository)
    assert message.kind is MessageKind.CURRENT_OUTAGE
    assert message.user_id == home.user_id
    assert message.payload == {
        "subscription_id": home.id,
        "label": "Дім",
        "outage_kind": "emergency",
        "starts_at": OUTAGE.starts_at.isoformat(),
        "ends_at": OUTAGE.ends_at.isoformat(),
        "reason": "Пошкодження КЛ",
    }


async def test_a_line_switching_is_not_pushed(repository: SqlRepository) -> None:
    await live_at(repository, "voe:6.1")

    await OutagePushes(repository, {VOE: FakeSwitchings(outages=[])}).check(NOW)

    assert await messages(repository) == []


async def test_a_moved_end_is_not_a_new_outage(repository: SqlRepository) -> None:
    await live_at(repository, "4.1")
    source = FakeOutages()
    pushes = OutagePushes(repository, {TOE: source})
    await pushes.check(NOW)

    # Ternopil gives the same outage another id on every request.
    source.outages = [replace(OUTAGE, id=99, ends_at=OUTAGE.ends_at + timedelta(hours=3))]
    await pushes.check(NOW + timedelta(minutes=15))
    assert len(await messages(repository)) == 1

    source.outages = [replace(OUTAGE, starts_at=NOW + timedelta(minutes=20))]
    await pushes.check(NOW + timedelta(minutes=30))
    assert len(await messages(repository)) == 2


@pytest.mark.parametrize(
    ("queue", "kinds"),
    [("4.1", []), ("voe:6.1", ["planned"]), ("loe:3.1", ["planned"])],
)
async def test_planned_outages_where_nobody_warned_ahead(
    repository: SqlRepository, queue: str, kinds: list[str]
) -> None:
    """Ternopil's planned works are announced days ahead by `PlannedWorks`."""
    await live_at(repository, queue)
    source = FakeOutages(outages=[], works=[WORK])

    await OutagePushes(repository, {TOE: source, VOE: source, LOE: source}).check(NOW)

    assert [m.payload["outage_kind"] for m in await messages(repository)] == kinds


@pytest.mark.parametrize(
    "outage",
    [
        replace(OUTAGE, building_names=("2",)),
        replace(OUTAGE, ends_at=NOW - timedelta(minutes=1)),  # forgotten open by the oblenergo
        replace(OUTAGE, starts_at=NOW + timedelta(minutes=1)),
    ],
    ids=["another building", "over", "not yet"],
)
async def test_only_an_outage_going_on_at_the_building(
    repository: SqlRepository, outage: object
) -> None:
    await live_at(repository, "voe:6.1")

    await OutagePushes(repository, {VOE: FakeOutages(outages=[outage])}).check(NOW)  # type: ignore[list-item]

    assert await messages(repository) == []


async def test_no_push_with_updates_off(repository: SqlRepository) -> None:
    home = await live_at(repository, "voe:6.1")
    await Subscriptions(repository).update_settings(home.user_id, home.id, notify_on_update=False)

    await OutagePushes(repository, {VOE: FakeOutages()}).check(NOW)

    assert await messages(repository) == []


async def test_neighbours_share_a_request_and_a_region_without_a_source_is_skipped(
    repository: SqlRepository,
) -> None:
    await live_at(repository, "voe:6.1", "1")
    await live_at(repository, "voe:6.1", "2", building_name="3-а")
    await live_at(repository, "kem:1.1", "3")
    source = FakeOutages()

    await OutagePushes(repository, {VOE: source}).check(NOW)

    assert source.calls == ["emergency", "planned"]
    assert len(await messages(repository)) == 2


async def test_a_failing_region_does_not_stop_the_others(repository: SqlRepository) -> None:
    await live_at(repository, "4.1", "1")
    await live_at(repository, "voe:6.1", "2")
    sources = {TOE: FakeOutages(error=SourceUnavailable("down")), VOE: FakeOutages()}

    await OutagePushes(repository, sources).check(NOW)

    assert len(await messages(repository)) == 1


async def test_a_stop_is_honoured_between_streets(repository: SqlRepository) -> None:
    await live_at(repository, "voe:6.1", "1")
    await live_at(repository, "voe:6.1", "2", street=STUSA)
    source = FakeOutages()

    await OutagePushes(repository, {VOE: source}).check(NOW, lambda: bool(source.calls))

    assert source.calls == ["emergency", "planned"]


async def test_one_loss_of_power_is_one_push_and_an_emergency_wins(
    repository: SqlRepository,
) -> None:
    """The push says since when there is no light and the last promised end."""
    await live_at(repository, "voe:6.1")
    longer = replace(
        OUTAGE,
        starts_at=OUTAGE.starts_at + timedelta(seconds=30),
        ends_at=OUTAGE.ends_at + timedelta(hours=3),
    )
    source = FakeOutages(outages=[longer, OUTAGE], works=[WORK])
    pushes = OutagePushes(repository, {VOE: source})

    await pushes.check(NOW)
    await pushes.check(OUTAGE.ends_at)  # the shorter row is over, the power is still off
    source.outages = []
    await pushes.check(NOW + timedelta(minutes=15))  # only the planned row is left

    [message] = await messages(repository)
    assert message.payload["outage_kind"] == "emergency"
    assert message.payload["starts_at"] == OUTAGE.starts_at.isoformat()
    assert message.payload["ends_at"] == longer.ends_at.isoformat()


async def test_a_row_joining_an_announced_outage_is_not_news(repository: SqlRepository) -> None:
    await live_at(repository, "voe:6.1")
    source = FakeOutages()
    await OutagePushes(repository, {VOE: source}).check(NOW)

    source.outages = [
        replace(OUTAGE, starts_at=OUTAGE.starts_at - timedelta(minutes=1)),
        OUTAGE,
        replace(OUTAGE, starts_at=NOW, ends_at=OUTAGE.ends_at + timedelta(hours=3)),
    ]
    # A new instance, as after a restart: what was announced is read from the database.
    restarted = OutagePushes(repository, {VOE: source})
    await restarted.check(NOW + timedelta(minutes=15))
    source.outages = source.outages[2:]
    await restarted.check(NOW + timedelta(minutes=30))

    assert len(await messages(repository)) == 1


async def test_a_source_down_for_an_hour_reaches_the_admin(repository: SqlRepository) -> None:
    await live_at(repository, "loe:3.1")
    alerter = FakeAlerter()
    source = FakeOutages(error=SourceUnavailable("HTTP 404"))
    pushes = OutagePushes(repository, {LOE: source}, Alerts(alerter))

    await pushes.check(NOW)
    await pushes.check(NOW + timedelta(minutes=45))
    assert alerter.alerts == []

    source.error = None  # one good answer starts the count afresh
    await pushes.check(NOW + timedelta(minutes=50))
    source.error = SourceUnavailable("HTTP 404")
    await pushes.check(NOW + timedelta(minutes=65))
    assert alerter.alerts == []

    await pushes.check(NOW + timedelta(minutes=125))
    [(kind, details)] = alerter.alerts
    assert kind is AlertKind.SIDE_API_DOWN
    assert "loe" in details


async def test_a_pass_asks_only_the_regions_it_is_for(repository: SqlRepository) -> None:
    await live_at(repository, "4.1")
    await live_at(repository, "voe:6.1", chat_id="2")
    ternopil, volyn = FakeOutages(), FakeOutages()

    await OutagePushes(repository, {TOE: ternopil, VOE: volyn}).check(
        NOW, providers=lambda provider: provider != TOE
    )

    assert ternopil.calls == []
    assert len(await messages(repository)) == 1


async def test_khmelnytskyi_is_asked_about_its_subscribers_buildings(
    repository: SqlRepository,
) -> None:
    """Its site answers for one building at a time."""
    await live_at(repository, "hoe:1.1", "1")
    await live_at(repository, "hoe:1.1", "2", building_name="3-а")
    source = FakeOutages(outages=[], works=[WORK])

    await OutagePushes(repository, {HOE: source}).check(NOW)

    assert source.asked_buildings == [{"1", "3-а"}, {"1", "3-а"}]
    assert [m.payload["outage_kind"] for m in await messages(repository)] == ["planned"] * 2
