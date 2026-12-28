import asyncio
import logging
import signal
import sys
from datetime import timedelta
from importlib.metadata import version

from aiogram import Bot, Dispatcher

from poweron.adapters.db.repository import SqlRepository, create_engine, run_migrations
from poweron.adapters.db.voe_catalog import VoeCatalog
from poweron.adapters.db.voe_outages import VoeOutages
from poweron.adapters.healthcheck import HealthcheckPinger
from poweron.adapters.hoe_api.client import HoeClient
from poweron.adapters.krem_mirror.client import KremMirrorClient
from poweron.adapters.loe_api.client import LoeClient
from poweron.adapters.telegram.alerts import TelegramAdminAlerter
from poweron.adapters.telegram.backup import TelegramBackupSink
from poweron.adapters.telegram.bot import build_dispatcher, create_bot
from poweron.adapters.telegram.notifier import TelegramNotifier
from poweron.adapters.toe_api.client import ToeClient
from poweron.adapters.voe_api.client import VoeClient
from poweron.adapters.yasno_api.client import KYIV_CITY, KYIV_REGION, YasnoClient
from poweron.config import Settings
from poweron.core.domain.models import AlertKind
from poweron.core.domain.providers import (
    CEK,
    DNEM,
    DNIPRO,
    HOE,
    HOE_CACHE_PREFIX,
    KEM,
    KEM_CACHE_PREFIX,
    KREM,
    LOE,
    LOE_CACHE_PREFIX,
    TOE,
    VOE,
    VOE_CACHE_PREFIX,
    YASNO_CACHE_PREFIX,
)
from poweron.core.ports import CurrentOutageSource
from poweron.core.services.alerts import Alerts
from poweron.core.services.announcements import Announcements
from poweron.core.services.backups import Backups
from poweron.core.services.catalog import Catalog
from poweron.core.services.catalog_age import VoeCatalogAge
from poweron.core.services.current_outages import CurrentOutages
from poweron.core.services.districts import DistrictNoticesCheck
from poweron.core.services.feedback import Feedback
from poweron.core.services.groups import SubqueueChecker
from poweron.core.services.notifications import Notifications
from poweron.core.services.outage_pushes import OutagePushes
from poweron.core.services.outages_age import VoeOutagesAge
from poweron.core.services.planned_works import PlannedWorks
from poweron.core.services.polling import Polling, SchedulesByProvider
from poweron.core.services.reminders import Reminders
from poweron.core.services.schedules import Schedules
from poweron.core.services.status import Status, stale_after
from poweron.core.services.subscriptions import Subscriptions
from poweron.observability import init_sentry
from poweron.worker.runner import run_worker

logger = logging.getLogger(__name__)

ROLES = ("bot", "worker", "all")
STOP_RETRY_DELAY = 0.1


def main() -> None:
    role = sys.argv[1] if len(sys.argv) > 1 else "all"
    if role not in ROLES:
        sys.exit(f"usage: python -m poweron [{'|'.join(ROLES)}]")
    settings = Settings()  # values come from the environment
    logging.basicConfig(
        level=settings.log_level,
        format="ts=%(asctime)s level=%(levelname)s logger=%(name)s msg=%(message)s",
    )
    # httpx logs full request URLs at INFO, and those carry the user's street and building.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    init_sentry(settings)
    # Alembic runs its own event loop, so migrate before ours starts.
    run_migrations(settings.database_url)
    asyncio.run(run(role, settings))


async def run(role: str, settings: Settings) -> None:
    engine = create_engine(settings.database_url)
    repository = SqlRepository(engine)
    toe_client = ToeClient(settings.api_base, contact=settings.contact)
    voe_client = VoeClient(settings.voe_api_base)
    voe_catalog = VoeCatalog(engine)
    loe_client = LoeClient()
    hoe_client = HoeClient()
    krem_client = KremMirrorClient()
    voe_outages = VoeOutages(engine)
    outage_sources: dict[str, CurrentOutageSource] = {
        TOE: toe_client,
        VOE: voe_outages,
        LOE: loe_client,
        HOE: hoe_client,
    }
    bot = create_bot(settings.bot_token.get_secret_value())
    alerts = (
        None
        if settings.admin_chat_id is None
        else Alerts(TelegramAdminAlerter(bot, settings.admin_chat_id))
    )

    async def report_suspended(details: str) -> None:
        if alerts is not None:  # the client sends each one once a day, so no rate limit
            await alerts.send(AlertKind.SCHEDULE_SUSPENDED, details)

    yasno_client = YasnoClient(on_suspended=report_suspended)
    kyiv_client = YasnoClient(KYIV_REGION, on_suspended=report_suspended, http=yasno_client.http)
    heartbeat = (
        None
        if settings.healthcheck_url is None
        else HealthcheckPinger(settings.healthcheck_url.get_secret_value())
    )
    stop = asyncio.Event()
    _stop_on_signals(stop)
    try:
        async with asyncio.TaskGroup() as group:
            if role in ("bot", "all"):
                dispatcher = build_dispatcher(
                    Subscriptions(repository, alerts),
                    {
                        TOE: Catalog(repository, toe_client),
                        VOE: Catalog(repository, voe_catalog, cache_prefix=VOE_CACHE_PREFIX),
                        LOE: Catalog(repository, loe_client, cache_prefix=LOE_CACHE_PREFIX),
                        HOE: Catalog(repository, hoe_client, cache_prefix=HOE_CACHE_PREFIX),
                        DNIPRO: Catalog(repository, yasno_client, cache_prefix=YASNO_CACHE_PREFIX),
                        KEM: Catalog(
                            repository,
                            kyiv_client,
                            cache_prefix=KEM_CACHE_PREFIX,
                            only_city=KYIV_CITY,
                        ),
                    },
                    Schedules(repository),
                    Feedback(repository),
                    status=Status(
                        repository,
                        f"{version('poweron')} ({settings.git_sha})",
                        timedelta(seconds=settings.poll_interval_sec),
                    ),
                    admin_chat_id=settings.admin_chat_id,
                    outages=CurrentOutages(outage_sources, {VOE: voe_outages}),
                    router_pilot=settings.router_pilot,
                )
                polling_task = group.create_task(
                    dispatcher.start_polling(bot, handle_signals=False)
                )
                group.create_task(_stop_polling_on(stop, dispatcher, polling_task))
            if role in ("worker", "all"):
                notifications = Notifications(repository, {"telegram": TelegramNotifier(bot)})
                group.create_task(
                    run_worker(
                        Polling(
                            repository,
                            SchedulesByProvider(
                                {
                                    TOE: toe_client,
                                    VOE: voe_client,
                                    LOE: loe_client,
                                    HOE: hoe_client,
                                    DNEM: yasno_client,
                                    CEK: yasno_client,
                                    KEM: kyiv_client,
                                    KREM: krem_client,
                                }
                            ),
                            alerts,
                            stale_after=stale_after(timedelta(seconds=settings.poll_interval_sec)),
                        ),
                        notifications,
                        Reminders(repository, Schedules(repository)),
                        SubqueueChecker(
                            repository,
                            {
                                TOE: toe_client,
                                VOE: voe_catalog,
                                LOE: loe_client,
                                HOE: hoe_client,
                                DNEM: yasno_client,
                                CEK: yasno_client,
                                KEM: kyiv_client,
                            },
                            alerts,
                        ),
                        PlannedWorks(repository, toe_client, alerts),
                        OutagePushes(repository, outage_sources, alerts),
                        settings.poll_interval_sec,
                        stop,
                        heartbeat,
                        _backups(settings, repository, bot, alerts),
                        None if alerts is None else VoeCatalogAge(repository, alerts),
                        Announcements(repository),
                        None if alerts is None else VoeOutagesAge(repository, alerts),
                        None if alerts is None else DistrictNoticesCheck(repository, alerts),
                    )
                )
    finally:
        await toe_client.aclose()
        await voe_client.aclose()
        await loe_client.aclose()
        await hoe_client.aclose()
        await krem_client.aclose()
        await yasno_client.aclose()
        await bot.session.close()
        await engine.dispose()


def _backups(
    settings: Settings, repository: SqlRepository, bot: Bot, alerts: Alerts | None
) -> Backups | None:
    if settings.admin_chat_id is None or settings.backup_password is None:
        logger.info("daily backups are off: set ADMIN_CHAT_ID and BACKUP_PASSWORD to turn them on")
        return None
    if not settings.database_url.startswith("sqlite"):
        logger.info("daily backups are off: they are implemented for SQLite only")
        return None
    sink = TelegramBackupSink(
        bot, settings.admin_chat_id, settings.backup_password.get_secret_value()
    )
    return Backups(repository, sink, alerts)


def _stop_on_signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signal_number, stop.set)


async def _stop_polling_on(
    stop: asyncio.Event, dispatcher: Dispatcher, polling_task: asyncio.Task[None]
) -> None:
    await stop.wait()
    logger.info("stop requested")
    # A stop that arrives before polling has started raises; keep trying until it takes.
    while not polling_task.done():
        try:
            await dispatcher.stop_polling()
            return
        except RuntimeError:
            await asyncio.sleep(STOP_RETRY_DELAY)


if __name__ == "__main__":
    main()
