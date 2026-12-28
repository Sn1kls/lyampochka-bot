"""Which oblenergo a subqueue belongs to.

Ternopil subqueues keep their plain keys ("4.1"), so stored data needs no migration;
other providers' subqueues are namespaced ("voe:6.1").
"""

from datetime import timedelta

TOE = "toe"
VOE = "voe"
LOE = "loe"
HOE = "hoe"
KEM = "kem"  # Kyiv city
KREM = "krem"  # Kyiv oblast
# Dnipropetrovsk oblast has two operators whose group names collide, so each is a provider.
DNEM = "dnem"
CEK = "cek"
# The region button and catalogue shared by both Dnipropetrovsk operators.
DNIPRO = "dnipro"
# catalog_cache keys of YASNO's merged city list (Dnipropetrovsk).
YASNO_CACHE_PREFIX = "yasno:"
KEM_CACHE_PREFIX = "kem:"
LOE_CACHE_PREFIX = "loe:"
# catalog_cache keys of the Khmelnytskyi houses lists (settlements and streets are searched).
HOE_CACHE_PREFIX = "hoe:"
# catalog_cache keys of the Volyn lists; every import clears them.
VOE_CACHE_PREFIX = "voe:"
# The catalog_cache row whose `fetched_at` is the last Volyn catalogue import.
VOE_CATALOG_IMPORTED_KEY = VOE_CACHE_PREFIX + "imported"
# [[settlement id, name, district], …], written by every import: listing them from the 258k
# buildings reads the whole table, up to 19 s from a cold disk.
VOE_SETTLEMENTS_KEY = VOE_CACHE_PREFIX + "settlements"
# Like VOE_CATALOG_IMPORTED_KEY, for the outages snapshot. Not under "voe:": the weekly catalogue
# import clears every key with that prefix.
VOE_OUTAGES_SNAPSHOT_KEY = "voe_outages:snapshot"
# {"days": {ISO day: [district, …]}, "unreadable": [text, …]}: the only districts where that
# day's schedule applies, and the notices about districts we could not read.
VOE_DISTRICTS_KEY = "voe_outages:districts"
# The Mac sends a snapshot every 5 minutes; one this old means it is asleep or offline.
VOE_OUTAGES_MAX_AGE = timedelta(hours=1)


# Providers that share a region; every other provider is a region of its own.
REGION_OF = {DNEM: DNIPRO, CEK: DNIPRO}


def region_of(provider: str) -> str:
    return REGION_OF.get(provider, provider)


def provider_of(cherg_gpv: str) -> str:
    prefix, separator, _ = cherg_gpv.partition(":")
    return prefix if separator else TOE


def plain_subqueue(cherg_gpv: str) -> str:
    """The subqueue as the oblenergo writes it, for display."""
    return cherg_gpv.partition(":")[2] or cherg_gpv


def scoped_subqueue(provider: str, plain: str) -> str:
    return plain if provider == TOE else f"{provider}:{plain}"


def _queues(provider: str, groups: int, halves: int = 2) -> tuple[str, ...]:
    return tuple(
        scoped_subqueue(provider, f"{group}.{half}")
        for group in range(1, groups + 1)
        for half in range(1, halves + 1)
    )


# Queues a user may pick by hand. No Ternopil: its API gives a schedule only for a real address,
# and some of its queues differ only by a suffix people never see («4.2» and «4.2#Пд»).
_QUEUES_OF_REGION = {
    VOE: _queues(VOE, 6),
    LOE: _queues(LOE, 6),
    HOE: _queues(HOE, 6),
    KREM: _queues(KREM, 6),
    KEM: _queues(KEM, 60, halves=1),
    DNIPRO: _queues(DNEM, 18, halves=1) + _queues(CEK, 6),
}


def queues_of(region: str) -> tuple[str, ...]:
    return _QUEUES_OF_REGION.get(region, ())
