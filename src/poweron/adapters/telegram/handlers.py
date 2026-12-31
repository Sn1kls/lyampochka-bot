import asyncio
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, ExceptionTypeFilter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    ReplyParameters,
    TelegramObject,
    User,
)

from poweron.core.domain.models import (
    KYIV,
    Building,
    City,
    FeedbackThread,
    Street,
    Subscription,
)
from poweron.core.domain.providers import TOE, plain_subqueue, queues_of
from poweron.core.ports import SourceError
from poweron.core.services.catalog import Catalog, find_by_name
from poweron.core.services.current_outages import CurrentOutages
from poweron.core.services.feedback import Feedback
from poweron.core.services.schedules import Schedules
from poweron.core.services.status import Status
from poweron.core.services.subscriptions import (
    AddressAlreadyAdded,
    LastTrackedQueue,
    Subscriptions,
)

from . import keyboards, texts
from .middleware import KnownUser, alert
from .notifier import message_ref
from .render import (
    queue_name,
    region_place,
    render_address,
    render_address_or_queue,
    render_ask_queue,
    render_confirm,
    render_current_outage,
    render_day,
    render_feedback_header,
    render_limits,
    render_list,
    render_next,
    render_no_schedule_for_address,
    render_router,
    render_settings,
    render_status,
    subqueue_label,
)

logger = logging.getLogger(__name__)
router = Router(name="telegram")
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
router.message.outer_middleware(KnownUser())
router.callback_query.outer_middleware(KnownUser())

NOT_MODIFIED = "message is not modified"
# An album arrives as separate updates handled concurrently; its parts are collected this long.
ALBUM_WAIT = 1.0
# Room for the «💬 Відповідь розробника» heading within Telegram's 4096 characters.
REPLY_MAX_LENGTH = 4000


class FeedbackFlow(StatesGroup):
    waiting = State()


class RenameFlow(StatesGroup):
    waiting = State()


class AddFlow(StatesGroup):
    region = State()
    address_or_queue = State()
    region_queue = State()  # instead of the address
    city = State()
    street = State()
    building = State()
    queues = State()
    confirm = State()


def _now() -> datetime:
    return datetime.now(UTC)


async def _show_settings(target: Message | CallbackQuery, subscription: Subscription) -> None:
    await _respond(target, render_settings(subscription), keyboards.settings_keyboard(subscription))


async def _show_router(target: Message | CallbackQuery, subscription: Subscription) -> None:
    now = _now()
    await _respond(
        target, render_router(subscription, now), keyboards.router_keyboard(subscription, now)
    )


async def _respond(
    event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None
) -> None:
    if isinstance(event, Message):
        await event.answer(text, reply_markup=markup)
        return
    await event.answer()  # stop the button spinner before the slower edit
    if isinstance(event.message, Message):
        try:
            await event.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as error:
            # the same button pressed twice edits to identical text
            if NOT_MODIFIED not in error.message:
                raise


async def _reset(state: FSMContext) -> None:
    """Leaves the wizard but keeps its search counter, so buttons of a finished wizard stay stale."""
    generation = (await state.get_data()).get("generation", 0)
    await state.set_data({"generation": generation})
    await state.set_state(None)


async def leave_wizard_on_menu_button(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    if isinstance(event, Message) and event.text in keyboards.MENU_LABELS:
        await _reset(data["state"])
    return await handler(event, data)


router.message.outer_middleware(leave_wizard_on_menu_button)


async def _finish(
    callback: CallbackQuery, text: str, keyboard: ReplyKeyboardMarkup | ReplyKeyboardRemove
) -> None:
    """A reply keyboard can only come with a new message, so the inline one is closed instead."""
    await callback.answer()
    if isinstance(callback.message, Message):
        with suppress(TelegramBadRequest):
            await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(text, reply_markup=keyboard)


@router.errors(ExceptionTypeFilter(SourceError))
async def on_source_error(event: ErrorEvent) -> None:
    update = event.update
    if update.message is not None:
        await update.message.answer(texts.SOURCE_DOWN)
    elif update.callback_query is not None:
        await alert(update.callback_query, texts.SOURCE_DOWN)


@router.message(Command("start"))
async def start(
    message: Message, event_from_user: User, state: FSMContext, subscriptions: Subscriptions
) -> None:
    await _reset(state)
    user_id = await subscriptions.register(
        "telegram",
        str(event_from_user.id),
        "telegram",
        str(message.chat.id),
        display_name(event_from_user),
        now=_now(),
    )
    await message.answer(texts.GREETING, reply_markup=keyboards.menu_keyboard())
    if not await subscriptions.of_user(user_id):
        await message.answer(texts.ADD_FIRST, reply_markup=keyboards.actions_keyboard("add"))


def display_name(user: User) -> str:
    return f"{user.full_name} @{user.username}" if user.username else user.full_name


@router.message(Command("help"))
@router.message(F.text == texts.MENU_HELP)
async def help_(message: Message) -> None:
    await message.answer(texts.HELP)


@router.message(Command("list"))
@router.message(F.text == texts.MENU_LIST)
async def list_(message: Message, user_id: int, subscriptions: Subscriptions) -> None:
    items = await subscriptions.of_user(user_id)
    if items:
        await message.answer(
            render_list(items), reply_markup=keyboards.actions_keyboard("add", "remove")
        )
    else:
        await _no_subscriptions(message)


async def _no_subscriptions(message: Message) -> None:
    await message.answer(texts.NO_SUBSCRIPTIONS, reply_markup=keyboards.actions_keyboard("add"))


@router.message(Command("schedule"))
@router.message(F.text == texts.MENU_SCHEDULE)
async def schedule(message: Message, user_id: int, subscriptions: Subscriptions) -> None:
    async def ask_day(subscription: Subscription) -> None:
        await message.answer(texts.CHOOSE_DAY, reply_markup=keyboards.day_keyboard(subscription))

    await _choose_subscription(message, user_id, subscriptions, "schedule", ask_day)


@router.message(Command("next"))
@router.message(F.text == texts.MENU_NEXT)
async def next_(
    message: Message,
    user_id: int,
    subscriptions: Subscriptions,
    schedules: Schedules,
    outages: CurrentOutages | None,
) -> None:
    async def answer_next(subscription: Subscription) -> None:
        await message.answer(
            await _next_text(schedules, outages, subscription),
            reply_markup=keyboards.outages_keyboard(subscription.provider),
        )

    await _choose_subscription(message, user_id, subscriptions, "next", answer_next)


@router.message(Command("remove"))
@router.message(F.text == texts.MENU_REMOVE)
async def remove(message: Message, user_id: int, subscriptions: Subscriptions) -> None:
    await _choose_subscription(
        message, user_id, subscriptions, "remove", prompt=texts.REMOVE_PROMPT
    )


@router.message(Command("settings"))
@router.message(F.text == texts.MENU_SETTINGS)
async def settings(message: Message, user_id: int, subscriptions: Subscriptions) -> None:
    async def show_settings(subscription: Subscription) -> None:
        await _show_settings(message, subscription)

    await _choose_subscription(message, user_id, subscriptions, "settings", show_settings)


@router.message(Command("router"))
async def router_(
    message: Message, user_id: int, subscriptions: Subscriptions, router_pilot: frozenset[int]
) -> None:
    if message.chat.id not in router_pilot:
        return
    await _choose_subscription(
        message,
        user_id,
        subscriptions,
        "router",
        lambda subscription: _show_router(message, subscription),
    )


@router.message(Command("status"))
async def show_status(message: Message, status: Status | None, admin_chat_id: int | None) -> None:
    if status is None or message.chat.id != admin_chat_id:
        return
    await message.answer(render_status(await status.report(), _now()))


async def reply_to_feedback(
    message: Message, admin_chat_id: int | None, feedback: Feedback
) -> dict[str, FeedbackThread] | bool:
    """Matches the admin's Reply to a feedback copy, found by message id and never by its text."""
    replied = message.reply_to_message
    if message.chat.id != admin_chat_id or replied is None:
        return False
    thread = await feedback.thread(message_ref(replied.chat.id, replied.message_id))
    return False if thread is None else {"thread": thread}


@router.message(reply_to_feedback)
async def admin_reply(message: Message, thread: FeedbackThread, feedback: Feedback) -> None:
    if not message.text:
        await message.answer(texts.FEEDBACK_REPLY_TEXT_ONLY)
        return
    if len(message.text) > REPLY_MAX_LENGTH:
        await message.answer(texts.FEEDBACK_REPLY_TOO_LONG.format(limit=REPLY_MAX_LENGTH))
        return
    delivered = await feedback.reply(
        thread, message.text, message_ref(message.chat.id, message.message_id), message.message_id
    )
    await message.answer(texts.FEEDBACK_REPLY_SENT if delivered else texts.FEEDBACK_USER_GONE)


def _not_a_command(message: Message) -> bool:
    return not (message.text or "").startswith("/")


async def reply_to_answer(
    message: Message, admin_chat_id: int | None, feedback: Feedback
) -> dict[str, FeedbackThread] | bool:
    """Matches the user's Reply to a developer answer they got, found by message id."""
    replied = message.reply_to_message
    if admin_chat_id is None or replied is None:
        return False
    thread = await feedback.thread(message_ref(replied.chat.id, replied.message_id))
    return False if thread is None else {"thread": thread}


# Outside any flow, so a wizard answer or a command sent as a Reply still does its job.
@router.message(StateFilter(None), reply_to_answer, _not_a_command)
async def feedback_by_reply(
    message: Message,
    thread: FeedbackThread,
    state: FSMContext,
    bot: Bot,
    event_from_user: User,
    user_id: int,
    subscriptions: Subscriptions,
    feedback: Feedback,
    admin_chat_id: int,
) -> None:
    message_ids = await _whole_album(message)
    if message_ids is None:
        return
    await _send_feedback(
        message,
        message_ids,
        thread.source_message_id,
        True,
        state,
        bot,
        event_from_user,
        user_id,
        subscriptions,
        feedback,
        admin_chat_id,
    )


@router.message(Command("feedback"))
@router.message(F.text.in_(keyboards.FEEDBACK_LABELS))
async def ask_feedback(
    message: Message,
    state: FSMContext,
    event_from_user: User,
    feedback: Feedback,
    admin_chat_id: int | None,
) -> None:
    if admin_chat_id is None:
        await message.answer(texts.FEEDBACK_UNAVAILABLE)
        return
    if await _over_limit(message, feedback.retry_after(_feedback_sender(event_from_user), _now())):
        return
    await _reset(state)
    await state.set_state(FeedbackFlow.waiting)
    await message.answer(texts.FEEDBACK_ASK, reply_markup=keyboards.cancel_keyboard("feedback"))


async def _over_limit(message: Message, wait: timedelta | None) -> bool:
    if wait is not None:
        minutes = math.ceil(wait / timedelta(minutes=1))
        await message.answer(texts.FEEDBACK_LIMIT.format(minutes=minutes))
    return wait is not None


def _feedback_sender(user: User) -> str:
    return f"telegram:{user.id}"


@router.callback_query(FeedbackFlow.waiting, keyboards.Decision.filter(F.action == "feedback"))
async def cancel_feedback(callback: CallbackQuery, state: FSMContext) -> None:
    await _reset(state)
    await _respond(callback, texts.FEEDBACK_CANCELLED)


async def _send_feedback(
    message: Message,
    message_ids: list[int],
    answering: int | None,
    asked: bool,
    state: FSMContext,
    bot: Bot,
    event_from_user: User,
    user_id: int,
    subscriptions: Subscriptions,
    feedback: Feedback,
    admin_chat_id: int,
) -> None:
    """`asked`: the user chose to write; a message out of the blue has a limit of its own."""
    await _reset(state)
    sender = _feedback_sender(event_from_user) + ("" if asked else ":unasked")
    admitted_at = _now()
    if await _over_limit(message, feedback.admit(sender, admitted_at)):
        return
    try:
        copied = await bot.copy_messages(admin_chat_id, message.chat.id, message_ids)
    except TelegramBadRequest as error:  # the admin chat is unreachable, not the user's fault
        logger.error("feedback could not reach the admin chat: %s", error.message)
        feedback.refund(sender, admitted_at)
        await message.answer(texts.FEEDBACK_UNAVAILABLE)
        return
    except BaseException:  # nothing reached the admin either
        feedback.refund(sender, admitted_at)
        raise
    if not copied:  # Telegram skips what it cannot copy: invoices, a pin, a timer change…
        feedback.refund(sender, admitted_at)
        if asked:  # a service message out of the blue is no attempt to write
            await state.set_state(FeedbackFlow.waiting)  # the answer asks for another message
            await message.answer(texts.FEEDBACK_NOT_COPYABLE)
        return
    admin_ids = [copy.message_id for copy in copied]
    addresses = await subscriptions.of_user(user_id)
    header = render_feedback_header(user_id, display_name(event_from_user), addresses)
    try:
        sent = await bot.send_message(
            admin_chat_id,
            header,
            # Ties a feedback by Reply to the admin's answer it continues.
            reply_parameters=None
            if answering is None
            else ReplyParameters(message_id=answering, allow_sending_without_reply=True),
        )
        admin_ids.append(sent.message_id)
    except TelegramAPIError as error:  # the copy is there and still leads back to the user
        logger.warning("feedback header was not sent: %s", error.message)
    await feedback.record(
        user_id,
        message_ids[0],
        [message_ref(admin_chat_id, admin_id) for admin_id in admin_ids],
        _now(),
    )
    if asked or answering is not None or addresses:
        await message.answer(texts.FEEDBACK_SENT)
    else:  # they may have just typed their address into the chat
        await message.answer(
            texts.FEEDBACK_SENT_NO_ADDRESS, reply_markup=keyboards.actions_keyboard("add")
        )


_albums: dict[str, list[int]] = {}
# Parts that come after their album was sent are dropped instead of making a second feedback.
_sent_albums: deque[str] = deque(maxlen=100)


async def _whole_album(message: Message) -> list[int] | None:
    """Message ids of the message's whole album in order, or None for a part another call takes."""
    album_id = message.media_group_id
    if album_id is None:
        return [message.message_id]
    if album_id in _sent_albums:
        return None
    if album_id in _albums:
        _albums[album_id].append(message.message_id)
        return None
    _albums[album_id] = [message.message_id]
    try:
        await asyncio.sleep(ALBUM_WAIT)
    finally:
        message_ids = _albums.pop(album_id)
        _sent_albums.append(album_id)
    return sorted(message_ids)


@router.message(Command("forget"))
async def forget(message: Message) -> None:
    await message.answer(
        texts.FORGET_CONFIRM,
        reply_markup=keyboards.confirm_keyboard("forget", texts.BUTTON_FORGET),
    )


async def _choose_subscription(
    message: Message,
    user_id: int,
    subscriptions: Subscriptions,
    action: str,
    on_single: Callable[[Subscription], Awaitable[None]] | None = None,
    prompt: str = texts.CHOOSE_SUBSCRIPTION,
) -> None:
    """Handles none / exactly one / several addresses; `on_single` None means always ask."""
    items = await subscriptions.of_user(user_id)
    if not items:
        await _no_subscriptions(message)
    elif len(items) == 1 and on_single is not None:
        await on_single(items[0])
    else:
        await message.answer(prompt, reply_markup=keyboards.subscription_keyboard(action, items))


async def _next_text(
    schedules: Schedules, outages: CurrentOutages | None, subscription: Subscription
) -> str:
    now = _now()
    today = await schedules.day(subscription, now.astimezone(KYIV).date(), now)
    suspended = [view.cherg_gpv for view in today if view.suspended]
    text = render_next(subscription, await schedules.next_event(subscription, now), now, suspended)
    if today and (limits := render_limits(today[0], now)):  # the same for every queue
        text = f"{limits}\n\n{text}"
    return await _with_outage(outages, subscription, now, text)


async def _with_outage(
    outages: CurrentOutages | None, subscription: Subscription, now: datetime, text: str
) -> str:
    outage = outages and await outages.current(subscription, now)
    return f"{render_current_outage(outage, now)}\n\n{text}" if outage else text


@router.callback_query(keyboards.SubscriptionChoice.filter())
async def choose_subscription(
    callback: CallbackQuery,
    callback_data: keyboards.SubscriptionChoice,
    state: FSMContext,
    user_id: int,
    subscriptions: Subscriptions,
    schedules: Schedules,
    outages: CurrentOutages | None,
) -> None:
    subscription = await subscriptions.get(user_id, callback_data.subscription_id)
    if subscription is None:
        await _respond(callback, texts.ADDRESS_GONE)
    elif callback_data.action == "schedule":
        await _respond(callback, texts.CHOOSE_DAY, keyboards.day_keyboard(subscription))
    elif callback_data.action == "next":
        await _respond(
            callback,
            await _next_text(schedules, outages, subscription),
            keyboards.outages_keyboard(subscription.provider),
        )
    elif callback_data.action == "settings":
        await _show_settings(callback, subscription)
    elif callback_data.action == "router":
        await _show_router(callback, subscription)
    elif callback_data.action == "rename":
        await _reset(state)
        await state.update_data(renaming=subscription.id, old_label=subscription.label)
        await state.set_state(RenameFlow.waiting)
        await _respond(
            callback,
            texts.ASK_NEW_LABEL.format(label=escape(subscription.label)),
            keyboards.cancel_keyboard("rename"),
        )
    elif callback_data.action == "remove":
        await _respond(
            callback,
            texts.REMOVE_CONFIRM.format(
                label=escape(subscription.label),
                address=render_address(
                    subscription.city_name,
                    subscription.street_name,
                    subscription.address.building_name,
                ),
            ),
            keyboards.remove_confirm_keyboard(subscription.id),
        )
    elif callback_data.action == "remove_confirmed":
        removed = await subscriptions.remove(user_id, subscription.id)
        if removed:
            await _finish(callback, texts.REMOVED, keyboards.menu_keyboard())
        else:
            await _respond(callback, texts.ADDRESS_GONE)


@router.callback_query(RenameFlow.waiting, keyboards.Decision.filter(F.action == "rename"))
async def cancel_rename(
    callback: CallbackQuery, state: FSMContext, user_id: int, subscriptions: Subscriptions
) -> None:
    subscription_id = (await state.get_data())["renaming"]
    await _reset(state)
    subscription = await subscriptions.get(user_id, subscription_id)
    if subscription is None:
        await _respond(callback, texts.ADDRESS_GONE)
    else:
        await _show_settings(callback, subscription)


@router.message(RenameFlow.waiting, _not_a_command)
async def rename_address(
    message: Message, state: FSMContext, user_id: int, subscriptions: Subscriptions
) -> None:
    data = await state.get_data()
    label = _typed_label(message)
    if not label:  # a photo, a sticker, or only characters strip() removes
        await message.answer(
            texts.ASK_NEW_LABEL.format(label=escape(data["old_label"])),
            reply_markup=keyboards.cancel_keyboard("rename"),
        )
        return
    await _reset(state)
    renamed = await subscriptions.rename(user_id, data["renaming"], label)
    if renamed is None:
        await message.answer(texts.ADDRESS_GONE)
        return
    await message.answer(texts.RENAMED.format(label=escape(label)))
    await _show_settings(message, renamed)


def _typed_label(message: Message) -> str:
    return (message.text or "").strip()[: texts.LABEL_MAX_LENGTH].strip()


@router.callback_query(keyboards.SettingChange.filter())
async def change_setting(
    callback: CallbackQuery,
    callback_data: keyboards.SettingChange,
    user_id: int,
    subscriptions: Subscriptions,
) -> None:
    if callback_data.value not in keyboards.SETTING_VALUES.get(callback_data.field, ()):
        await alert(callback, texts.STALE_BUTTON)
        return
    changes: dict[str, Any] = {
        callback_data.field: bool(callback_data.value)
        if keyboards.SETTING_VALUES[callback_data.field] == (0, 1)
        else callback_data.value
    }
    subscription = await subscriptions.update_settings(
        user_id, callback_data.subscription_id, **changes
    )
    if subscription is None:
        await _respond(callback, texts.ADDRESS_GONE)
    else:
        await _show_settings(callback, subscription)


@router.callback_query(keyboards.RouterChange.filter())
async def change_router(
    callback: CallbackQuery,
    callback_data: keyboards.RouterChange,
    user_id: int,
    subscriptions: Subscriptions,
) -> None:
    address = (user_id, callback_data.subscription_id)
    match callback_data.action:
        case "watch" | "unwatch":
            enabled = callback_data.action == "watch"
            subscription = await subscriptions.watch_router(*address, enabled=enabled)
        case "powerbank":
            subscription = await subscriptions.set_powerbank(*address, _now())
        case "mains":
            subscription = await subscriptions.set_powerbank(*address, None)
    if subscription is None:
        await _respond(callback, texts.ADDRESS_GONE)
    else:
        await _show_router(callback, subscription)


@router.callback_query(keyboards.QueueTracking.filter())
async def change_tracking(
    callback: CallbackQuery,
    callback_data: keyboards.QueueTracking,
    user_id: int,
    subscriptions: Subscriptions,
) -> None:
    subscription = await subscriptions.get(user_id, callback_data.subscription_id)
    if subscription is None:
        await _respond(callback, texts.ADDRESS_GONE)
        return
    queue = _queue_of(subscription, callback_data.queue)
    if queue is None:
        await alert(callback, texts.STALE_BUTTON)
        return
    try:
        changed = await subscriptions.set_tracked(
            user_id, subscription.id, queue, tracked=callback_data.tracked
        )
    except LastTrackedQueue:
        await alert(callback, texts.LAST_TRACKED_QUEUE)
        return
    except ValueError:  # the queues changed since the subscription was read
        await alert(callback, texts.STALE_BUTTON)
        return
    if changed is None:
        await _respond(callback, texts.ADDRESS_GONE)
    else:
        await _show_settings(callback, changed)


@router.callback_query(keyboards.DayChoice.filter())
async def show_day(
    callback: CallbackQuery,
    callback_data: keyboards.DayChoice,
    user_id: int,
    subscriptions: Subscriptions,
    schedules: Schedules,
    outages: CurrentOutages | None,
) -> None:
    subscription = await subscriptions.get(user_id, callback_data.subscription_id)
    if subscription is None:
        await _respond(callback, texts.ADDRESS_GONE)
        return
    now = _now()
    day = now.astimezone(KYIV).date() + timedelta(days=callback_data.offset)
    viewed = _queue_of(subscription, callback_data.subqueue)
    views = await schedules.day(subscription, day, now, viewed)
    unpublished = await schedules.unpublished(subscription, day, now)
    text = render_day(subscription, views, day, now, [viewed] if viewed else None, unpublished)
    if callback_data.offset == 0:
        text = await _with_outage(outages, subscription, now, text)
    await _respond(
        callback,
        text,
        keyboards.day_keyboard(subscription, callback_data.offset, callback_data.subqueue),
    )


@router.callback_query(keyboards.Decision.filter(F.action == "forget"))
async def decide_forget(
    callback: CallbackQuery,
    callback_data: keyboards.Decision,
    state: FSMContext,
    user_id: int,
    subscriptions: Subscriptions,
) -> None:
    if callback_data.accepted:
        await subscriptions.forget(user_id)
        await _reset(state)
        await _finish(callback, texts.FORGOTTEN, ReplyKeyboardRemove())
    else:
        await _finish(callback, texts.CANCELLED, keyboards.menu_keyboard())


@router.message(Command("add"))
@router.message(F.text == texts.MENU_ADD)
async def add(message: Message, state: FSMContext) -> None:
    await _reset(state)
    await state.set_state(AddFlow.region)
    await message.answer(texts.ASK_REGION, reply_markup=keyboards.region_keyboard())


@router.callback_query(AddFlow.region, keyboards.Region.filter())
async def pick_region(
    callback: CallbackQuery,
    callback_data: keyboards.Region,
    state: FSMContext,
    catalogs: Mapping[str, Catalog],
) -> None:
    region = callback_data.provider
    if region not in catalogs:
        if queues_of(region):
            await _ask_queue(callback, state, region)
        else:
            await alert(callback, texts.STALE_BUTTON)
        return
    if not queues_of(region):
        await _ask_address(callback, state, region, catalogs[region])
        return
    await state.set_state(AddFlow.address_or_queue)
    await _respond(
        callback, render_address_or_queue(region), keyboards.address_or_queue_keyboard(region)
    )


@router.callback_query(AddFlow.address_or_queue, keyboards.AddBy.filter())
async def pick_address_or_queue(
    callback: CallbackQuery,
    callback_data: keyboards.AddBy,
    state: FSMContext,
    catalogs: Mapping[str, Catalog],
) -> None:
    region = callback_data.region
    if region not in catalogs or not queues_of(region):
        await alert(callback, texts.STALE_BUTTON)
    elif callback_data.queue:
        await _ask_queue(callback, state, region)
    else:
        await _ask_address(callback, state, region, catalogs[region])


async def _ask_address(
    callback: CallbackQuery, state: FSMContext, region: str, catalog: Catalog
) -> None:
    await state.update_data(provider=region)
    if (city := catalog.only_city) is not None:
        await _choose_city(callback, state, asdict(city))
        return
    await state.set_state(AddFlow.city)
    await _respond(callback, texts.ASK_CITY)


async def _ask_queue(callback: CallbackQuery, state: FSMContext, region: str) -> None:
    generation = (await state.get_data()).get("generation", 0) + 1
    await state.update_data(provider=region, generation=generation)
    await state.set_state(AddFlow.region_queue)
    await _respond(
        callback,
        render_ask_queue(region),
        keyboards.picked_queue_keyboard(region, queues_of(region), generation),
    )


@router.callback_query(AddFlow.region_queue, keyboards.QueueChoice.filter())
async def pick_region_queue(
    callback: CallbackQuery, callback_data: keyboards.QueueChoice, state: FSMContext
) -> None:
    data = await _current_data(callback, callback_data, state)
    if data is None:
        return
    queues = queues_of(data["provider"])
    if not 0 <= callback_data.index < len(queues):
        await alert(callback, texts.STALE_BUTTON)
        return
    queue = queues[callback_data.index]
    name = texts.PICKED_QUEUE.format(queue=queue_name(queue))
    await state.update_data(
        city=asdict(City(1, region_place(data["provider"]), None)),
        street=asdict(Street(0, "")),
        building=asdict(Building(callback_data.index, name, queue)),
        subqueues=[queue],
        tracked=[queue],
        label=texts.DEFAULT_QUEUE_LABEL.format(queue=queue_name(queue)),
    )
    await state.set_state(AddFlow.confirm)
    await _show_confirm(callback, state)


async def _catalog(state: FSMContext, catalogs: Mapping[str, Catalog]) -> Catalog:
    return catalogs[(await state.get_data()).get("provider", TOE)]


@router.callback_query(keyboards.Action.filter())
async def run_action(
    callback: CallbackQuery,
    callback_data: keyboards.Action,
    state: FSMContext,
    user_id: int,
    subscriptions: Subscriptions,
) -> None:
    """The button stays on its message, so the flow starts in a new one below."""
    await _reset(state)  # like a menu button, any shortcut leaves an open wizard
    if isinstance(callback.message, Message):
        if callback_data.name == "add":
            await add(callback.message, state)
        else:
            await remove(callback.message, user_id, subscriptions)
    await callback.answer()  # last: a slow answer must not touch a flow opened meanwhile


@router.callback_query(keyboards.Decision.filter(F.action.in_({"add", "remove"}) & ~F.accepted))
async def cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await _reset(state)
    await _respond(callback, texts.CANCELLED)


@router.callback_query(AddFlow.city, keyboards.Page.filter(F.kind == "city"))
@router.callback_query(AddFlow.street, keyboards.Page.filter(F.kind == "street"))
@router.callback_query(AddFlow.building, keyboards.Page.filter(F.kind == "building"))
async def turn_page(
    callback: CallbackQuery, callback_data: keyboards.Page, state: FSMContext
) -> None:
    data = await _current_data(callback, callback_data, state)
    if data is None:
        return
    await callback.answer()  # stop the button spinner before the slower edit
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(
            reply_markup=keyboards.choice_keyboard(
                callback_data.kind, data["labels"], data["generation"], callback_data.number
            )
        )


async def _current_data(
    callback: CallbackQuery,
    callback_data: keyboards.Page | keyboards.Pick | keyboards.QueueChoice,
    state: FSMContext,
) -> dict[str, Any] | None:
    """The wizard data, unless the button belongs to an older search (then the user is told)."""
    data = await state.get_data()
    if callback_data.generation != data.get("generation"):
        await alert(callback, texts.STALE_BUTTON)
        return None
    return data


async def _picked_option(
    callback: CallbackQuery, callback_data: keyboards.Pick, state: FSMContext
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    data = await _current_data(callback, callback_data, state)
    if data is None:
        return None
    if not 0 <= callback_data.index < len(data["options"]):
        await alert(callback, texts.STALE_BUTTON)
        return None
    return data, data["options"][callback_data.index]


async def _offer(
    event: Message | CallbackQuery,
    state: FSMContext,
    kind: str,
    items: Sequence[City | Street | Building],
    prompt: str,
) -> None:
    labels = [_choice_label(item) for item in items]
    generation = (await state.get_data()).get("generation", 0) + 1
    await state.update_data(
        options=[asdict(item) for item in items], labels=labels, generation=generation
    )
    await _respond(event, prompt, keyboards.choice_keyboard(kind, labels, generation))


def _choice_label(item: City | Street | Building) -> str:
    if isinstance(item, City) and item.otg_name:
        return f"{item.name} ({item.otg_name})"
    return item.name


@router.message(AddFlow.city, F.text)
async def search_city(message: Message, state: FSMContext, catalogs: Mapping[str, Catalog]) -> None:
    catalog = await _catalog(state, catalogs)
    cities = await catalog.find_cities(message.text or "", _now())
    exact = find_by_name(cities, message.text or "")
    if exact is not None:
        await _choose_city(message, state, asdict(exact))
    elif cities:
        await _offer(message, state, "city", cities, texts.CHOOSE_CITY)
    else:
        await message.answer(texts.NOTHING_FOUND)


@router.callback_query(AddFlow.city, keyboards.Pick.filter(F.kind == "city"))
async def pick_city(
    callback: CallbackQuery, callback_data: keyboards.Pick, state: FSMContext
) -> None:
    picked = await _picked_option(callback, callback_data, state)
    if picked is None:
        return
    _, city = picked
    await _choose_city(callback, state, city)


async def _choose_city(
    event: Message | CallbackQuery, state: FSMContext, city: dict[str, Any]
) -> None:
    await state.update_data(city=city)
    await state.set_state(AddFlow.street)
    await _respond(event, texts.ASK_STREET.format(city=escape(city["name"])))


@router.message(AddFlow.street, F.text)
async def search_street(
    message: Message, state: FSMContext, catalogs: Mapping[str, Catalog]
) -> None:
    catalog = await _catalog(state, catalogs)
    city = (await state.get_data())["city"]
    streets = await catalog.find_streets(city["id"], message.text or "", _now())
    exact = find_by_name(streets, message.text or "")
    # A searched catalogue has namesakes told apart only by type, district or word order, and
    # its answer may be cut off, so the user picks.
    ambiguous = catalog.asks_building_number and len(streets) > 1
    if exact is not None and not ambiguous:
        await _choose_street(message, state, catalog, city, asdict(exact))
    elif streets:
        await _offer(message, state, "street", streets, texts.CHOOSE_STREET)
    else:
        await message.answer(texts.NOTHING_FOUND)


@router.callback_query(AddFlow.street, keyboards.Pick.filter(F.kind == "street"))
async def pick_street(
    callback: CallbackQuery,
    callback_data: keyboards.Pick,
    state: FSMContext,
    catalogs: Mapping[str, Catalog],
) -> None:
    picked = await _picked_option(callback, callback_data, state)
    if picked is None:
        return
    data, street = picked
    catalog = await _catalog(state, catalogs)
    await _choose_street(callback, state, catalog, data["city"], street)


async def _choose_street(
    event: Message | CallbackQuery,
    state: FSMContext,
    catalog: Catalog,
    city: dict[str, Any],
    street: dict[str, Any],
) -> None:
    if catalog.asks_building_number:
        await state.update_data(street=street)
        await state.set_state(AddFlow.building)
        await _respond(event, texts.ASK_BUILDING_NUMBER.format(street=escape(street["name"])))
        return
    buildings = await catalog.buildings(city["id"], street["id"], _now())
    if not buildings:
        await _respond(event, texts.NO_BUILDINGS)
        return
    await state.update_data(street=street)
    await state.set_state(AddFlow.building)
    prompt = texts.CHOOSE_BUILDING.format(street=escape(street["name"]))
    await _offer(event, state, "building", buildings, prompt)


@router.callback_query(AddFlow.building, keyboards.Pick.filter(F.kind == "building"))
async def pick_building(
    callback: CallbackQuery,
    callback_data: keyboards.Pick,
    state: FSMContext,
    catalogs: Mapping[str, Catalog],
) -> None:
    picked = await _picked_option(callback, callback_data, state)
    if picked is not None:
        catalog = await _catalog(state, catalogs)
        await _choose_building(callback, state, catalog, Building(**picked[1]))


@router.message(AddFlow.building, F.text)
async def type_building(
    message: Message, state: FSMContext, catalogs: Mapping[str, Catalog]
) -> None:
    catalog = await _catalog(state, catalogs)
    data = await state.get_data()
    if catalog.asks_building_number:
        await _search_building(message, state, catalog, data)
        return
    buildings = [Building(**raw) for raw in data["options"]]
    building = find_by_name(buildings, message.text or "")
    if building is None:
        await message.answer(texts.BUILDING_NOT_FOUND)
        return
    await _choose_building(message, state, catalog, building)


async def _search_building(
    message: Message, state: FSMContext, catalog: Catalog, data: dict[str, Any]
) -> None:
    """A searched catalogue: every typed number is a new search."""
    street = data["street"]
    text = message.text or ""
    buildings = await catalog.find_buildings(data["city"]["id"], street["id"], text, _now())
    exact = find_by_name(buildings, text)
    if exact is not None:
        await _choose_building(message, state, catalog, exact)
    elif buildings:
        prompt = texts.CHOOSE_BUILDING.format(street=escape(street["name"]))
        await _offer(message, state, "building", buildings, prompt)
    else:
        await message.answer(texts.NOTHING_FOUND)


async def _choose_building(
    event: Message | CallbackQuery, state: FSMContext, catalog: Catalog, building: Building
) -> None:
    data = await state.get_data()
    subqueues = await catalog.subqueues(data["city"]["id"], data["street"]["id"], building)
    if not subqueues:
        await _reject_address(event, state, building)
        return
    await state.update_data(
        building=asdict(building),
        subqueues=subqueues,
        tracked=subqueues,
        label=texts.DEFAULT_LABEL,
    )
    if len(subqueues) == 1:
        await state.set_state(AddFlow.confirm)
        await _show_confirm(event, state)
        return
    generation = data.get("generation", 0) + 1
    await state.update_data(generation=generation)
    await state.set_state(AddFlow.queues)
    queues = ", ".join(subqueue_label(queue) for queue in subqueues)
    await _respond(
        event,
        texts.CHOOSE_QUEUES.format(queues=queues),
        keyboards.queue_keyboard(subqueues, generation),
    )


@router.callback_query(AddFlow.queues, keyboards.QueueChoice.filter())
async def pick_queue(
    callback: CallbackQuery, callback_data: keyboards.QueueChoice, state: FSMContext
) -> None:
    data = await _current_data(callback, callback_data, state)
    if data is None:
        return
    if callback_data.index != -1:
        if not 0 <= callback_data.index < len(data["subqueues"]):
            await alert(callback, texts.STALE_BUTTON)
            return
        await state.update_data(tracked=[data["subqueues"][callback_data.index]])
    await state.set_state(AddFlow.confirm)
    await _show_confirm(callback, state)


async def _reject_address(
    event: Message | CallbackQuery, state: FSMContext, building: Building
) -> None:
    data = await state.get_data()
    await _reset(state)
    await _respond(
        event,
        render_no_schedule_for_address(data["city"]["name"], data["street"]["name"], building.name),
    )


async def _show_confirm(event: Message | CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    text = render_confirm(
        data["city"]["name"],
        data["street"]["name"],
        data["building"]["name"],
        data["subqueues"],
        data["tracked"],
        data["label"],
    )
    await _respond(event, text, keyboards.confirm_keyboard("add", texts.BUTTON_SAVE))


@router.message(AddFlow.confirm, F.text)
async def rename(message: Message, state: FSMContext) -> None:
    label = _typed_label(message)
    if label:
        await state.update_data(label=label)
    await _show_confirm(message, state)


@router.callback_query(AddFlow.confirm, keyboards.Decision.filter(F.action == "add"))
async def save(
    callback: CallbackQuery, state: FSMContext, user_id: int, subscriptions: Subscriptions
) -> None:
    data = await state.get_data()
    await _reset(state)
    try:
        added = await subscriptions.add(
            user_id,
            data["label"],
            City(**data["city"]),
            Street(**data["street"]),
            Building(**data["building"]),
            data["subqueues"],
            data["tracked"],
            _now(),
        )
        text = texts.ADDED.format(label=escape(added.label))
    except AddressAlreadyAdded as error:
        text = texts.ALREADY_ADDED.format(label=escape(error.existing.label))
    await _finish(callback, text, keyboards.menu_keyboard())


@router.callback_query()
async def stale_button(callback: CallbackQuery) -> None:
    await alert(callback, texts.STALE_BUTTON)


def _queue_of(subscription: Subscription, plain: str) -> str | None:
    """The address's queue that a button names by its plain subqueue."""
    return next((queue for queue in subscription.subqueues if plain_subqueue(queue) == plain), None)


@router.message(AddFlow.address_or_queue, F.text)
async def choice_typed(message: Message) -> None:
    await message.answer(texts.PICK_BUTTON)


@router.message(AddFlow.region_queue, F.text)
@router.message(AddFlow.queues, F.text)
async def queue_typed(message: Message) -> None:
    await message.answer(texts.PICK_QUEUE_BUTTON)


def _outside_admin_chat(message: Message, admin_chat_id: int | None) -> bool:
    """Feedback needs an admin chat, and the admin writing to their own bot is not feedback."""
    return admin_chat_id is not None and message.chat.id != admin_chat_id


# Last in the file: outside any flow it takes only what no handler above did, since someone
# writing out of the blue is likely stuck.
@router.message(FeedbackFlow.waiting, _not_a_command)
@router.message(StateFilter(None), _not_a_command, _outside_admin_chat)
async def forward_feedback(
    message: Message,
    state: FSMContext,
    bot: Bot,
    event_from_user: User,
    user_id: int,
    subscriptions: Subscriptions,
    feedback: Feedback,
    admin_chat_id: int | None,
) -> None:
    asked = await state.get_state() == FeedbackFlow.waiting.state
    message_ids = await _whole_album(message)
    if message_ids is None:
        return
    # ask_feedback and _outside_admin_chat let no one in without it
    assert admin_chat_id is not None
    await _send_feedback(
        message,
        message_ids,
        None,
        asked,
        state,
        bot,
        event_from_user,
        user_id,
        subscriptions,
        feedback,
        admin_chat_id,
    )
