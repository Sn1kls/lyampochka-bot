import asyncio
from collections.abc import AsyncIterator
from datetime import date, datetime
from typing import Any

import httpx
import pytest
import respx

from poweron.adapters.loe_api.client import LoeClient
from poweron.adapters.loe_api.schedule import GROUPS, parse_schedule
from poweron.core.domain.models import KYIV, Address, City, Street
from poweron.core.ports import ApiSchemaError, SourceUnavailable
from tests.conftest import load_fixture
from tests.fakes import FakeClock, blocks

TODAY_ITEM = load_fixture("loe_menu_item_today.json")
EMPTY_ITEM = load_fixture("loe_menu_item_tomorrow.json")
TODAY_HTML = TODAY_ITEM["rawHtml"]
TODAY_URL = "https://api.loe.lviv.ua/api/menu_items/238"
TOMORROW_URL = "https://api.loe.lviv.ua/api/menu_items/256"
ADDRESS = Address(city_id=693, street_id=31831, building_name="3")
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=KYIV)
POWER_API = "https://power-api.loe.lviv.ua/api"
RYNOK_ACCOUNTS = load_fixture("loe_pw_accounts_rynok.json")


def schedule_html(*group_lines: str, day: str = "24.11.2026") -> str:
    lines = [
        f"<p><b>Графік погодинних відключень на {day}</b></p>",
        "<p><b>Інформація станом на 19:07 23.11.2026</b></p>",
        *(f"<p>{line}</p>" for line in group_lines),
    ]
    return "<div>" + "\n".join(lines) + "</div>"


def all_groups(lines: dict[str, str] | None = None) -> list[str]:
    """Every group has power, except the given ones ({"1.1": "... з 10:00 до 12:00."})."""
    return [
        f"Група {group}. {(lines or {}).get(group, 'Електроенергія є.')}"
        for group in sorted(GROUPS)
    ]


def test_parses_the_published_text() -> None:
    schedule = parse_schedule(TODAY_HTML)

    assert schedule.day == date(2026, 11, 23)
    assert schedule.published_at == datetime(2026, 11, 23, 8, 8, tzinfo=KYIV)
    assert schedule.groups.keys() == GROUPS
    assert blocks(schedule.groups["1.1"]) == [("16:30", "20:00")]
    assert blocks(schedule.groups["2.1"]) == []
    assert blocks(schedule.groups["5.2"]) == [("20:00", "22:30")]
    assert blocks(schedule.groups["6.1"]) == [("22:30", "24:00")]
    assert all(len(codes) == 48 for codes in schedule.groups.values())


def test_several_outages_of_a_group() -> None:
    html = schedule_html(
        *all_groups(
            {"3.2": "Електроенергії немає з 00:00 до 02:30, з 09:00 до 12:00, з 21:30 до 24:00."}
        )
    )

    groups = parse_schedule(html).groups

    assert blocks(groups["3.2"]) == [("00:00", "02:30"), ("09:00", "12:00"), ("21:30", "24:00")]


def test_an_empty_item_has_no_schedule() -> None:
    assert parse_schedule("") is None


@pytest.mark.parametrize(
    "group_lines",
    [
        all_groups()[:-1],  # a group is missing
        [*all_groups(), "Група 1.1. Електроенергія є."],  # a group twice
        all_groups({"1.1": "Електроенергії немає з 00:00 до 00:00."}),
        all_groups({"1.1": "Електроенергії немає з 12:00 до 10:00."}),
        all_groups({"1.1": "Електроенергії немає з 10:15 до 11:00."}),
        all_groups({"1.1": "Електроенергії немає з 10:00 до 25:00."}),
        all_groups({"1.1": "Електроенергії немає орієнтовно з 10:00."}),
    ],
)
def test_an_unexpected_text_is_a_schema_error(group_lines: list[str]) -> None:
    with pytest.raises(ApiSchemaError):
        parse_schedule(schedule_html(*group_lines))


def test_a_text_without_its_day_is_a_schema_error() -> None:
    with pytest.raises(ApiSchemaError):
        parse_schedule("<p>Група 1.1. Електроенергія є.</p>")


def test_a_note_next_to_the_groups_is_ignored() -> None:
    html = schedule_html(*all_groups(), "<b>Увага! Графік може змінюватися.</b>")

    assert len(parse_schedule(html).groups) == 12


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def client(clock: FakeClock) -> AsyncIterator[LoeClient]:
    loe_client = LoeClient(now=lambda: NOW, monotonic=clock.monotonic, sleep=clock.sleep)
    yield loe_client
    await loe_client.aclose()


def item(raw_html: str) -> dict[str, Any]:
    return EMPTY_ITEM | {"rawHtml": raw_html}


def mock_items(today: dict[str, Any], tomorrow: dict[str, Any]) -> tuple[respx.Route, respx.Route]:
    return respx.get(TODAY_URL).respond(json=today), respx.get(TOMORROW_URL).respond(json=tomorrow)


@respx.mock
async def test_todays_schedule_of_a_subqueue(client: LoeClient) -> None:
    mock_items(TODAY_ITEM, EMPTY_ITEM)

    [schedule] = await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert schedule.cherg_gpv == "loe:1.1"
    assert schedule.day == date(2026, 11, 23)
    assert schedule.created_at == datetime(2026, 11, 23, 8, 8, tzinfo=KYIV)
    assert list(schedule.slots)[:3] == ["00:00", "00:30", "01:00"]
    assert blocks("".join(schedule.slots.values())) == [("16:30", "20:00")]


@respx.mock
async def test_tomorrow_comes_after_today(client: LoeClient) -> None:
    tomorrow = schedule_html(*all_groups({"1.1": "Електроенергії немає з 08:00 до 10:00."}))
    mock_items(TODAY_ITEM, item(tomorrow))

    result = await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert [schedule.day for schedule in result] == [date(2026, 11, 23), date(2026, 11, 24)]
    assert blocks("".join(result[1].slots.values())) == [("08:00", "10:00")]


@respx.mock
async def test_a_day_other_than_today_or_tomorrow_is_ignored(client: LoeClient) -> None:
    mock_items(TODAY_ITEM, item(schedule_html(*all_groups(), day="12.08.2024")))

    result = await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert [schedule.day for schedule in result] == [date(2026, 11, 23)]


@respx.mock
async def test_the_newer_text_wins_when_both_items_carry_the_same_day(client: LoeClient) -> None:
    newer = schedule_html(*all_groups(), day="23.11.2026")  # published 19:07, after 08:08
    mock_items(TODAY_ITEM, item(newer))

    [schedule] = await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert blocks("".join(schedule.slots.values())) == []


@respx.mock
async def test_a_pass_over_subqueues_costs_two_requests(client: LoeClient) -> None:
    today, tomorrow = mock_items(TODAY_ITEM, EMPTY_ITEM)

    for subqueue in ("loe:1.1", "loe:3.2", "loe:6.2"):
        await client.fetch_schedules(ADDRESS, subqueue)

    assert (today.call_count, tomorrow.call_count) == (1, 1)


@respx.mock
async def test_the_items_are_fetched_again_after_a_minute(
    client: LoeClient, clock: FakeClock
) -> None:
    today, _ = mock_items(TODAY_ITEM, EMPTY_ITEM)

    await client.fetch_schedules(ADDRESS, "loe:1.1")
    clock.monotonic_now += 61
    await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert today.call_count == 2


@respx.mock
async def test_an_unknown_subqueue_asks_nothing(client: LoeClient) -> None:
    today, _ = mock_items(TODAY_ITEM, EMPTY_ITEM)

    assert await client.fetch_schedules(ADDRESS, "loe:7.1") == []
    assert today.call_count == 0


@respx.mock
async def test_a_failed_pass_is_not_retried_by_every_subqueue(client: LoeClient) -> None:
    today = respx.get(TODAY_URL).respond(503)

    for subqueue in ("loe:1.1", "loe:1.2"):
        with pytest.raises(SourceUnavailable):
            await client.fetch_schedules(ADDRESS, subqueue)

    assert today.call_count == 3


@respx.mock
async def test_a_down_source_is_asked_again_only_after_five_minutes(
    client: LoeClient, clock: FakeClock
) -> None:
    today = respx.get(TODAY_URL).respond(503)

    for wait in (0, 61, 238):
        clock.monotonic_now += wait
        with pytest.raises(SourceUnavailable):
            await client.fetch_schedules(ADDRESS, "loe:1.1")
    assert today.call_count == 3  # the retries of the first pass only

    clock.monotonic_now += 2
    with pytest.raises(SourceUnavailable):
        await client.fetch_schedules(ADDRESS, "loe:1.1")
    assert today.call_count == 6


@respx.mock
async def test_a_schema_error_is_asked_again_after_a_minute(
    client: LoeClient, clock: FakeClock
) -> None:
    today, _ = mock_items({"rawHtml": None}, {"rawHtml": None})
    with pytest.raises(ApiSchemaError):
        await client.fetch_schedules(ADDRESS, "loe:1.1")

    clock.monotonic_now += 61
    with pytest.raises(ApiSchemaError):
        await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert today.call_count == 2


@respx.mock
async def test_an_item_of_an_unexpected_shape_is_a_schema_error(client: LoeClient) -> None:
    mock_items({"rawHtml": None}, EMPTY_ITEM)

    with pytest.raises(ApiSchemaError):
        await client.fetch_schedules(ADDRESS, "loe:1.1")


def account(building: str, queue: str) -> dict[str, Any]:
    return RYNOK_ACCOUNTS[0] | {"buildingName": building, "chergGpv": queue}


@respx.mock
@pytest.mark.parametrize("wrap", [lambda rows: rows, lambda rows: {"hydra:member": rows}])
async def test_cities_carry_their_hromada(client: LoeClient, wrap: Any) -> None:
    route = respx.get(f"{POWER_API}/pw_cities").respond(
        json=wrap(
            [
                {
                    "@id": "/api/pw_cities/1",
                    "id": 1,
                    "name": "Броди",
                    "codeOtg": "UA46040010000033885",
                    "otg": {"@id": "/api/pw_otgs/9", "name": "Бродівська"},
                }
            ]
        )
    )

    assert await client.cities() == [City(id=1, name="Броди", otg_name="Бродівська")]
    assert route.calls.last.request.url.params["pagination"] == "false"


@respx.mock
async def test_streets_of_a_city(client: LoeClient) -> None:
    route = respx.get(f"{POWER_API}/pw_streets").respond(
        json=[{"city": "/api/pw_cities/693", "id": 31831, "name": "Ринок. пл."}]
    )

    assert await client.streets(693) == [Street(id=31831, name="Ринок. пл.")]
    assert route.calls.last.request.url.params["city.id"] == "693"


@respx.mock
async def test_buildings_are_gathered_from_account_rows(client: LoeClient) -> None:
    route = respx.get(f"{POWER_API}/pw_accounts").respond(json=RYNOK_ACCOUNTS)

    buildings = {
        building.name: building.cherg_gpv for building in await client.buildings(693, 31831)
    }

    # «Не входить» next to a queue counts as that queue; a nameless row is dropped.
    assert buildings == {"1": "loe:4.1", "10": "loe:4.1", "13": "loe:4.1", "14": "loe:1.1"}
    params = route.calls.last.request.url.params
    assert (params["city.id"], params["street.id"]) == ("693", "31831")


@respx.mock
async def test_a_building_outside_the_schedules_has_no_queue(client: LoeClient) -> None:
    respx.get(f"{POWER_API}/pw_accounts").respond(json=[account("5", "Не входить")])

    [building] = await client.buildings(693, 31831)

    assert building.cherg_gpv is None
    assert await client.building_subqueues(693, 31831, "5") == []


@respx.mock
async def test_a_building_in_two_queues_lists_both(client: LoeClient) -> None:
    respx.get(f"{POWER_API}/pw_accounts").respond(
        json=[account("9", "4.1"), account("9", "3.1"), account("9", "4.1"), account("8", "2.2")]
    )

    assert await client.building_subqueues(693, 31831, "9") == ["loe:3.1", "loe:4.1"]


@respx.mock
async def test_building_ids_do_not_depend_on_row_order(client: LoeClient, clock: FakeClock) -> None:
    rows = [account("9", "4.1"), account("8", "2.2")]
    respx.get(f"{POWER_API}/pw_accounts").mock(
        side_effect=[httpx.Response(200, json=rows), httpx.Response(200, json=rows[::-1])]
    )

    first = await client.buildings(693, 31831)
    clock.monotonic_now += 61
    second = await client.buildings(693, 31831)

    assert sorted(first, key=lambda building: building.name) == sorted(
        second, key=lambda building: building.name
    )
    assert len({building.id for building in first}) == 2


@respx.mock
async def test_adding_an_address_asks_for_the_street_once(client: LoeClient) -> None:
    route = respx.get(f"{POWER_API}/pw_accounts").respond(json=RYNOK_ACCOUNTS)

    await client.buildings(693, 31831)
    await client.building_subqueues(693, 31831, "14")

    assert route.call_count == 1


@respx.mock
async def test_account_rows_of_an_unexpected_shape_are_a_schema_error(client: LoeClient) -> None:
    respx.get(f"{POWER_API}/pw_accounts").respond(json=[{"buildingName": 14}])

    with pytest.raises(ApiSchemaError):
        await client.buildings(693, 31831)


@respx.mock
async def test_a_recheck_over_buildings_of_two_streets_asks_each_street_once(
    client: LoeClient,
) -> None:
    route = respx.get(f"{POWER_API}/pw_accounts").respond(json=[account("9", "4.1")])

    for street_id in (1, 2, 1, 2):
        await client.building_subqueues(693, street_id, "9")

    assert route.call_count == 2


def test_spacing_and_inline_tags_in_a_group_line_are_read() -> None:
    lines = all_groups()
    lines[0] = "Група 1.1.&nbsp;<b>Електроенергії  немає</b> з 16:30 до 20:00."

    groups = parse_schedule(schedule_html(*lines)).groups

    assert blocks(groups["1.1"]) == [("16:30", "20:00")]


@respx.mock
async def test_a_broken_tomorrow_does_not_hide_today(client: LoeClient) -> None:
    mock_items(TODAY_ITEM, item(schedule_html(*all_groups()[:-1])))

    [schedule] = await client.fetch_schedules(ADDRESS, "loe:1.1")

    assert schedule.day == date(2026, 11, 23)


@respx.mock
async def test_both_items_broken_is_a_schema_error(client: LoeClient) -> None:
    broken = item(schedule_html(*all_groups()[:-1]))
    mock_items(broken, broken)

    with pytest.raises(ApiSchemaError):
        await client.fetch_schedules(ADDRESS, "loe:1.1")


@respx.mock
async def test_a_queue_value_that_is_not_a_group_is_no_queue(client: LoeClient) -> None:
    respx.get(f"{POWER_API}/pw_accounts").respond(
        json=[account("9", "не входить"), account("9", "3"), account("8", " 2.2 ")]
    )

    buildings = {building.name: building.cherg_gpv for building in await client.buildings(693, 1)}

    assert buildings == {"9": None, "8": "loe:2.2"}


ACCIDENTS = load_fixture("loe_pw_accidents.json")
ACCIDENTS_URL = f"{POWER_API}/pw_accidents"


def street_of(row: dict[str, Any]) -> tuple[int, int]:
    return row["city"]["id"], row["street"]["id"]


@respx.mock
async def test_emergency_and_planned_outages_come_from_one_list(client: LoeClient) -> None:
    route = respx.get(ACCIDENTS_URL).respond(json=ACCIDENTS)
    emergency, _, planned, _ = ACCIDENTS

    [outage] = await client.emergency_outages(*street_of(emergency))
    [work] = await client.planned_works(*street_of(planned), NOW)

    assert outage.starts_at == datetime.fromisoformat(emergency["dateEvent"])
    assert outage.ends_at == datetime.fromisoformat(emergency["datePlanIn"])
    assert outage.building_names == tuple(emergency["buildingNames"].split(", "))
    assert work.street_id == planned["street"]["id"]
    assert await client.planned_works(*street_of(emergency), NOW) == []
    assert route.call_count == 1
    assert route.calls[0].request.url.params["pagination"] == "false"


@respx.mock
async def test_a_comment_may_name_a_customer_so_there_is_no_reason(client: LoeClient) -> None:
    respx.get(ACCIDENTS_URL).respond(json=ACCIDENTS)
    planned = ACCIDENTS[2]
    assert "Прізвище" in planned["koment"]

    [work] = await client.planned_works(*street_of(planned), NOW)

    assert work.reason == ""


@respx.mock
async def test_an_unknown_kind_of_outage_is_left_out(client: LoeClient) -> None:
    respx.get(ACCIDENTS_URL).respond(json=ACCIDENTS)
    unknown = ACCIDENTS[3]

    assert await client.emergency_outages(*street_of(unknown)) == []
    assert await client.planned_works(*street_of(unknown), NOW) == []


@respx.mock
async def test_one_odd_row_does_not_hide_the_other_outages(client: LoeClient) -> None:
    respx.get(ACCIDENTS_URL).respond(json=[{"id": 1, "street": None}, *ACCIDENTS])

    assert len(await client.emergency_outages(*street_of(ACCIDENTS[0]))) == 1


@respx.mock
async def test_a_list_of_odd_rows_is_a_schema_error(client: LoeClient) -> None:
    respx.get(ACCIDENTS_URL).respond(json=[{"id": 1}])

    with pytest.raises(ApiSchemaError):
        await client.emergency_outages(1, 2)


@respx.mock
async def test_a_down_outage_list_is_not_asked_again_for_every_street(client: LoeClient) -> None:
    route = respx.get(ACCIDENTS_URL).respond(status_code=503)

    for street_id in (1, 2, 3):
        with pytest.raises(SourceUnavailable):
            await client.emergency_outages(186, street_id)
        if street_id == 1:
            asked = route.call_count

    assert route.call_count == asked


@respx.mock
@pytest.mark.parametrize(
    "change",
    [
        {"switchSubReason": 2},  # the hourly schedule being applied, as Ternopil marks it
        {"buildingNames": None},  # would read as the whole street
        {"buildingNames": " , "},
    ],
    ids=str,
)
async def test_rows_that_are_not_an_outage_of_known_buildings_are_left_out(
    client: LoeClient, change: dict[str, Any]
) -> None:
    respx.get(ACCIDENTS_URL).respond(json=[ACCIDENTS[0] | change, *ACCIDENTS[1:]])

    assert await client.emergency_outages(*street_of(ACCIDENTS[0])) == []


@respx.mock
@pytest.mark.parametrize(
    ("listed", "building", "affected"),
    [
        ("18, 18,20, 20", "18,20", True),
        ("18,20", "18", False),
        ("43, ПРИМ.15, 45", "43, ПРИМ.15", True),
        ("43, ПРИМ.15, 45", "45", True),
        ("1, 2,,, 2.", "2,,", True),
    ],
)
async def test_a_building_name_may_hold_a_comma(
    client: LoeClient, listed: str, building: str, affected: bool
) -> None:
    respx.get(ACCIDENTS_URL).respond(json=[ACCIDENTS[0] | {"buildingNames": listed}])

    [outage] = await client.emergency_outages(*street_of(ACCIDENTS[0]))

    assert outage.affects(building) is affected


@respx.mock
async def test_a_hanging_outage_list_does_not_hold_up_the_schedules(client: LoeClient) -> None:
    asked, answer = asyncio.Event(), asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        asked.set()
        await answer.wait()
        return httpx.Response(200, json=[])

    respx.get(ACCIDENTS_URL).mock(side_effect=hang)
    mock_items(EMPTY_ITEM, EMPTY_ITEM)
    outages = asyncio.create_task(client.emergency_outages(186, 1))
    await asked.wait()

    async with asyncio.timeout(1):
        assert await client.fetch_schedules(ADDRESS, "loe:1.1") == []

    answer.set()
    assert await outages == []
