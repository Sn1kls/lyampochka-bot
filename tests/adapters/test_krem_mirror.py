from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from poweron.adapters.krem_mirror.client import ACTIONS_URL, RUNS_URL, URL, KremMirrorClient
from poweron.core.domain.models import KYIV, Address
from poweron.core.domain.schedule import SUSPENDED_DAY
from poweron.core.ports import ApiSchemaError, SourceUnavailable
from tests.conftest import load_fixture
from tests.fakes import FakeClock, blocks

MIRROR = load_fixture("krem_mirror.json")
TODAY = "1797458400"  # 2026-12-17 00:00 in Kyiv
NOW = datetime(2026, 12, 17, 14, 5, tzinfo=KYIV)  # the file was written at 14:01
ADDRESS = Address(city_id=1, street_id=0, building_name="черга 1.1")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def client(clock: FakeClock) -> AsyncIterator[KremMirrorClient]:
    mirror = KremMirrorClient(now=lambda: NOW, monotonic=clock.monotonic, sleep=clock.sleep)
    yield mirror
    await mirror.aclose()


def with_hours(**hours: str) -> dict[str, Any]:
    data = deepcopy(MIRROR)
    data["fact"]["data"][TODAY]["GPV1.1"] |= {key.strip("h"): value for key, value in hours.items()}
    return data


@respx.mock
async def test_todays_schedule_of_a_group(client: KremMirrorClient) -> None:
    respx.get(URL).respond(json=MIRROR)

    [schedule] = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert (schedule.cherg_gpv, schedule.day) == ("krem:1.1", date(2026, 12, 17))
    assert schedule.created_at == datetime(2026, 12, 17, 10, 37, tzinfo=KYIV)
    assert blocks("".join(schedule.slots.values())) == [
        ("00:00", "04:00"),
        ("10:00", "18:00"),
        ("21:00", "24:00"),
    ]


@respx.mock
async def test_half_hours_and_possible_outages(client: KremMirrorClient) -> None:
    hours = {"h1": "first", "h2": "second", "h3": "maybe", "h4": "mfirst", "h5": "msecond"}
    respx.get(URL).respond(json=with_hours(**hours))

    [schedule] = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert list(schedule.slots.values())[:10] == [
        *("1", "0"),  # off for the first half hour
        *("0", "1"),
        *("10", "10"),  # possible
        *("10", "0"),
        *("0", "10"),
    ]


TOMORROW = "1797544800"  # 2026-12-18 00:00 in Kyiv


def with_tomorrow(groups: Any) -> dict[str, Any]:
    data = deepcopy(MIRROR)
    data["fact"]["data"][TOMORROW] = groups
    return data


def from_backup(emergency: bool | None) -> dict[str, Any]:
    """While DTEK's site does not answer, the mirror fills the file from a backup source."""
    data = with_tomorrow(MIRROR["fact"]["data"][TODAY])
    data["fact"]["update"] = None
    return data | {"meta": {"fallback": True, "emergency": emergency}}


@respx.mock
@pytest.mark.parametrize("emergency", [False, None])
async def test_a_backup_schedule_is_dated_by_the_mirror(
    client: KremMirrorClient, emergency: bool | None
) -> None:
    """`None`: the mirror is not sure, or only a part of the oblast is cut off."""
    respx.get(URL).respond(json=from_backup(emergency))

    today, _ = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert today.created_at == datetime(2026, 12, 17, 14, 1, 36, 941000, tzinfo=KYIV)
    assert blocks("".join(today.slots.values()))[0] == ("00:00", "04:00")


@respx.mock
async def test_emergency_shutdowns_suspend_every_day_of_the_file(client: KremMirrorClient) -> None:
    respx.get(URL).respond(json=from_backup(emergency=True))

    schedules = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert [schedule.slots for schedule in schedules] == [SUSPENDED_DAY, SUSPENDED_DAY]


def from_dtek(update: str) -> dict[str, Any]:
    return MIRROR | {"fact": MIRROR["fact"] | {"update": update}}


@respx.mock
@pytest.mark.parametrize(
    "later",
    [from_backup(emergency=None), from_backup(emergency=False), MIRROR],
    ids=["not sure", "news not read", "DTEK's site"],
)
async def test_shutdowns_last_an_hour_after_the_mirror_last_reported_them(
    clock: FakeClock, later: dict[str, Any]
) -> None:
    """Otherwise a mirror switching between its sources would push «Графік знову діє» each time."""
    started = clock.monotonic()

    def now() -> datetime:
        return NOW + timedelta(seconds=clock.monotonic() - started)

    client = KremMirrorClient(now=now, monotonic=clock.monotonic, sleep=clock.sleep)
    route = respx.get(URL).respond(json=from_backup(emergency=True))
    await client.fetch_schedules(ADDRESS, "krem:1.1")

    suspended = []
    for minutes in (55, 10):
        await clock.sleep(minutes * 60)
        route.respond(json=later | {"lastUpdated": now().isoformat()})
        [today, *_] = await client.fetch_schedules(ADDRESS, "krem:1.1")
        suspended.append(today.slots == SUSPENDED_DAY)
    await client.aclose()

    assert suspended == [True, False]


@respx.mock
async def test_the_hour_of_shutdowns_is_real_time_when_the_clocks_change(clock: FakeClock) -> None:
    before = datetime(2027, 3, 28, 0, 55, tzinfo=UTC).astimezone(KYIV)  # 5 minutes to 04:00
    after = datetime(2027, 3, 28, 1, 5, tzinfo=UTC).astimezone(KYIV)
    midnight = str(int(datetime(2027, 3, 28, tzinfo=KYIV).timestamp()))
    moment = before
    client = KremMirrorClient(now=lambda: moment, monotonic=clock.monotonic, sleep=clock.sleep)
    file = from_backup(emergency=True)
    file["fact"]["data"] = {midnight: MIRROR["fact"]["data"][TODAY]}
    file["lastUpdated"] = before.isoformat()
    route = respx.get(URL).respond(json=file)
    await client.fetch_schedules(ADDRESS, "krem:1.1")

    moment = after
    await clock.sleep(600)
    route.respond(json=file | {"meta": {}})
    [today] = await client.fetch_schedules(ADDRESS, "krem:1.1")
    await client.aclose()

    assert today.slots == SUSPENDED_DAY


@respx.mock
async def test_emergency_shutdowns_are_reported_once_a_day(clock: FakeClock) -> None:
    reported: list[str] = []

    async def report(details: str) -> None:
        reported.append(details)

    client = KremMirrorClient(
        now=lambda: NOW, monotonic=clock.monotonic, sleep=clock.sleep, on_suspended=report
    )
    respx.get(URL).respond(json=from_backup(emergency=True))
    await client.fetch_schedules(ADDRESS, "krem:1.1")
    await client.fetch_schedules(ADDRESS, "krem:1.2")
    await clock.sleep(300)  # the next poll
    await client.fetch_schedules(ADDRESS, "krem:1.1")
    await client.aclose()

    assert reported == ["krem 2026-12-17"]


OLD_FILE = MIRROR | {"lastUpdated": (NOW - timedelta(hours=9)).isoformat()}


def github_runs(*ages: int, conclusion: str = "success") -> None:
    """Completed runs of the mirror, that many minutes old, newest first; ids are 1, 2, …"""
    runs = [
        {
            "id": number,
            "conclusion": conclusion,
            "created_at": (NOW - timedelta(minutes=age)).isoformat(),
        }
        for number, age in enumerate(ages, 1)
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        asked = int(request.url.params["per_page"])
        return httpx.Response(200, json={"workflow_runs": runs[:asked]})

    respx.get(RUNS_URL).mock(side_effect=answer)


def github_jobs(run: int, kyiv_step: str = "success", **others: str) -> respx.Route:
    jobs = [
        {
            "name": "kyiv-region / Fetch and parse",
            "conclusion": "failure" if kyiv_step == "failure" else "success",
            "steps": [{"name": "Normalize the regional schedule", "conclusion": kyiv_step}],
        },
        {"name": "rivne / Fetch and parse", "conclusion": others.get("rivne", "success")},
        {"name": "Render rivne", "conclusion": others.get("render_rivne", "success")},
        {"name": "Render kyiv-region", "conclusion": others.get("render_kyiv", "success")},
        {"name": "Assemble verified regions", "conclusion": others.get("publish", "skipped")},
    ]
    return respx.get(f"{ACTIONS_URL}/runs/{run}/jobs").respond(json={"jobs": jobs})


@respx.mock
@pytest.mark.parametrize("others", [{}, {"rivne": "failure"}, {"render_rivne": "failure"}], ids=str)
async def test_an_old_file_is_current_while_the_mirror_reads_kyiv(
    client: KremMirrorClient, others: dict[str, str]
) -> None:
    """The mirror commits the file only when the schedule changes."""
    respx.get(URL).respond(json=OLD_FILE)
    github_runs(8)
    github_jobs(1, **others)

    [schedule] = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert schedule.day == date(2026, 12, 17)


@respx.mock
async def test_a_good_run_within_the_hour_is_enough(client: KremMirrorClient) -> None:
    respx.get(URL).respond(json=OLD_FILE)
    github_runs(3, 8, 13, 18, 55)
    for run in range(1, 5):
        github_jobs(run, kyiv_step="failure")
    github_jobs(5)

    assert len(await client.fetch_schedules(ADDRESS, "krem:1.1")) == 1


@respx.mock
async def test_a_bad_run_is_asked_about_once(client: KremMirrorClient, clock: FakeClock) -> None:
    """Anonymous GitHub calls are limited to 60 an hour."""
    respx.get(URL).respond(json=OLD_FILE)
    github_runs(3)
    jobs = github_jobs(1, kyiv_step="failure")

    for _ in range(2):
        with pytest.raises(SourceUnavailable):
            await client.fetch_schedules(ADDRESS, "krem:1.1")
        await clock.sleep(300)

    assert jobs.call_count == 1


@respx.mock
async def test_a_cancelled_run_does_not_count(client: KremMirrorClient) -> None:
    """It may stop after reading Kyiv oblast and before publishing it."""
    respx.get(URL).respond(json=OLD_FILE)
    github_runs(3, conclusion="cancelled")
    github_jobs(1)

    with pytest.raises(SourceUnavailable, match="not updated since"):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
async def test_yesterdays_file_is_not_trusted(client: KremMirrorClient) -> None:
    """The first run after midnight changes its date, so the mirror has failed to publish it."""
    yesterday = MIRROR | {"lastUpdated": "2026-12-16T23:50:00+02:00"}
    respx.get(URL).respond(json=yesterday)
    github_runs(3)
    github_jobs(1)

    with pytest.raises(SourceUnavailable, match="not updated since"):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
async def test_a_frozen_mirror_is_a_down_source(client: KremMirrorClient) -> None:
    """Its file would otherwise pass for a schedule nobody changed."""
    route = respx.get(URL).respond(json=OLD_FILE)
    github_runs(61)

    for queue in ("krem:1.1", "krem:1.2"):
        with pytest.raises(SourceUnavailable, match="not updated since"):
            await client.fetch_schedules(ADDRESS, queue)

    assert route.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    "outcome",
    [
        {"kyiv_step": "failure"},
        {"kyiv_step": "skipped"},
        {"render_kyiv": "failure"},
        {"publish": "failure"},
    ],
    ids=str,
)
async def test_runs_that_do_not_read_or_publish_kyiv_do_not_count(
    client: KremMirrorClient, outcome: dict[str, str]
) -> None:
    respx.get(URL).respond(json=OLD_FILE)
    github_runs(3)
    github_jobs(1, **outcome)

    with pytest.raises(SourceUnavailable, match="not updated since"):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
async def test_a_known_good_run_outlives_a_github_failure(
    client: KremMirrorClient, clock: FakeClock
) -> None:
    respx.get(URL).respond(json=OLD_FILE)
    github_runs(8)
    github_jobs(1)
    await client.fetch_schedules(ADDRESS, "krem:1.1")
    respx.get(RUNS_URL).respond(403)
    await clock.sleep(300)

    assert len(await client.fetch_schedules(ADDRESS, "krem:1.1")) == 1


@respx.mock
async def test_an_old_file_is_not_trusted_when_the_runs_are_unknown(
    client: KremMirrorClient,
) -> None:
    respx.get(URL).respond(json=OLD_FILE)
    respx.get(RUNS_URL).respond(403)

    with pytest.raises(SourceUnavailable, match="HTTP 403"):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
async def test_a_day_not_published_yet_is_no_schedule(client: KremMirrorClient) -> None:
    respx.get(URL).respond(json=MIRROR | {"fact": {"data": [], "update": "16.12.2026 20:07"}})

    assert await client.fetch_schedules(ADDRESS, "krem:1.1") == []


@respx.mock
@pytest.mark.parametrize("hours", [{"h1": "perhaps"}, {"h25": "yes"}])
async def test_an_unknown_hour_is_a_schema_error(
    client: KremMirrorClient, hours: dict[str, str]
) -> None:
    respx.get(URL).respond(json=with_hours(**hours))

    with pytest.raises(ApiSchemaError):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
async def test_every_group_comes_from_one_request(client: KremMirrorClient) -> None:
    route = respx.get(URL).respond(json=MIRROR)

    found = [
        await client.fetch_schedules(ADDRESS, f"krem:{group}.{half}")
        for group in range(1, 7)
        for half in (1, 2)
    ]

    assert all(len(schedules) == 1 for schedules in found)
    assert route.call_count == 1


@respx.mock
async def test_a_group_gone_from_a_published_day_is_a_schema_error(
    client: KremMirrorClient,
) -> None:
    """An empty answer would look like a schedule not published yet, and nobody would know."""
    data = deepcopy(MIRROR)
    del data["fact"]["data"][TODAY]["GPV1.1"]
    respx.get(URL).respond(json=data)

    with pytest.raises(ApiSchemaError, match="GPV1.1"):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
@pytest.mark.parametrize(
    "groups", [[], {"GPV1.2": {"1": "yes"}}, {"GPV1.1": {"1": "perhaps"}}], ids=str
)
async def test_an_empty_or_unreadable_tomorrow_does_not_hide_today(
    client: KremMirrorClient, groups: Any
) -> None:
    respx.get(URL).respond(json=with_tomorrow(groups))

    schedules = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert [schedule.day for schedule in schedules] == [date(2026, 12, 17)]


@respx.mock
async def test_an_older_cached_copy_does_not_bring_an_old_schedule_back(
    client: KremMirrorClient, clock: FakeClock
) -> None:
    """GitHub serves the file through caches that may be minutes behind each other."""
    old = with_hours(h5="no") | {"lastUpdated": "2026-12-17T11:56:00Z"}
    respx.get(URL).mock(
        side_effect=[httpx.Response(200, json=MIRROR), httpx.Response(200, json=old)]
    )

    [first] = await client.fetch_schedules(ADDRESS, "krem:1.1")
    await clock.sleep(300)
    [second] = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert second.slots == first.slots


@respx.mock
async def test_an_unreadable_today_is_an_error_even_with_a_good_tomorrow(
    client: KremMirrorClient,
) -> None:
    data = with_tomorrow(deepcopy(MIRROR["fact"]["data"][TODAY]))
    del data["fact"]["data"][TODAY]["GPV1.1"]
    respx.get(URL).respond(json=data)

    with pytest.raises(ApiSchemaError, match="GPV1.1"):
        await client.fetch_schedules(ADDRESS, "krem:1.1")


@respx.mock
async def test_a_time_from_the_future_does_not_freeze_the_schedule(
    client: KremMirrorClient, clock: FakeClock
) -> None:
    future = MIRROR | {"lastUpdated": "2026-12-18T12:00:00Z"}
    changed = with_hours(h5="no")
    respx.get(URL).mock(
        side_effect=[httpx.Response(200, json=future), httpx.Response(200, json=changed)]
    )

    await client.fetch_schedules(ADDRESS, "krem:1.1")
    await clock.sleep(300)
    [schedule] = await client.fetch_schedules(ADDRESS, "krem:1.1")

    assert schedule.slots["04:00"] == "1"
