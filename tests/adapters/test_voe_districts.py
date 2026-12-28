"""The schedule page's notice «… лише у … районах»: what it says, and what stays stored."""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from poweron.adapters.db.repository import SqlRepository
from poweron.adapters.db.voe_districts import parse_notice
from poweron.adapters.db.voe_outages import OutagesImportRefused, VoeOutages, parse_snapshot
from poweron.core.domain.providers import VOE_DISTRICTS_KEY, VOE_OUTAGES_MAX_AGE

NOW = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
TODAY = (
    "28.12.2026 будуть застосовуватись заходи обмеження споживання лише у Камінь-Каширському та "
    "Ковельському районах Волинської області (для інших районів області без обмежень)."
)
TOMORROW = "29.12.2026 будуть застосовуватись графіки лише в Луцькому районі."


@pytest.mark.parametrize(
    ("text", "day", "districts"),
    [
        (TODAY, date(2026, 12, 28), ("Камінь-Каширський", "Ковельський")),
        (TOMORROW, date(2026, 12, 29), ("Луцький",)),
        (
            "1.1.2027 діятимуть обмеження тільки у Луцькому, Ковельському і Володимирському районах",
            date(2027, 1, 1),
            ("Луцький", "Ковельський", "Володимирський"),
        ),
        # The site mixes in Latin letters, here «i» and «c».
        (
            "28.12.2026 дiятимуть обмеження лише у Володимирcькому районi",
            date(2026, 12, 28),
            ("Володимирський",),
        ),
    ],
)
def test_a_notice_names_the_day_and_the_districts(
    text: str, day: date, districts: tuple[str, ...]
) -> None:
    assert parse_notice(text) == (day, districts)


@pytest.mark.parametrize(
    "text",
    [
        "Обмеження діють у Луцькому районі.",
        "28.12.2026 обмеження діють у Луцькому районі.",
        "28.12.2026 обмеження не діють лише у Луцькому районі.",
        "28.12.2026 без обмежень лише у Луцькому районі.",
        "28.12.2026 графіки скасовано лише у Луцькому районі.",
        "28.12.2026 обмеження діють у всіх районах, крім Луцького району.",
        "28.12.2026 з 16:00 обмеження діють лише у Луцькому районі.",
        "28.12.2026 обмеження діють лише у Луцькому районі до 16:00.",
        "28.12.2026 обмеження діють лише у Луцькому районі та у Ковельському районі.",
        "28.12.2026 обмеження діють лише у Луцькому районі, крім міста Луцьк.",
        "28.12.2026 обмеження діють лише у Рівненському районі.",
        "28.12.2026 та 29.12.2026 обмеження діють лише у Луцькому районі.",
        "28.12.2026 обмеження діють лише у Ковельському районі та місті Нововолинськ.",
        "28.12.2026 обмеження діють лише у Ковельському районі та у Нововолинській громаді.",
        "28.12.2026 обмеження лише у Ковельському районі не застосовуватимуться.",
        "28.12.2026 знято обмеження лише у Луцькому районі.",
        "28.12.2026 графіки діють по всій області, а обмеження лише у Ковельському районі.",
        "28.12.2026 обмеження лише у Ковельському районі, для інших районів області графіки діють.",
        "31.02.2026 обмеження діють лише у Луцькому районі.",
    ],
)
def test_anything_unclear_is_not_guessed(text: str) -> None:
    assert parse_notice(text) is None


async def imported(engine: Any, *snapshots: list[str] | None, now: datetime = NOW) -> Any:
    """What is stored after the Mac sent these notices one after another."""
    for notices in snapshots:
        raw = json.dumps({"rows": [], "notices": notices}).encode()
        await VoeOutages(engine).replace(parse_snapshot(raw).rows, now, parse_snapshot(raw).notices)
    return await SqlRepository(engine).cached_catalog(VOE_DISTRICTS_KEY)


async def test_todays_districts_outlive_the_notice_about_tomorrow(engine: Any) -> None:
    assert await imported(engine, [TODAY], [TOMORROW]) == (
        {
            "days": {
                "2026-12-28": ["Камінь-Каширський", "Ковельський"],
                "2026-12-29": ["Луцький"],
            },
            "unreadable": [],
        },
        NOW,
    )


async def test_districts_not_confirmed_for_an_hour_are_not_kept(engine: Any) -> None:
    await imported(engine, [TODAY])
    later = NOW + VOE_OUTAGES_MAX_AGE + timedelta(minutes=1)

    stored = await imported(engine, [TOMORROW], now=later)

    assert list(stored[0]["days"]) == ["2026-12-29"]


async def test_a_page_without_notices_means_every_district_again(engine: Any) -> None:
    assert await imported(engine, [TODAY], []) == ({"days": {}, "unreadable": []}, NOW)


async def test_an_unreadable_notice_may_replace_the_known_one(engine: Any) -> None:
    odd = "28.12.2026 обмеження діють у всіх районах."

    assert await imported(engine, [TODAY], [odd]) == ({"days": {}, "unreadable": [odd]}, NOW)


async def test_one_unreadable_notice_puts_the_others_in_doubt(engine: Any) -> None:
    odd = "28.12.2026 з 16:00 обмеження діють також у Луцькому районі."

    assert await imported(engine, [TODAY, odd]) == ({"days": {}, "unreadable": [odd]}, NOW)


async def test_a_notice_about_the_whole_oblast_contradicts_one_about_districts(engine: Any) -> None:
    whole = "28.12.2026 з 16:00 обмеження діють по всій області."

    assert await imported(engine, [TODAY, whole]) == ({"days": {}, "unreadable": [whole]}, NOW)


async def test_a_notice_about_the_whole_oblast_alone_is_a_plain_day(engine: Any) -> None:
    whole = "28.12.2026 будуть застосовуватись графіки погодинного відключення."

    assert await imported(engine, [TODAY], [whole]) == ({"days": {}, "unreadable": []}, NOW)


async def test_two_notices_about_one_day_add_up(engine: Any) -> None:
    more = "28.12.2026 обмеження діють лише у Луцькому та Ковельському районах."

    stored = await imported(engine, [TODAY, more])

    assert stored[0]["days"] == {"2026-12-28": ["Камінь-Каширський", "Ковельський", "Луцький"]}


async def test_a_withdrawn_notice_about_tomorrow_is_forgotten(engine: Any) -> None:
    stored = await imported(engine, [TODAY, TOMORROW], [TODAY])

    assert list(stored[0]["days"]) == ["2026-12-28"]


async def test_yesterdays_notice_still_up_keeps_nothing(engine: Any) -> None:
    stored = await imported(engine, [TODAY, TOMORROW])
    assert list(stored[0]["days"]) == ["2026-12-28", "2026-12-29"]

    stored = await imported(engine, [TODAY], now=NOW + timedelta(days=1))

    assert stored[0]["days"] == {}


async def test_past_days_are_dropped(engine: Any) -> None:
    await imported(engine, [TODAY])

    stored = await imported(engine, [TOMORROW], now=NOW + timedelta(days=1))

    assert list(stored[0]["days"]) == ["2026-12-29"]


async def test_an_unread_page_keeps_what_is_stored_and_its_age(engine: Any) -> None:
    before = await imported(engine, [TODAY])

    assert await imported(engine, None, now=NOW + timedelta(minutes=5)) == before


async def test_an_export_from_before_the_notices_is_still_accepted() -> None:
    assert parse_snapshot(b'{"rows": []}').notices is None


@pytest.mark.parametrize("notices", [["р" * 1001], ["район"] * 11, [""], "район"])
def test_oversized_notices_are_refused(notices: Any) -> None:
    with pytest.raises(OutagesImportRefused):
        parse_snapshot(json.dumps({"rows": [], "notices": notices}).encode())
