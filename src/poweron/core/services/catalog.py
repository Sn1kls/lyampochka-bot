import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, timedelta

from poweron.core.domain.models import Building, City, Street
from poweron.core.domain.text import normalise
from poweron.core.ports import (
    CatalogSource,
    Repository,
    SearchCatalogSource,
    SourceError,
    StreetSearchCatalogSource,
)

CACHE_TTL = timedelta(hours=24)
FAILED_REFRESH_BACKOFF = timedelta(minutes=5)


class Catalog:
    def __init__(
        self,
        repository: Repository,
        source: CatalogSource | SearchCatalogSource | StreetSearchCatalogSource,
        *,
        cache_prefix: str = "",
        only_city: City | None = None,
    ) -> None:
        """`cache_prefix` keeps each oblenergo's cached lists apart (their ids overlap).

        `only_city` is set for a region that is one city: nobody needs to be asked for it.
        """
        self.only_city = only_city
        self._repository = repository
        self._source = source
        # Decided once: a source lists everything, searches everything, or searches settlements
        # and streets but lists a street's buildings.
        self._searched: SearchCatalogSource | None = None
        self._street_searched: StreetSearchCatalogSource | None = None
        self._listed: CatalogSource | None = None
        if isinstance(source, SearchCatalogSource):
            self._searched = source
        elif isinstance(source, StreetSearchCatalogSource):
            self._street_searched = source
        else:
            self._listed = source
        self._cache_prefix = cache_prefix
        self._failed_refresh_at: dict[str, datetime] = {}

    @property
    def asks_building_number(self) -> bool:
        """A searched catalogue cannot list a street's buildings: the user types the number."""
        return self._searched is not None

    async def find_cities(self, query: str, now: datetime) -> list[City]:
        if self._street_searched is not None:  # searched live, never cached
            return _search(await self._street_searched.search_cities(query), query)
        source = self._searched or self._list_source()
        return _search(await self._cached("cities", City, source.cities, now), query)

    async def find_streets(self, city_id: int, query: str, now: datetime) -> list[Street]:
        searched = self._searched or self._street_searched
        if searched is not None:
            return _search(await searched.search_streets(city_id, query), query)
        listed = self._list_source()
        streets = await self._cached(
            f"streets:{city_id}", Street, lambda: listed.streets(city_id), now
        )
        return _search(streets, query)

    async def buildings(self, city_id: int, street_id: int, now: datetime) -> list[Building]:
        """In house number order: sources list them as their records go (LOE by account)."""
        listed = self._street_searched or self._list_source()
        buildings = await self._cached(
            f"buildings:{city_id}:{street_id}",
            Building,
            lambda: listed.buildings(city_id, street_id),
            now,
        )
        return _in_house_order(buildings)

    async def find_buildings(
        self, city_id: int, street_id: int, query: str, now: datetime
    ) -> list[Building]:
        """Houses whose number holds what the user typed; only for `asks_building_number`."""
        if self._searched is None:
            raise TypeError("a listed catalogue has no building search: use buildings")
        return _in_house_order(await self._searched.search_buildings(city_id, street_id, query))

    async def subqueues(self, city_id: int, street_id: int, building: Building) -> list[str]:
        """All subqueues of the building; empty when schedules do not apply to it."""
        asked = self._searched or self._street_searched
        if asked is not None:
            return await asked.building_subqueues(city_id, street_id, building.name)
        if building.cherg_gpv is None:
            return []
        found = await self._source.building_subqueues(city_id, street_id, building.name)
        return found or [building.cherg_gpv]

    def _list_source(self) -> CatalogSource:
        if self._listed is None:
            raise TypeError("a searched catalogue has no lists: use the find_ methods")
        return self._listed

    async def _cached[Item: (City, Street, Building)](
        self,
        key: str,
        item_type: Callable[..., Item],
        fetch: Callable[[], Awaitable[list[Item]]],
        now: datetime,
    ) -> list[Item]:
        key = self._cache_prefix + key
        cached = await self._repository.cached_catalog(key)
        if cached is not None:
            stored, fetched_at = cached
            cached_items = [item_type(**fields) for fields in stored]
            if now - fetched_at < CACHE_TTL:
                return cached_items
            failed_at = self._failed_refresh_at.get(key)
            if failed_at is not None and now - failed_at < FAILED_REFRESH_BACKOFF:
                return cached_items
        try:
            items = await fetch()
        except SourceError:
            if cached is None:
                raise
            self._failed_refresh_at[key] = now
            return cached_items
        self._failed_refresh_at.pop(key, None)
        await self._repository.store_catalog(key, [asdict(item) for item in items], now)
        return items


def find_by_name[Item: (City, Street, Building)](items: list[Item], text: str) -> Item | None:
    """The item whose name is exactly what the user typed, if there is exactly one."""
    wanted = normalise(text)
    matches = [item for item in items if normalise(item.name) == wanted]
    return matches[0] if len(matches) == 1 else None


def _search[Item: (City, Street)](items: list[Item], query: str) -> list[Item]:
    wanted = normalise(query)
    if not wanted:
        return []
    words = set(wanted.split())
    matches = []
    for item in items:
        name = normalise(item.name)
        name_words = set(name.split())
        # In any order: «Лесі Українки» finds Kyiv's «Українки Лесі».
        # Or every word of the name was typed: «Степана Бандери» finds Volyn's «Бандери».
        if all(word in name for word in words) or name_words and name_words <= words:
            matches.append((name, item))
    matches.sort(key=lambda match: (not match[0].startswith(wanted), match[0]))
    return [item for _, item in matches]


def _in_house_order(buildings: list[Building]) -> list[Building]:
    return sorted(buildings, key=lambda building: _house_number_key(building.name))


def _house_number_key(name: str) -> list[int | str]:
    """«10/2» after «7», «133-А» after «133»: digit runs compare as numbers."""
    # A captured split puts text at even and digits at odd positions: never int vs str.
    return [
        int(part) if position % 2 else part
        for position, part in enumerate(re.split(r"(\d+)", normalise(name)))
    ]
