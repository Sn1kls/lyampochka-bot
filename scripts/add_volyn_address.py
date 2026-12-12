"""Add a Volyn address to a user by hand, e.g. one they sent as feedback. Dry run unless --commit.

Volyn's catalogue lives in our DB, so no API is called. The user gets no message: answer the
feedback with a Reply. Run on the server:
ssh <server> 'cd ~/lyampochka-bot && docker compose exec -T bot python - USER_ID Луцьк Шевченка 1' \
    < scripts/add_volyn_address.py
then once more with --commit at the end.
"""

import asyncio
import sys
from datetime import UTC, datetime

from poweron.adapters.db.repository import SqlRepository, create_engine
from poweron.adapters.db.voe_catalog import VoeCatalog
from poweron.config import Settings
from poweron.core.domain.models import Building, City, Street
from poweron.core.domain.providers import VOE_CACHE_PREFIX
from poweron.core.services.catalog import Catalog, find_by_name
from poweron.core.services.subscriptions import Subscriptions

LABEL = "Дім"


def pick[Item: (City, Street, Building)](kind: str, items: list[Item], name: str) -> Item:
    found = find_by_name(items, name) or (items[0] if len(items) == 1 else None)
    if found is None:
        sys.exit(f"{kind} {name!r}: not one match in {[item.name for item in items]}")
    return found


async def main(user_id: int, city_name: str, street_name: str, house: str, commit: bool) -> None:
    engine = create_engine(Settings(bot_token="unused").database_url)  # type: ignore[arg-type]
    repository = SqlRepository(engine)
    catalog = Catalog(repository, VoeCatalog(engine), cache_prefix=VOE_CACHE_PREFIX)
    subscriptions = Subscriptions(repository)
    now = datetime.now(UTC)
    try:
        existing = await subscriptions.of_user(user_id)
        print(f"user #{user_id} has: {[subscription.label for subscription in existing]}")
        city = pick("city", await catalog.find_cities(city_name, now), city_name)
        street = pick("street", await catalog.find_streets(city.id, street_name, now), street_name)
        building = pick("house", await catalog.buildings(city.id, street.id, now), house)
        subqueues = await catalog.subqueues(city.id, street.id, building)
        print(f"{city.name}, {street.name}, {building.name}: queues {subqueues}")
        if not commit:
            print("dry run: add --commit to save it")
            return
        added = await subscriptions.add(
            user_id, LABEL, city, street, building, subqueues, subqueues, now
        )
        print(f"added subscription #{added.id} {added.label!r}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    args = [arg for arg in sys.argv[1:] if arg != "--commit"]
    if len(args) != 4 or not args[0].isdigit():
        sys.exit("usage: add_volyn_address.py USER_ID CITY STREET HOUSE [--commit]")
    asyncio.run(main(int(args[0]), *args[1:], commit="--commit" in sys.argv))
