import gzip
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event

from poweron.adapters.db.repository import SqlRepository, create_engine
from poweron.adapters.db.tables import catalog_cache
from poweron.adapters.db.voe_catalog import (
    CatalogImportRefused,
    CatalogRow,
    VoeCatalog,
    parse_export,
)
from poweron.core.domain.models import Building
from poweron.core.domain.providers import VOE_CACHE_PREFIX, VOE_CATALOG_IMPORTED_KEY
from poweron.core.services.catalog import Catalog
from tests.services.conftest import NOW

ROWS = [
    CatalogRow("Луцький", "Ківерці", "Незалежності", "19", "6.1"),
    CatalogRow("Луцький", "Ківерці", "Незалежності", "20", "6.1"),
    CatalogRow("Луцький", "Ківерці", "Незалежності", "20", "2.2"),
    CatalogRow("Луцький", "Ківерці", "Незалежності", "21", None),
    CatalogRow("Луцький", "Ківерці", "Незалежності", "21", "3.1"),
    CatalogRow("Луцький", "Ківерці", "Незалежності", "22", None),
    CatalogRow("Луцький", "Ківерці", "Шевченка", "1", "1.1"),
    CatalogRow("Ковельський", "Ківерці", "Шевченка", "1", "4.2"),
]


def export(rows: list[Any]) -> bytes:
    lines = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    return gzip.compress(lines.encode())


@pytest.fixture
async def catalog(database_url: str) -> AsyncIterator[VoeCatalog]:
    engine = create_engine(database_url)
    yield VoeCatalog(engine)
    await engine.dispose()


async def kivertsi_nezalezhnosti(catalog: VoeCatalog) -> tuple[int, int]:
    [city] = [city for city in await catalog.cities() if city.otg_name == "Луцький р-н"]
    [street] = [
        street for street in await catalog.streets(city.id) if street.name == "Незалежності"
    ]
    return city.id, street.id


def test_parse_export_reads_the_export_format() -> None:
    parsed = parse_export(export([["Луцький", "Ківерці", "Незалежності", "19", "6.1"]]))

    assert parsed == ([CatalogRow("Луцький", "Ківерці", "Незалежності", "19", "6.1")], 0)


def test_a_row_with_an_odd_name_is_skipped_not_fatal() -> None:
    good = ["Луцький", "Ківерці", "Незалежності", "19", None]
    rows, skipped = parse_export(
        export(
            [good, ["Луцький", "Бахів", "", "1", "1.1"], ["Луцький", "Бахів", "x", "y" * 65, None]]
        )
    )

    assert (len(rows), skipped) == (1, 2)


def test_a_gzip_bomb_is_refused_without_inflating_it() -> None:
    bomb = gzip.compress(b"[" + b" " * 10_000)  # one endless line

    with pytest.raises(CatalogImportRefused, match="too large"):
        parse_export(bomb)


_GOOD = gzip.compress(b'["a", "b", "c", "1", null]\n' * 100)
CORRUPT_GZIP = _GOOD[:15] + bytes(byte ^ 0xFF for byte in _GOOD[15:40]) + _GOOD[40:]


@pytest.mark.parametrize(
    "broken",
    [
        b"not gzip",
        CORRUPT_GZIP,
        gzip.compress(b"not json"),
        gzip.compress(b""),
        export([{"rows": []}]),
        export([["Луцький", "Ківерці", "Незалежності", "19"]]),
        export([["Луцький", "Ківерці", "Незалежності", "19", "7.1"]]),
        export([["Луцький", "", "Незалежності", "19", "6.1"]]),  # nothing left after skipping
    ],
)
def test_parse_export_refuses_a_malformed_file(broken: bytes) -> None:
    with pytest.raises(CatalogImportRefused):
        parse_export(broken)


async def test_same_named_settlements_of_two_districts_stay_apart(catalog: VoeCatalog) -> None:
    await catalog.replace(ROWS, NOW)

    cities = sorted((city.name, city.otg_name) for city in await catalog.cities())

    assert cities == [("Ківерці", "Ковельський р-н"), ("Ківерці", "Луцький р-н")]


async def test_buildings_carry_their_namespaced_queues(catalog: VoeCatalog) -> None:
    await catalog.replace(ROWS, NOW)
    city_id, street_id = await kivertsi_nezalezhnosti(catalog)

    buildings = {
        building.name: building for building in await catalog.buildings(city_id, street_id)
    }

    assert buildings["19"].cherg_gpv == "voe:6.1"
    assert buildings["22"].cherg_gpv is None  # «Не залучено»
    assert await catalog.building_subqueues(city_id, street_id, "20") == ["voe:2.2", "voe:6.1"]
    # «Не залучено» in one row and a queue in another: the building is in that queue.
    assert await catalog.building_subqueues(city_id, street_id, "21") == ["voe:3.1"]
    assert await catalog.building_subqueues(city_id, street_id, "99") == []


async def test_ids_survive_a_reimport(catalog: VoeCatalog) -> None:
    await catalog.replace(ROWS, NOW)
    before = await kivertsi_nezalezhnosti(catalog)
    [building] = [b for b in await catalog.buildings(*before) if b.name == "19"]

    await catalog.replace(list(reversed(ROWS)), NOW)

    assert await kivertsi_nezalezhnosti(catalog) == before
    assert Building(building.id, "19", "voe:6.1") in await catalog.buildings(*before)


async def test_a_reimport_replaces_rows_and_counts_changed_buildings(
    catalog: VoeCatalog, repository: SqlRepository
) -> None:
    first = await catalog.replace(ROWS, NOW)
    moved = [*ROWS[1:], CatalogRow("Луцький", "Ківерці", "Незалежності", "19", "5.2")]
    second = await catalog.replace(moved, NOW)

    assert (first.buildings, first.previous_buildings, first.changed) == (6, 0, 6)
    assert (second.buildings, second.previous_buildings, second.changed) == (6, 6, 1)
    city_id, street_id = await kivertsi_nezalezhnosti(catalog)
    assert await catalog.building_subqueues(city_id, street_id, "19") == ["voe:5.2"]
    cached = await repository.cached_catalog(VOE_CATALOG_IMPORTED_KEY)
    assert cached is not None and cached[1] == NOW


async def test_a_reimport_drops_the_cached_volyn_lists(
    catalog: VoeCatalog, repository: SqlRepository
) -> None:
    await repository.store_catalog("voe:cities", [], NOW)
    await repository.store_catalog("cities", [{"id": 1}], NOW)

    await catalog.replace(ROWS, NOW)

    assert await repository.cached_catalog("voe:cities") is None
    assert await repository.cached_catalog("cities") is not None


async def test_a_city_search_never_scans_the_buildings(
    database_url: str, repository: SqlRepository
) -> None:
    """The scan reads the whole table from a cold disk: up to 19 s in production."""
    engine = create_engine(database_url)
    source = VoeCatalog(engine)
    await source.replace(ROWS, NOW)
    statements: list[str] = []
    event.listen(
        engine.sync_engine,
        "before_cursor_execute",
        lambda _connection, _cursor, statement, *_rest: statements.append(statement),
    )

    cities = await Catalog(repository, source, cache_prefix=VOE_CACHE_PREFIX).find_cities(
        "ківерці", NOW + timedelta(days=2)
    )
    await engine.dispose()

    assert [city.otg_name for city in cities] == ["Ковельський р-н", "Луцький р-н"]
    assert statements
    assert not [statement for statement in statements if "voe_buildings" in statement]


async def test_cities_of_a_catalogue_imported_before_the_stored_list(catalog: VoeCatalog) -> None:
    await catalog.replace(ROWS, NOW)
    stored = await catalog.cities()
    async with catalog._engine.begin() as connection:
        await connection.execute(delete(catalog_cache))

    found = await catalog.cities()

    assert len(found) == 2
    assert set(found) == set(stored)


async def test_a_much_smaller_export_is_refused_unless_forced(catalog: VoeCatalog) -> None:
    await catalog.replace(ROWS, NOW)

    with pytest.raises(CatalogImportRefused):
        await catalog.replace(ROWS[:1], NOW)
    street = await kivertsi_nezalezhnosti(catalog)
    assert len(await catalog.buildings(*street)) == 4

    await catalog.replace(ROWS[:1], NOW, force=True)
    assert [building.name for building in await catalog.buildings(*street)] == ["19"]
