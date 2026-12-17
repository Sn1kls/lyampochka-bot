"""Live probe of the YASNO API for Kyiv city (docs/kyiv-notes.md).

The same API as Dnipropetrovsk's, so the helpers come from probe_dnipro.py: stdlib only,
sequential, at most one request per second, public addresses.

    uv run python scripts/probe_kyiv.py          # probe and save fixtures
    uv run python scripts/probe_kyiv.py --dry    # probe only
"""

from probe_dnipro import describe_schedule, first, get, save

REGION_ID, DSO = 25, 902  # «Київ» in YASNO's region list, DTEK Kyiv Grids
IDS = {"regionId": REGION_ID, "dsoId": DSO}
STREET_QUERY = "Хрещатик"


def main() -> None:
    print(f"schedule {DSO}")
    schedule = get(f"regions/{REGION_ID}/dsos/{DSO}/planned-outages")
    describe_schedule(DSO, schedule)
    # 60 groups make 27 KB: two are enough for the tests.
    save(f"yasno_planned_outages_{DSO}.json", {name: schedule[name] for name in ("1.1", "19.1")})
    print("cities (the region has none)")
    print(f"  {get('addresses/v2/cities', **IDS, query='')}")
    print("address")
    streets = get("addresses/v2/streets", **IDS, query=STREET_QUERY)
    street = first(streets, "street")
    houses = get("addresses/v2/houses", **IDS, streetId=street["id"], query="")
    save(f"yasno_streets_{DSO}.json", streets)
    save(f"yasno_houses_{DSO}.json", houses)
    for house in houses[:6]:
        group = get("addresses/v2/group", **IDS, streetId=street["id"], houseId=house["id"])
        print(f"  {street['value']} {house['value']} -> {group}")
    print("street names")
    for query in ("шевченка", "троєщина", "перемоги"):
        found = get("addresses/v2/streets", **IDS, query=query)
        print(f"  {query}: {len(found)} {[(item['id'], item['value']) for item in found]}")


if __name__ == "__main__":
    main()
