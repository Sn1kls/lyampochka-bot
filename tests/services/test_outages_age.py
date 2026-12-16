from datetime import UTC, datetime, timedelta

from poweron.adapters.db.repository import SqlRepository
from poweron.core.domain.models import AlertKind
from poweron.core.domain.providers import VOE_OUTAGES_MAX_AGE, VOE_OUTAGES_SNAPSHOT_KEY
from poweron.core.services.alerts import Alerts
from poweron.core.services.outages_age import VoeOutagesAge
from tests.fakes import FakeAlerter

SNAPSHOT = datetime(2026, 12, 16, 6, 23, tzinfo=UTC)  # 08:23 in Kyiv
STALE = SNAPSHOT + VOE_OUTAGES_MAX_AGE + timedelta(minutes=1)
ALERT = (AlertKind.VOE_OUTAGES_STALE, "16.12 08:23")


def outages_age(repository: SqlRepository, alerter: FakeAlerter) -> VoeOutagesAge:
    return VoeOutagesAge(repository, Alerts(alerter))


async def store_snapshot(repository: SqlRepository, at: datetime) -> None:
    await repository.store_catalog(VOE_OUTAGES_SNAPSHOT_KEY, {"rows": 465}, at)


async def test_a_stale_snapshot_alerts_once(repository: SqlRepository) -> None:
    alerter = FakeAlerter()
    age = outages_age(repository, alerter)
    await store_snapshot(repository, SNAPSHOT)

    await age.check(SNAPSHOT + VOE_OUTAGES_MAX_AGE)
    assert alerter.alerts == []

    await age.check(STALE)
    await age.check(STALE + timedelta(hours=5))
    assert alerter.alerts == [ALERT]


async def test_the_next_gap_alerts_again(repository: SqlRepository) -> None:
    alerter = FakeAlerter()
    age = outages_age(repository, alerter)
    await store_snapshot(repository, SNAPSHOT)
    await age.check(STALE)

    recovered = STALE + timedelta(minutes=5)
    await store_snapshot(repository, recovered)
    await age.check(recovered)
    await age.check(recovered + VOE_OUTAGES_MAX_AGE + timedelta(minutes=1))

    assert alerter.alerts == [ALERT, (AlertKind.VOE_OUTAGES_STALE, "16.12 09:29")]


async def test_a_gap_at_night_waits_for_the_morning(repository: SqlRepository) -> None:
    alerter = FakeAlerter()
    age = outages_age(repository, alerter)
    await store_snapshot(repository, datetime(2026, 12, 16, 19, 30, tzinfo=UTC))  # 21:30 in Kyiv

    await age.check(datetime(2026, 12, 16, 20, 40, tzinfo=UTC))  # 22:40
    await age.check(datetime(2026, 12, 17, 5, 59, tzinfo=UTC))  # 07:59
    assert alerter.alerts == []

    await age.check(datetime(2026, 12, 17, 6, 0, tzinfo=UTC))  # 08:00
    assert alerter.alerts == [(AlertKind.VOE_OUTAGES_STALE, "16.12 21:30")]


async def test_an_undelivered_alert_is_tried_again(repository: SqlRepository) -> None:
    alerter = FakeAlerter(error=RuntimeError("telegram is down"))
    age = outages_age(repository, alerter)
    await store_snapshot(repository, SNAPSHOT)

    await age.check(STALE)
    alerter.error = None
    await age.check(STALE + timedelta(minutes=5))

    assert alerter.alerts == [ALERT]


async def test_no_snapshot_yet_is_not_a_failure(repository: SqlRepository) -> None:
    alerter = FakeAlerter()

    await outages_age(repository, alerter).check(STALE)

    assert alerter.alerts == []
