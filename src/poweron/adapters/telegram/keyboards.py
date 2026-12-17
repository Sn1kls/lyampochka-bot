from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from aiogram.enums import ButtonStyle
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from poweron.core.domain.models import Subscription
from poweron.core.domain.providers import DNIPRO, KEM, plain_subqueue
from poweron.core.services.subscriptions import REMINDER_MINUTES

from . import texts
from .render import REGIONS, minutes_text, outages_url, queue_name

PAGE_SIZE = 8
SETTING_VALUES = {
    "notify_on_update": (0, 1),
    "remind_exact": (0, 1),
    "remind_before_off_min": REMINDER_MINUTES,
    "remind_before_on_min": REMINDER_MINUTES,
}
BUILDING_COLUMNS = 4
BUILDING_PAGE_SIZE = 20
MENU_ROWS = (
    (texts.MENU_SCHEDULE, texts.MENU_NEXT),
    (texts.MENU_LIST, texts.MENU_SETTINGS),
    (texts.MENU_HELP, texts.MENU_FEEDBACK),
)
# Older clients may still show a previous keyboard, so its labels keep working.
FEEDBACK_LABELS = frozenset({texts.MENU_FEEDBACK, texts.MENU_FEEDBACK_OLD})
MENU_LABELS = (
    frozenset(label for row in MENU_ROWS for label in row)
    | FEEDBACK_LABELS
    | {texts.MENU_ADD, texts.MENU_REMOVE}
)
ActionName = Literal["add", "remove"]
# Dnipropetrovsk's buttons name the operator too; Kyiv has 60 queues.
QUEUE_COLUMNS = {DNIPRO: 3, KEM: 6}
ACTION_LABELS: dict[ActionName, str] = {"add": texts.MENU_ADD, "remove": texts.MENU_REMOVE}
ACTION_STYLES: dict[ActionName, ButtonStyle | None] = {"add": None, "remove": ButtonStyle.DANGER}
RouterAction = Literal["watch", "unwatch", "powerbank", "mains"]
ROUTER_LABELS: dict[RouterAction, str] = {
    "watch": texts.BUTTON_ROUTER_WATCH,
    "unwatch": texts.BUTTON_ROUTER_UNWATCH,
    "powerbank": texts.BUTTON_ROUTER_POWERBANK,
    "mains": texts.BUTTON_ROUTER_MAINS,
}


class Page(CallbackData, prefix="pg"):
    kind: str
    number: int
    generation: int


class Pick(CallbackData, prefix="pk"):
    kind: str
    index: int
    generation: int


class DayChoice(CallbackData, prefix="day"):
    """`subqueue` is plain, as in `QueueTracking`; empty means the tracked queues."""

    subscription_id: int
    offset: int
    subqueue: str = ""


class Region(CallbackData, prefix="rg"):
    provider: str


class AddBy(CallbackData, prefix="by"):
    """By an address or by a queue; the region is here since an older message may be pressed."""

    region: str
    queue: bool


class QueueChoice(CallbackData, prefix="q"):
    """`index` -1 means all queues of the building."""

    index: int
    generation: int


class SubscriptionChoice(CallbackData, prefix="sub"):
    action: str
    subscription_id: int


class SettingChange(CallbackData, prefix="set"):
    """`field` is a `Subscriptions.update_settings` parameter; `value` is 0/1 for a toggle."""

    subscription_id: int
    field: str
    value: int


class RouterChange(CallbackData, prefix="rt"):
    subscription_id: int
    action: RouterAction


class QueueTracking(CallbackData, prefix="trk"):
    """`queue` is the plain subqueue: a scoped one holds the ":" that separates callback fields."""

    subscription_id: int
    queue: str
    tracked: bool


class Action(CallbackData, prefix="go"):
    """An inline shortcut to what a menu button or command does."""

    name: ActionName


class Decision(CallbackData, prefix="ok"):
    action: str
    accepted: bool


def choice_keyboard(
    kind: str, labels: Sequence[str], generation: int, page: int = 0
) -> InlineKeyboardMarkup:
    """`generation` ties the buttons to one search, so buttons of an older list are detectable."""
    columns, page_size = (
        (BUILDING_COLUMNS, BUILDING_PAGE_SIZE) if kind == "building" else (1, PAGE_SIZE)
    )
    start = page * page_size
    builder = InlineKeyboardBuilder()
    for index, label in enumerate(labels[start : start + page_size], start):
        builder.button(
            text=label, callback_data=Pick(kind=kind, index=index, generation=generation)
        )
    builder.adjust(columns)
    navigation = InlineKeyboardBuilder()
    if page > 0:
        navigation.button(
            text=texts.BUTTON_PREVIOUS,
            callback_data=Page(kind=kind, number=page - 1, generation=generation),
        )
    if start + page_size < len(labels):
        navigation.button(
            text=texts.BUTTON_NEXT,
            callback_data=Page(kind=kind, number=page + 1, generation=generation),
        )
    cancel = InlineKeyboardBuilder()
    cancel.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action="add", accepted=False))
    builder.attach(navigation)
    builder.attach(cancel)
    return builder.as_markup()


def actions_keyboard(*names: ActionName) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for name in names:
        builder.button(
            text=ACTION_LABELS[name], style=ACTION_STYLES[name], callback_data=Action(name=name)
        )
    builder.adjust(1)
    return builder.as_markup()


def menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(
                    text=label,
                    style=ButtonStyle.PRIMARY if label == texts.MENU_SCHEDULE else None,
                )
                for label in row
            ]
            for row in MENU_ROWS
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def region_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for region, text in REGIONS.items():
        builder.button(text=text, callback_data=Region(provider=region))
    builder.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action="add", accepted=False))
    builder.adjust(1)
    return builder.as_markup()


def queue_keyboard(subqueues: Sequence[str], generation: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for index, queue in enumerate(subqueues):
        builder.button(
            text=texts.BUTTON_QUEUE.format(queue=queue_name(queue)),
            callback_data=QueueChoice(index=index, generation=generation),
        )
    builder.button(
        text=texts.BUTTON_ALL_QUEUES, callback_data=QueueChoice(index=-1, generation=generation)
    )
    builder.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action="add", accepted=False))
    builder.adjust(1)
    return builder.as_markup()


def address_or_queue_keyboard(region: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=texts.BUTTON_BY_ADDRESS,
        style=ButtonStyle.PRIMARY,
        callback_data=AddBy(region=region, queue=False),
    )
    builder.button(text=texts.BUTTON_BY_QUEUE, callback_data=AddBy(region=region, queue=True))
    builder.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action="add", accepted=False))
    builder.adjust(1)
    return builder.as_markup()


def picked_queue_keyboard(
    region: str, subqueues: Sequence[str], generation: int
) -> InlineKeyboardMarkup:
    """Every queue of the region."""
    builder = InlineKeyboardBuilder()
    for index, queue in enumerate(subqueues):
        builder.button(
            text=queue_name(queue), callback_data=QueueChoice(index=index, generation=generation)
        )
    builder.adjust(QUEUE_COLUMNS.get(region, 4))
    cancel = InlineKeyboardBuilder()
    cancel.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action="add", accepted=False))
    builder.attach(cancel)
    return builder.as_markup()


def _outages_button(provider: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=texts.BUTTON_OUTAGES, url=outages_url(provider))


def outages_keyboard(provider: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_outages_button(provider)]])


def day_keyboard(
    subscription: Subscription, shown_offset: int | None = None, shown_subqueue: str = ""
) -> InlineKeyboardMarkup:
    """After a day is shown, the building's untracked queues get buttons for that same day."""
    builder = InlineKeyboardBuilder()
    for text, offset, style in (
        (texts.TODAY, 0, ButtonStyle.PRIMARY),
        (texts.TOMORROW, 1, None),
    ):
        builder.button(
            text=text,
            style=style,
            callback_data=DayChoice(subscription_id=subscription.id, offset=offset),
        )
    if shown_offset is not None:
        for queue in subscription.subqueues:
            plain = plain_subqueue(queue)
            if queue not in subscription.tracked_subqueues and plain != shown_subqueue:
                builder.row(
                    InlineKeyboardButton(
                        text=texts.BUTTON_QUEUE.format(queue=queue_name(queue)),
                        callback_data=DayChoice(
                            subscription_id=subscription.id, offset=shown_offset, subqueue=plain
                        ).pack(),
                    )
                )
    builder.row(_outages_button(subscription.provider))
    return builder.as_markup()


def subscription_keyboard(
    action: str, subscriptions: Sequence[Subscription]
) -> InlineKeyboardMarkup:
    """Addresses that share a name also show where they are."""
    labels = Counter(subscription.label for subscription in subscriptions)
    builder = InlineKeyboardBuilder()
    for subscription in subscriptions:
        text = subscription.label
        if labels[text] > 1:
            text = texts.BUTTON_SAME_LABEL.format(
                label=text,
                place=", ".join(
                    filter(
                        None,
                        (
                            subscription.street_name,
                            subscription.address.building_name,
                            subscription.city_name,
                        ),
                    )
                ),
            )
        builder.button(
            text=text,
            callback_data=SubscriptionChoice(action=action, subscription_id=subscription.id),
        )
    builder.adjust(1)
    return builder.as_markup()


def remove_confirm_keyboard(subscription_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=texts.BUTTON_REMOVE,
        style=ButtonStyle.DANGER,
        callback_data=SubscriptionChoice(
            action="remove_confirmed", subscription_id=subscription_id
        ),
    )
    builder.button(
        text=texts.BUTTON_CANCEL, callback_data=Decision(action="remove", accepted=False)
    )
    return builder.as_markup()


def confirm_keyboard(action: str, accept_text: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text=accept_text, callback_data=Decision(action=action, accepted=True))
    builder.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action=action, accepted=False))
    return builder.as_markup()


def cancel_keyboard(action: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text=texts.BUTTON_CANCEL, callback_data=Decision(action=action, accepted=False))
    return builder.as_markup()


def settings_keyboard(subscription: Subscription) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if len(subscription.subqueues) > 1:
        for queue in sorted(subscription.subqueues):
            tracked = queue in subscription.tracked_subqueues
            builder.button(
                text=(
                    texts.BUTTON_QUEUE_TRACKED if tracked else texts.BUTTON_QUEUE_UNTRACKED
                ).format(queue=queue_name(queue)),
                style=_on_style(tracked),
                callback_data=QueueTracking(
                    subscription_id=subscription.id,
                    queue=plain_subqueue(queue),
                    tracked=not tracked,
                ),
            )
    toggle_text = (
        texts.BUTTON_UPDATES_ON if subscription.notify_on_update else texts.BUTTON_UPDATES_OFF
    )
    builder.button(
        text=toggle_text,
        style=_on_style(subscription.notify_on_update),
        callback_data=SettingChange(
            subscription_id=subscription.id,
            field="notify_on_update",
            value=int(not subscription.notify_on_update),
        ),
    )
    for field, current, template in (
        ("remind_before_off_min", subscription.remind_before_off_min, texts.BUTTON_REMINDER_OFF),
        ("remind_before_on_min", subscription.remind_before_on_min, texts.BUTTON_REMINDER_ON),
    ):
        builder.button(
            text=template.format(value=minutes_text(current)),
            callback_data=SettingChange(
                subscription_id=subscription.id, field=field, value=_next_minutes(current)
            ),
        )
    if subscription.has_switching:
        builder.button(
            text=texts.BUTTON_REMIND_EXACT
            if subscription.remind_exact
            else texts.BUTTON_REMIND_POSSIBLE,
            callback_data=SettingChange(
                subscription_id=subscription.id,
                field="remind_exact",
                value=int(not subscription.remind_exact),
            ),
        )
    builder.button(
        text=texts.BUTTON_RENAME,
        callback_data=SubscriptionChoice(action="rename", subscription_id=subscription.id),
    )
    builder.adjust(1)
    return builder.as_markup()


def router_keyboard(subscription: Subscription, now: datetime) -> InlineKeyboardMarkup:
    if not subscription.watch_router:
        return _router_buttons(subscription.id, "watch")
    actions: list[RouterAction] = []
    if not subscription.on_powerbank(now):
        actions.append("powerbank")
    if subscription.on_powerbank_since is not None:
        actions.append("mains")
    return _router_buttons(subscription.id, *actions, "unwatch")


def router_reminder_keyboard(subscription_id: int, *, to_powerbank: bool) -> InlineKeyboardMarkup:
    return _router_buttons(subscription_id, "powerbank" if to_powerbank else "mains")


def _router_buttons(subscription_id: int, *actions: RouterAction) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for action in actions:
        builder.button(
            text=ROUTER_LABELS[action],
            callback_data=RouterChange(subscription_id=subscription_id, action=action),
        )
    builder.adjust(1)
    return builder.as_markup()


def _on_style(enabled: bool) -> ButtonStyle | None:
    return ButtonStyle.SUCCESS if enabled else None


def _next_minutes(current: int) -> int:
    """Each press moves to the next option and wraps around after the last."""
    if current not in REMINDER_MINUTES:
        return REMINDER_MINUTES[0]
    return REMINDER_MINUTES[(REMINDER_MINUTES.index(current) + 1) % len(REMINDER_MINUTES)]
