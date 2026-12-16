import asyncio
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import ColumnElement, Row, and_, delete, event, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from poweron.adapters.db.tables import (
    catalog_cache,
    delivery_targets,
    feedback_messages,
    identities,
    outbox,
    schedule_versions,
    subqueue_polls,
    subscription_subqueues,
    subscriptions,
    users,
)
from poweron.core.domain.models import (
    Address,
    Building,
    City,
    DeliveryTarget,
    FeedbackThread,
    MessageKind,
    OutboxMessage,
    QueuedMessage,
    ScheduleVersion,
    Street,
    Subscription,
)

logger = logging.getLogger(__name__)

MIGRATIONS = Path(__file__).parent / "migrations"
SQLITE_BUSY_TIMEOUT = 30.0


def create_engine(url: str) -> AsyncEngine:
    # The weekly Volyn catalogue import holds the write lock for several seconds on a small VM.
    connect_args = {"timeout": SQLITE_BUSY_TIMEOUT} if url.startswith("sqlite") else {}
    # Error messages would otherwise list the row values (addresses, chat ids), and errors
    # end up in the logs and in Sentry.
    engine = create_async_engine(url, connect_args=connect_args, hide_parameters=True)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def alembic_config(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", url)
    return config


def run_migrations(url: str) -> None:
    command.upgrade(alembic_config(url), "head")


def _enable_sqlite_foreign_keys(connection: Any, _record: Any) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


class SqlRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def register_user(
        self, provider: str, external_id: str, channel: str, address: str
    ) -> tuple[int, bool]:
        async with self._engine.begin() as connection:
            user_id = await connection.scalar(
                select(identities.c.user_id).where(
                    identities.c.provider == provider, identities.c.external_id == external_id
                )
            )
            created = user_id is None
            if user_id is None:
                user_id = await connection.scalar(users.insert().returning(users.c.id))
                await connection.execute(
                    identities.insert().values(
                        user_id=user_id, provider=provider, external_id=external_id
                    )
                )
            target = (
                await connection.execute(
                    select(delivery_targets.c.id, delivery_targets.c.user_id).where(
                        delivery_targets.c.channel == channel,
                        delivery_targets.c.address == address,
                    )
                )
            ).first()
            if target is None:
                await connection.execute(
                    delivery_targets.insert().values(
                        user_id=user_id, channel=channel, address=address
                    )
                )
            elif target.user_id == user_id:
                await connection.execute(
                    update(delivery_targets)
                    .where(delivery_targets.c.id == target.id)
                    .values(is_active=True)
                )
            else:
                logger.warning(
                    "delivery target on channel %s already belongs to another user; not rebinding",
                    channel,
                )
            return int(user_id), created

    async def find_user(self, provider: str, external_id: str) -> int | None:
        async with self._engine.connect() as connection:
            user_id: int | None = await connection.scalar(
                select(identities.c.user_id).where(
                    identities.c.provider == provider, identities.c.external_id == external_id
                )
            )
            return user_id

    async def add_subscription(
        self,
        user_id: int,
        label: str,
        city: City,
        street: Street,
        building: Building,
        subqueues: Sequence[str],
        tracked: Sequence[str],
        now: datetime,
    ) -> Subscription:
        async with self._engine.begin() as connection:
            subscription_id = await connection.scalar(
                subscriptions.insert()
                .values(
                    user_id=user_id,
                    label=label,
                    city_id=city.id,
                    city_name=city.name,
                    street_id=street.id,
                    street_name=street.name,
                    building_id=building.id,
                    building_name=building.name,
                    created_at=now,
                    cherg_checked_at=now,
                )
                .returning(subscriptions.c.id)
            )
            await _insert_subqueues(connection, subscription_id, subqueues, tracked)
            (subscription,) = await _load(connection, subscriptions.c.id == subscription_id)
            return subscription

    async def remove_subscription(self, user_id: int, subscription_id: int) -> bool:
        async with self._engine.begin() as connection:
            result = await connection.execute(
                delete(subscriptions).where(
                    subscriptions.c.id == subscription_id, subscriptions.c.user_id == user_id
                )
            )
            return result.rowcount > 0

    async def user_subscriptions(self, user_id: int) -> list[Subscription]:
        async with self._engine.connect() as connection:
            return await _load(connection, subscriptions.c.user_id == user_id)

    async def subscription(self, user_id: int, subscription_id: int) -> Subscription | None:
        async with self._engine.connect() as connection:
            found = await _load(
                connection,
                and_(subscriptions.c.id == subscription_id, subscriptions.c.user_id == user_id),
            )
            return found[0] if found else None

    async def delete_user(self, user_id: int) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(delete(users).where(users.c.id == user_id))

    async def all_subscriptions(self) -> list[Subscription]:
        async with self._engine.connect() as connection:
            return await _load(connection)

    async def update_settings(
        self, user_id: int, subscription_id: int, changes: Mapping[str, Any]
    ) -> None:
        if not changes:
            return
        async with self._engine.begin() as connection:
            await connection.execute(
                update(subscriptions)
                .where(subscriptions.c.id == subscription_id, subscriptions.c.user_id == user_id)
                .values(**changes)
            )

    async def set_queue_tracked(self, subscription_id: int, cherg_gpv: str, tracked: bool) -> bool:
        queues = subscription_subqueues
        condition = [queues.c.subscription_id == subscription_id, queues.c.cherg_gpv == cherg_gpv]
        if not tracked:
            # In the UPDATE itself, so two quick taps cannot untrack both queues.
            # ponytail: atomic under SQLite's single writer; Postgres needs a row lock here.
            other = queues.alias("other")
            condition.append(
                select(other.c.cherg_gpv)
                .where(
                    other.c.subscription_id == subscription_id,
                    other.c.notify,
                    other.c.cherg_gpv != cherg_gpv,
                )
                .exists()
            )
        async with self._engine.begin() as connection:
            result = await connection.execute(
                update(queues).where(*condition).values(notify=tracked)
            )
            return result.rowcount > 0

    async def stale_subscriptions(self, checked_before: datetime) -> list[Subscription]:
        async with self._engine.connect() as connection:
            return await _load(
                connection,
                or_(
                    subscriptions.c.cherg_checked_at.is_(None),
                    subscriptions.c.cherg_checked_at < checked_before,
                ),
            )

    async def mark_checked(self, subscription_id: int, now: datetime) -> None:
        async with self._engine.begin() as connection:
            await _set_checked(connection, subscription_id, now)

    async def replace_subqueues(
        self,
        subscription_id: int,
        subqueues: Sequence[str],
        tracked: Sequence[str],
        now: datetime,
        messages: list[OutboxMessage],
    ) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                delete(subscription_subqueues).where(
                    subscription_subqueues.c.subscription_id == subscription_id
                )
            )
            await _insert_subqueues(connection, subscription_id, subqueues, tracked)
            await _set_checked(connection, subscription_id, now)
            for message in messages:
                await _enqueue(connection, message)

    async def enqueue_messages(self, messages: list[OutboxMessage]) -> int:
        async with self._engine.begin() as connection:
            return sum([await _enqueue(connection, message) for message in messages])

    async def queued_keys(self, dedupe_keys: list[str]) -> set[str]:
        async with self._engine.connect() as connection:
            rows = await connection.scalars(
                select(outbox.c.dedupe_key).where(outbox.c.dedupe_key.in_(dedupe_keys))
            )
            return set(rows)

    async def last_version_at(self, cherg_gpv: str) -> datetime | None:
        async with self._engine.connect() as connection:
            fetched_at: datetime | None = await connection.scalar(
                select(func.max(schedule_versions.c.fetched_at)).where(
                    schedule_versions.c.cherg_gpv == cherg_gpv
                )
            )
            return fetched_at

    async def mark_polled(self, cherg_gpv: str, at: datetime) -> None:
        if await self._update_poll(cherg_gpv, at):
            return
        try:
            async with self._engine.begin() as connection:
                await connection.execute(
                    subqueue_polls.insert().values(cherg_gpv=cherg_gpv, polled_at=at)
                )
        except IntegrityError:  # a concurrent writer inserted the row first
            await self._update_poll(cherg_gpv, at)

    async def _update_poll(self, cherg_gpv: str, at: datetime) -> bool:
        async with self._engine.begin() as connection:
            result = await connection.execute(
                update(subqueue_polls)
                .where(subqueue_polls.c.cherg_gpv == cherg_gpv)
                .values(polled_at=at)
            )
            return result.rowcount > 0

    async def latest_schedule_day(self, cherg_gpv: str) -> date | None:
        async with self._engine.connect() as connection:
            day: date | None = await connection.scalar(
                select(func.max(schedule_versions.c.date_graph)).where(
                    schedule_versions.c.cherg_gpv == cherg_gpv
                )
            )
            return day

    async def polled_at(self, cherg_gpv: str) -> datetime | None:
        async with self._engine.connect() as connection:
            polled: datetime | None = await connection.scalar(
                select(subqueue_polls.c.polled_at).where(subqueue_polls.c.cherg_gpv == cherg_gpv)
            )
            return polled

    async def latest_version(self, cherg_gpv: str, day: date) -> ScheduleVersion | None:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(schedule_versions)
                    .where(
                        schedule_versions.c.cherg_gpv == cherg_gpv,
                        schedule_versions.c.date_graph == day,
                    )
                    .order_by(schedule_versions.c.fetched_at.desc())
                    .limit(1)
                )
            ).first()
            return None if row is None else _version(row)

    async def save_version(self, version: ScheduleVersion, messages: list[OutboxMessage]) -> None:
        async with self._engine.begin() as connection:
            same_version = and_(
                schedule_versions.c.cherg_gpv == version.cherg_gpv,
                schedule_versions.c.date_graph == version.day,
                schedule_versions.c.data_hash == version.data_hash,
            )
            existing = await connection.scalar(select(schedule_versions.c.id).where(same_version))
            if existing is None:
                await connection.execute(
                    schedule_versions.insert().values(
                        cherg_gpv=version.cherg_gpv,
                        date_graph=version.day,
                        date_create=version.created_at,
                        data_hash=version.data_hash,
                        slots=version.slots,
                        fetched_at=version.fetched_at,
                    )
                )
            else:
                await connection.execute(
                    update(schedule_versions)
                    .where(schedule_versions.c.id == existing)
                    .values(fetched_at=version.fetched_at, date_create=version.created_at)
                )
            for message in messages:
                await _enqueue(connection, message)

    async def due_messages(
        self, now: datetime, limit: int, max_attempts: int
    ) -> list[QueuedMessage]:
        async with self._engine.connect() as connection:
            result = await connection.execute(
                select(outbox)
                .where(
                    outbox.c.sent_at.is_(None),
                    outbox.c.attempts < max_attempts,
                    or_(outbox.c.next_attempt_at.is_(None), outbox.c.next_attempt_at <= now),
                )
                .order_by(outbox.c.id)
                .limit(limit)
            )
            return [_queued_message(row) for row in result]

    async def count_users(self) -> int:
        async with self._engine.connect() as connection:
            return await connection.scalar(select(func.count()).select_from(users)) or 0

    async def snapshot(self) -> bytes:
        if self._engine.dialect.name != "sqlite":
            raise NotImplementedError("snapshots are implemented for SQLite only")
        copy = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            async with self._engine.connect() as connection:
                driver = (await connection.get_raw_connection()).driver_connection
                if driver is None:
                    raise RuntimeError("the database connection is closed")
                # SQLite's online backup API: consistent even while the bot keeps writing.
                await driver.backup(copy)
            return await asyncio.to_thread(copy.serialize)
        finally:
            copy.close()

    async def user_ids_on(self, channel: str) -> list[int]:
        async with self._engine.connect() as connection:
            return list(
                await connection.scalars(
                    select(delivery_targets.c.user_id)
                    .where(delivery_targets.c.channel == channel, delivery_targets.c.is_active)
                    .distinct()
                    .order_by(delivery_targets.c.user_id)
                )
            )

    async def user_ids_without_address(
        self, channel: str, joined_after: datetime, joined_before: datetime
    ) -> list[int]:
        async with self._engine.connect() as connection:
            return list(
                await connection.scalars(
                    select(delivery_targets.c.user_id)
                    .join(users, users.c.id == delivery_targets.c.user_id)
                    .where(
                        delivery_targets.c.channel == channel,
                        delivery_targets.c.is_active,
                        users.c.created_at > joined_after,
                        users.c.created_at < joined_before,
                        ~select(subscriptions.c.id)
                        .where(subscriptions.c.user_id == users.c.id)
                        .exists(),
                    )
                    .distinct()
                    .order_by(delivery_targets.c.user_id)
                )
            )

    async def count_pending_messages(self, max_attempts: int) -> int:
        async with self._engine.connect() as connection:
            return (
                await connection.scalar(
                    select(func.count())
                    .select_from(outbox)
                    .where(outbox.c.sent_at.is_(None), outbox.c.attempts < max_attempts)
                )
                or 0
            )

    async def delivery_targets(self, user_id: int) -> list[DeliveryTarget]:
        async with self._engine.connect() as connection:
            result = await connection.execute(
                select(delivery_targets).where(
                    delivery_targets.c.user_id == user_id, delivery_targets.c.is_active
                )
            )
            return [DeliveryTarget(row.id, row.channel, row.address) for row in result]

    async def add_feedback_messages(
        self, user_id: int, source_message_id: int | None, refs: Sequence[str], now: datetime
    ) -> None:
        rows = [
            {
                "ref": ref,
                "user_id": user_id,
                "source_message_id": source_message_id,
                "created_at": now,
            }
            for ref in refs
        ]
        async with self._engine.begin() as connection:
            await connection.execute(feedback_messages.insert(), rows)

    async def feedback_thread(self, ref: str) -> FeedbackThread | None:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(
                    select(
                        feedback_messages.c.user_id, feedback_messages.c.source_message_id
                    ).where(feedback_messages.c.ref == ref)
                )
            ).first()
        return None if row is None else FeedbackThread(row.user_id, row.source_message_id)

    async def deactivate_target(self, target_id: int) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                update(delivery_targets)
                .where(delivery_targets.c.id == target_id)
                .values(is_active=False)
            )

    async def mark_sent(self, message_id: int, now: datetime) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                update(outbox).where(outbox.c.id == message_id).values(sent_at=now)
            )

    async def mark_failed(self, message_id: int, error: str, retry_at: datetime) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                update(outbox)
                .where(outbox.c.id == message_id)
                .values(
                    attempts=outbox.c.attempts + 1,
                    last_error=error[:1000],
                    next_attempt_at=retry_at,
                )
            )

    async def cached_catalog(self, key: str) -> tuple[Any, datetime] | None:
        async with self._engine.connect() as connection:
            row = (
                await connection.execute(select(catalog_cache).where(catalog_cache.c.key == key))
            ).first()
            return None if row is None else (row.value, row.fetched_at)

    async def store_catalog(self, key: str, value: Any, now: datetime) -> None:
        if await self._update_catalog(key, value, now):
            return
        try:
            async with self._engine.begin() as connection:
                await connection.execute(
                    catalog_cache.insert().values(key=key, value=value, fetched_at=now)
                )
        except IntegrityError:  # a concurrent writer inserted the key first
            await self._update_catalog(key, value, now)

    async def _update_catalog(self, key: str, value: Any, now: datetime) -> bool:
        async with self._engine.begin() as connection:
            result = await connection.execute(
                update(catalog_cache)
                .where(catalog_cache.c.key == key)
                .values(value=value, fetched_at=now)
            )
            return result.rowcount > 0


async def _set_checked(connection: AsyncConnection, subscription_id: int, now: datetime) -> None:
    await connection.execute(
        update(subscriptions)
        .where(subscriptions.c.id == subscription_id)
        .values(cherg_checked_at=now)
    )


async def _insert_subqueues(
    connection: AsyncConnection,
    subscription_id: int,
    subqueues: Sequence[str],
    tracked: Sequence[str],
) -> None:
    await connection.execute(
        subscription_subqueues.insert(),
        [
            {
                "subscription_id": subscription_id,
                "cherg_gpv": cherg_gpv,
                "notify": cherg_gpv in tracked,
            }
            for cherg_gpv in set(subqueues)
        ],
    )


async def _enqueue(connection: AsyncConnection, message: OutboxMessage) -> bool:
    duplicate = await connection.scalar(
        select(func.count()).where(outbox.c.dedupe_key == message.dedupe_key)
    )
    if duplicate:
        return False
    await connection.execute(
        outbox.insert().values(
            user_id=message.user_id,
            kind=message.kind,
            payload=message.payload,
            dedupe_key=message.dedupe_key,
        )
    )
    return True


async def _load(
    connection: AsyncConnection, condition: ColumnElement[bool] | None = None
) -> list[Subscription]:
    query = select(subscriptions).order_by(subscriptions.c.id)
    if condition is not None:
        query = query.where(condition)
    rows = (await connection.execute(query)).all()
    queues: dict[int, list[Row[Any]]] = {row.id: [] for row in rows}
    queue_rows = await connection.execute(
        select(subscription_subqueues)
        .where(subscription_subqueues.c.subscription_id.in_(queues))
        .order_by(subscription_subqueues.c.notify.desc(), subscription_subqueues.c.cherg_gpv)
    )
    for queue_row in queue_rows:
        queues[queue_row.subscription_id].append(queue_row)
    return [_subscription(row, queues[row.id]) for row in rows]


def _subscription(row: Row[Any], queue_rows: list[Row[Any]]) -> Subscription:
    return Subscription(
        id=row.id,
        user_id=row.user_id,
        label=row.label,
        address=Address(row.city_id, row.street_id, row.building_name),
        city_name=row.city_name,
        street_name=row.street_name,
        building_id=row.building_id,
        subqueues=tuple(queue.cherg_gpv for queue in queue_rows),
        tracked_subqueues=tuple(queue.cherg_gpv for queue in queue_rows if queue.notify),
        notify_on_update=row.notify_on_update,
        remind_before_off_min=row.remind_before_off_min,
        remind_before_on_min=row.remind_before_on_min,
        created_at=row.created_at,
        remind_exact=row.remind_exact,
        watch_router=row.watch_router,
        on_powerbank_since=row.on_powerbank_since,
    )


def _version(row: Row[Any]) -> ScheduleVersion:
    return ScheduleVersion(
        cherg_gpv=row.cherg_gpv,
        day=row.date_graph,
        created_at=row.date_create,
        data_hash=row.data_hash,
        slots=row.slots,
        fetched_at=row.fetched_at,
    )


def _queued_message(row: Row[Any]) -> QueuedMessage:
    message = OutboxMessage(
        user_id=row.user_id,
        kind=MessageKind(row.kind),
        payload=row.payload,
        dedupe_key=row.dedupe_key,
    )
    return QueuedMessage(id=row.id, attempts=row.attempts, message=message)
