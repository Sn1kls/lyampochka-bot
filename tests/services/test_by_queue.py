"""A subscription to a queue has no address, so no job may ask an oblenergo about one."""

from datetime import timedelta

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.adapters.telegram.render import render_settings
from poweron.core.domain.models import Building, City, Street, Subscription
from poweron.core.domain.providers import (
    CEK,
    DNEM,
    DNIPRO,
    HOE,
    KEM,
    KREM,
    LOE,
    TOE,
    VOE,
    queues_of,
)
from poweron.core.services.current_outages import CurrentOutages
from poweron.core.services.groups import RECHECK_AFTER, SubqueueChecker
from poweron.core.services.outage_pushes import OutagePushes
from poweron.core.services.subscriptions import Subscriptions
from tests.services.conftest import NOW
from tests.services.test_current_outages import FakeOutages
from tests.services.test_planned_works import messages


@pytest.fixture(params=[VOE, LOE])
async def by_queue(request: pytest.FixtureRequest, repository: SqlRepository) -> Subscription:
    subscriptions = Subscriptions(repository)
    user_id = await subscriptions.register("telegram", "1", "telegram", "1", now=NOW)
    queue = f"{request.param}:2.1"
    return await subscriptions.add(
        user_id,
        "Черга 2.1",
        City(1, "Область", None),
        Street(0, ""),
        Building(2, "черга 2.1", queue),
        [queue],
        [queue],
        NOW,
    )


async def test_no_outages_are_asked_for_a_queue(
    by_queue: Subscription, repository: SqlRepository
) -> None:
    source = FakeOutages()
    sources = {by_queue.provider: source}

    await OutagePushes(repository, sources).check(NOW)

    assert await CurrentOutages(sources).current(by_queue, NOW) is None
    assert source.calls == []
    assert await messages(repository) == []


async def test_a_queue_is_never_re_checked(
    by_queue: Subscription, repository: SqlRepository
) -> None:
    class NoLookup:
        async def building_subqueues(self, *address: object) -> list[str]:
            raise AssertionError("there is no building to look up")

    checker = SubqueueChecker(repository, {by_queue.provider: NoLookup()})
    await checker.check(NOW + RECHECK_AFTER + timedelta(hours=1))

    assert await messages(repository) == []


async def test_the_settings_promise_a_queue_no_outages(by_queue: Subscription) -> None:
    assert "Сповіщення про оновлення графіка: увімкнено" in render_settings(by_queue)


@pytest.mark.parametrize(
    ("region", "count", "first", "last"),
    [
        (VOE, 12, "voe:1.1", "voe:6.2"),
        (LOE, 12, "loe:1.1", "loe:6.2"),
        (HOE, 12, "hoe:1.1", "hoe:6.2"),
        (KREM, 12, "krem:1.1", "krem:6.2"),
        (KEM, 60, "kem:1.1", "kem:60.1"),
        (DNIPRO, 30, "dnem:1.1", "cek:6.2"),
    ],
)
def test_the_queues_of_a_region(region: str, count: int, first: str, last: str) -> None:
    queues = queues_of(region)

    assert (len(set(queues)), queues[0], queues[-1]) == (count, first, last)


def test_dnipro_holds_both_operators_and_ternopil_offers_no_queues() -> None:
    assert {DNEM: 18, CEK: 12} == {
        provider: sum(queue.startswith(provider) for queue in queues_of(DNIPRO))
        for provider in (DNEM, CEK)
    }
    assert queues_of(TOE) == ()
