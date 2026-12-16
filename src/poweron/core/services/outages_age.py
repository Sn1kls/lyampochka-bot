from datetime import datetime

from poweron.core.domain.models import KYIV, AlertKind, is_night
from poweron.core.domain.providers import VOE_OUTAGES_MAX_AGE, VOE_OUTAGES_SNAPSHOT_KEY
from poweron.core.ports import Repository
from poweron.core.services.alerts import Alerts


class VoeOutagesAge:
    """Tells the admin once per gap that the Mac's Volyn outages snapshot stopped arriving;
    a gap at night waits for the morning."""

    def __init__(self, repository: Repository, alerts: Alerts) -> None:
        self._repository = repository
        self._alerts = alerts
        self._reported: datetime | None = None  # the last snapshot before the reported gap

    async def check(self, now: datetime) -> None:
        if is_night(now):
            return
        snapshot = await self._repository.cached_catalog(VOE_OUTAGES_SNAPSHOT_KEY)
        if snapshot is None:
            return
        _, fetched_at = snapshot
        if now - fetched_at <= VOE_OUTAGES_MAX_AGE or fetched_at == self._reported:
            return
        details = f"{fetched_at.astimezone(KYIV):%d.%m %H:%M}"
        if await self._alerts.send(AlertKind.VOE_OUTAGES_STALE, details) is not None:
            self._reported = fetched_at
