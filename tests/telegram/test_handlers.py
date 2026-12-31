import asyncio
from collections.abc import AsyncGenerator, Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    CopyMessages,
    EditMessageText,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import (
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardMarkup,
    Message,
    MessageId,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)
from aiogram.types import Chat as ChatType

from poweron.adapters.db.repository import SqlRepository
from poweron.adapters.telegram import keyboards, texts
from poweron.adapters.telegram.bot import build_dispatcher, create_bot
from poweron.adapters.telegram.handlers import display_name
from poweron.adapters.telegram.middleware import alert
from poweron.adapters.telegram.render import queue_name
from poweron.core.domain.diff import data_hash
from poweron.core.domain.models import (
    KYIV,
    AlertKind,
    Building,
    City,
    PlannedWork,
    ScheduleVersion,
    StatusReport,
    Street,
    Subscription,
)
from poweron.core.domain.providers import (
    DNIPRO,
    HOE,
    KEM,
    LOE,
    TOE,
    VOE,
    VOE_DISTRICTS_KEY,
    VOE_SETTLEMENTS_KEY,
)
from poweron.core.domain.schedule import day_slots
from poweron.core.services.alerts import Alerts
from poweron.core.services.catalog import Catalog
from poweron.core.services.current_outages import CurrentOutages
from poweron.core.services.feedback import Feedback
from poweron.core.services.schedules import Schedules
from poweron.core.services.status import Status
from poweron.core.services.subscriptions import Subscriptions
from tests.fakes import FakeAlerter

USER = {"id": 1, "is_bot": False, "first_name": "Оля"}
CHAT = {"id": 1, "type": "private"}
CITIES = [
    City(1, "Тернопіль", None),
    City(2, "Нова Тернопільська", None),
    City(3, "Бережани", None),
    City(4, "Бережанка", None),
]


class FakeCatalogSource:
    async def cities(self) -> list[City]:
        return CITIES

    async def streets(self, city_id: int) -> list[Street]:
        return [Street(1, "вул. Руська")]

    async def buildings(self, city_id: int, street_id: int) -> list[Building]:
        return [Building(1, "5", "4.1"), Building(2, "96", "4.1")]

    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        return ["2.2", "4.1"] if building_name == "96" else ["4.1"]


class FakeVolynSource:
    async def cities(self) -> list[City]:
        return [City(7, "Ківерці", "Луцький р-н")]

    async def streets(self, city_id: int) -> list[Street]:
        return [Street(8, "Незалежності")]

    async def buildings(self, city_id: int, street_id: int) -> list[Building]:
        return [Building(9, "19", "voe:6.1"), Building(10, "22", None)]

    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        return ["voe:6.1"] if building_name == "19" else []


class FakeLvivSource:
    async def cities(self) -> list[City]:
        return [City(693, "Львів", "Львівська")]

    async def streets(self, city_id: int) -> list[Street]:
        return [Street(31831, "Ринок. пл.")]

    async def buildings(self, city_id: int, street_id: int) -> list[Building]:
        return [Building(9, "3", "loe:3.1")]

    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        return ["loe:3.1"]


class FakeDniproSource:
    """Search only, like YASNO; house 10 is in both operators, 12А outside the schedules."""

    houses = {"10": ["cek:1.2", "dnem:17.1"], "12": ["dnem:17.1"], "12А": []}

    async def cities(self) -> list[City]:
        return [City(600006, "м. Дніпро", None)]

    async def search_streets(self, city_id: int, query: str) -> list[Street]:
        return [Street(260800147, "вул. Братів Горобців")]

    async def search_buildings(self, city_id: int, street_id: int, query: str) -> list[Building]:
        return [
            Building(index, name, None)
            for index, name in enumerate(self.houses)
            if query.strip() in name
        ]

    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        return self.houses[building_name]


class FakeKyivSource:
    """One city, like YASNO's Kyiv."""

    async def cities(self) -> list[City]:
        raise AssertionError("the only city is known, nobody asks for it")

    async def search_streets(self, city_id: int, query: str) -> list[Street]:
        if query == "Хрещатик":
            return [Street(906, "вул. Хрещатик")]
        return [
            Street(1334, "бул. Шевченка Тараса"),
            Street(7, "просп. Тараса Шевченка"),
        ]

    async def search_buildings(self, city_id: int, street_id: int, query: str) -> list[Building]:
        return [Building(4, "4", None)]

    async def building_subqueues(
        self, city_id: int, street_id: int, building_name: str
    ) -> list[str]:
        return ["kem:20.1"]


class RecordingSession(BaseSession):
    """Records bot API calls instead of sending them; `errors` makes a method type fail.

    Sent and copied messages get ids from 1000 up, recorded in `results` next to `calls`.
    Like Telegram, copying skips the message ids in `uncopyable`; sending a message to a chat
    in `failing_chats` fails.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self.results: list[Any] = []
        self.errors: dict[type[TelegramMethod[Any]], Exception] = {}
        self.uncopyable: set[int] = set()
        self.failing_chats: set[int] = set()
        self._next_id = 1000

    async def close(self) -> None:
        pass

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109 (signature of BaseSession)
    ) -> Any:
        await asyncio.sleep(0)  # a real request lets other updates run meanwhile
        self.calls.append(method)
        if type(method) in self.errors:
            self.results.append(None)
            raise self.errors[type(method)]
        result: Any = True
        if isinstance(method, SendMessage) and method.chat_id in self.failing_chats:
            self.results.append(None)
            raise TelegramRetryAfter(method, "Too Many Requests: retry after 5", retry_after=5)
        if isinstance(method, SendMessage):
            chat = {"id": method.chat_id, "type": "private"}
            result = Message.model_validate(
                {"message_id": self._take_id(), "date": 0, "chat": chat, "text": method.text}
            )
        elif isinstance(method, CopyMessages):
            copyable = [item for item in method.message_ids if item not in self.uncopyable]
            result = [MessageId(message_id=self._take_id()) for _ in copyable]
        self.results.append(result)
        return result

    def _take_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        yield b""


class SettingsSubscriptions(Subscriptions):
    """Core's update_settings is not implemented in this worktree; this keeps changes in memory."""

    def __init__(self, repository: SqlRepository, alerts: Alerts | None = None) -> None:
        super().__init__(repository, alerts)
        self.stored: dict[int, dict[str, Any]] = {}

    async def update_settings(
        self,
        user_id: int,
        subscription_id: int,
        *,
        notify_on_update: bool | None = None,
        remind_before_off_min: int | None = None,
        remind_before_on_min: int | None = None,
        remind_exact: bool | None = None,
    ) -> Subscription | None:
        subscription = await self.get(user_id, subscription_id)
        if subscription is None:
            return None
        given = {
            "notify_on_update": notify_on_update,
            "remind_before_off_min": remind_before_off_min,
            "remind_before_on_min": remind_before_on_min,
            "remind_exact": remind_exact,
        }
        self.stored.setdefault(subscription_id, {}).update(
            {name: value for name, value in given.items() if value is not None}
        )
        return replace(subscription, **self.stored[subscription_id])


class Chat:
    def __init__(
        self,
        repository: SqlRepository,
        status: Status | None = None,
        admin_chat_id: int | None = None,
        alerts: Alerts | None = None,
        feedback: Feedback | None = None,
        outages: CurrentOutages | None = None,
        router_pilot: frozenset[int] = frozenset(),
    ) -> None:
        self.subscriptions = SettingsSubscriptions(repository, alerts)
        self.session = RecordingSession()
        self.bot = create_bot("123:abc", self.session)
        self.dispatcher: Dispatcher = build_dispatcher(
            self.subscriptions,
            {
                TOE: Catalog(repository, FakeCatalogSource()),
                VOE: Catalog(repository, FakeVolynSource(), cache_prefix="voe:"),
                LOE: Catalog(repository, FakeLvivSource(), cache_prefix="loe:"),
                HOE: Catalog(repository, FakeCatalogSource(), cache_prefix="hoe:"),
                DNIPRO: Catalog(repository, FakeDniproSource(), cache_prefix="yasno:"),
                KEM: Catalog(
                    repository,
                    FakeKyivSource(),
                    cache_prefix="kem:",
                    only_city=City(1, "м. Київ", None),
                ),
            },
            Schedules(repository),
            feedback or Feedback(repository),
            status=status,
            admin_chat_id=admin_chat_id,
            outages=outages,
            router_pilot=router_pilot,
        )
        self._update_id = 0

    async def say(self, text: str) -> None:
        entities = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        message = {
            "message_id": 1,
            "date": 0,
            "chat": CHAT,
            "from": USER,
            "text": text,
            "entities": entities if text.startswith("/") else [],
        }
        await self._feed({"message": message})

    async def send(self, message_id: int = 1, **fields: Any) -> None:
        """A message of any kind: `fields` are Bot API Message fields such as photo or reply_to_message."""
        await self._feed(
            {"message": {"message_id": message_id, "date": 0, "chat": CHAT, "from": USER, **fields}}
        )

    async def press(self, callback_data: keyboards.CallbackData) -> None:
        message = {"message_id": 1, "date": 0, "chat": CHAT, "text": "list"}
        callback = {
            "id": "1",
            "from": USER,
            "chat_instance": "x",
            "message": message,
            "data": callback_data.pack(),
        }
        await self._feed({"callback_query": callback})

    async def _feed(self, payload: dict[str, Any]) -> None:
        self._update_id += 1
        update = Update.model_validate(
            {"update_id": self._update_id, **payload}, context={"bot": self.bot}
        )
        await self.dispatcher.feed_update(self.bot, update)

    def last_inline_markup(self) -> InlineKeyboardMarkup:
        """Of the last message, sent or edited, that had buttons."""
        return [
            call.reply_markup
            for call in self.session.calls
            if isinstance(call, SendMessage | EditMessageText)
            and isinstance(call.reply_markup, InlineKeyboardMarkup)
        ][-1]

    async def press_button(self, text: str) -> None:
        """Presses the inline button with this text on the last message that had buttons."""
        markup = self.last_inline_markup()
        [button] = [b for row in markup.inline_keyboard for b in row if b.text == text]
        message = {"message_id": 1, "date": 0, "chat": CHAT, "text": "x"}
        callback = {
            "id": "1",
            "from": USER,
            "chat_instance": "x",
            "message": message,
            "data": button.callback_data,
        }
        await self._feed({"callback_query": callback})

    def last_reply_markup(self) -> Any:
        return [call for call in self.session.calls if isinstance(call, SendMessage)][
            -1
        ].reply_markup

    def sent_texts(self) -> list[str]:
        return [call.text for call in self.session.calls if isinstance(call, SendMessage)]

    def edited_texts(self) -> list[str]:
        return [call.text for call in self.session.calls if isinstance(call, EditMessageText)]

    def alerts(self) -> list[str | None]:
        return [
            call.text
            for call in self.session.calls
            if isinstance(call, AnswerCallbackQuery) and call.show_alert
        ]


@pytest.fixture
def chat(repository: SqlRepository) -> Chat:
    return Chat(repository)


async def test_unknown_user_is_asked_to_start_and_not_registered(chat: Chat) -> None:
    await chat.say("/list")

    assert chat.sent_texts() == [texts.START_FIRST]
    assert await chat.subscriptions.find_user("telegram", "1") is None


async def test_unknown_user_pressing_a_button_gets_an_alert(chat: Chat) -> None:
    await chat.press(keyboards.DayChoice(subscription_id=1, offset=0))

    assert chat.alerts() == [texts.START_FIRST]
    assert await chat.subscriptions.find_user("telegram", "1") is None


async def test_start_registers_the_user_and_unlocks_commands(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/list")

    assert chat.sent_texts() == [texts.GREETING, texts.ADD_FIRST, texts.NO_SUBSCRIPTIONS]
    assert await chat.subscriptions.find_user("telegram", "1") is not None


async def test_the_add_button_under_the_greeting_starts_the_wizard(chat: Chat) -> None:
    await chat.say("/start")
    await chat.press_button(texts.MENU_ADD)

    assert chat.sent_texts()[-1] == texts.ASK_REGION


async def test_a_returning_user_with_addresses_is_not_asked_to_add_one(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/start")

    assert chat.sent_texts()[-1] == texts.GREETING


async def test_my_addresses_offers_add_and_remove_buttons(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say(texts.MENU_LIST)
    await chat.press_button(texts.MENU_REMOVE)

    assert chat.sent_texts()[-1] == texts.REMOVE_PROMPT


async def test_an_inline_action_leaves_an_open_wizard(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.say(texts.MENU_LIST)
    await chat.press_button(texts.MENU_ADD)
    assert chat.sent_texts()[-1] == texts.ASK_REGION
    await chat.press(keyboards.Region(provider="toe"))

    await chat.press(keyboards.Action(name="remove"))
    sent_before = len(chat.sent_texts())
    await chat.say("бережани")  # would be the city search if the wizard were still open

    assert len(chat.sent_texts()) == sent_before


async def test_an_empty_list_offers_the_add_button(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say(texts.MENU_SCHEDULE)
    await chat.press_button(texts.MENU_ADD)

    assert chat.sent_texts()[-2:] == [texts.NO_SUBSCRIPTIONS, texts.ASK_REGION]


async def test_start_announces_a_new_user_to_the_admin(repository: SqlRepository) -> None:
    alerter = FakeAlerter()
    chat = Chat(repository, alerts=Alerts(alerter))

    await chat.say("/start")
    await chat.say("/start")

    assert alerter.alerts == [(AlertKind.NEW_USER, "Оля")]


def test_display_name_adds_the_username_when_there_is_one() -> None:
    olya = User(id=1, is_bot=False, first_name="Оля", last_name="Коваль", username="olya")

    assert display_name(olya) == "Оля Коваль @olya"
    assert display_name(olya.model_copy(update={"username": None})) == "Оля Коваль"


async def test_stale_button_does_not_bring_a_forgotten_user_back(chat: Chat) -> None:
    await chat.say("/start")
    await chat.press(keyboards.Decision(action="forget", accepted=True))
    await chat.press(keyboards.Decision(action="forget", accepted=False))

    assert chat.alerts() == [texts.START_FIRST]
    assert await chat.subscriptions.find_user("telegram", "1") is None


async def start_city_search(chat: Chat, *queries: str) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="toe"))
    for query in queries:
        await chat.say(query)


async def test_button_of_an_older_search_is_stale(chat: Chat) -> None:
    await start_city_search(chat, "тер", "бер")

    await chat.press(keyboards.Pick(kind="city", index=0, generation=1))

    assert chat.alerts() == [texts.STALE_BUTTON]
    assert chat.edited_texts() == [texts.ASK_CITY]  # the region button turned into the question
    await chat.press(keyboards.Pick(kind="city", index=0, generation=2))
    assert "Бережани" in chat.edited_texts()[1]


async def test_page_button_of_an_older_search_is_stale(chat: Chat) -> None:
    await start_city_search(chat, "тер", "бер")

    await chat.press(keyboards.Page(kind="city", number=1, generation=1))

    assert chat.alerts() == [texts.STALE_BUTTON]


async def test_button_index_outside_the_list_is_stale(chat: Chat) -> None:
    await start_city_search(chat, "тер")

    await chat.press(keyboards.Pick(kind="city", index=7, generation=1))

    assert chat.alerts() == [texts.STALE_BUTTON]


async def test_buttons_of_a_finished_wizard_do_not_match_the_next_one(chat: Chat) -> None:
    await start_city_search(chat, "тер")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="toe"))
    await chat.say("бер")

    await chat.press(keyboards.Pick(kind="city", index=0, generation=1))

    assert chat.alerts() == [texts.STALE_BUTTON]


async def test_pressing_a_button_twice_ignores_the_unmodified_message(chat: Chat) -> None:
    await start_city_search(chat, "бер")
    chat.session.errors[EditMessageText] = TelegramBadRequest(
        EditMessageText(text="x"), "Bad Request: message is not modified"
    )

    await chat.press(keyboards.Pick(kind="city", index=0, generation=1))


def answer_too_late(chat: Chat) -> None:
    chat.session.errors[AnswerCallbackQuery] = TelegramBadRequest(
        AnswerCallbackQuery(callback_query_id="1"),
        "Bad Request: query is too old and response timeout expired or query ID is invalid",
    )


async def test_a_press_answered_too_late_still_does_its_job(chat: Chat) -> None:
    """12.12 in production: a button pressed during a deploy reached the new container too late."""
    await add_address(chat, "5")
    answer_too_late(chat)

    await chat.press_button(texts.BUTTON_SAVE)

    assert chat.sent_texts()[-1] == texts.ADDED.format(label="Дім")


async def test_an_alert_too_late_for_a_popup_comes_as_a_message(chat: Chat) -> None:
    """A deploy forgets the wizard, so its buttons pressed meanwhile are both stale and late."""
    await chat.say("/start")
    answer_too_late(chat)

    await chat.press(keyboards.Pick(kind="city", index=0, generation=1))

    assert chat.sent_texts()[-1] == texts.STALE_BUTTON


async def test_a_late_alert_reaches_the_chat_of_an_inaccessible_message(
    chat: Chat,
) -> None:
    message = InaccessibleMessage(chat=ChatType(**CHAT), message_id=1)
    callback = CallbackQuery(
        id="1", from_user=User(**USER), chat_instance="x", message=message
    ).as_(chat.bot)
    message.as_(chat.bot)
    answer_too_late(chat)

    await alert(callback, texts.STALE_BUTTON)

    assert chat.sent_texts() == [texts.STALE_BUTTON]


@pytest.mark.parametrize("shortcut", ["add", "remove"])
async def test_a_slow_shortcut_does_not_close_the_flow_opened_after_it(
    chat: Chat, shortcut: keyboards.ActionName
) -> None:
    """Updates that piled up during a deploy are handled side by side."""
    await chat.say("/start")
    make_request = chat.session.make_request

    async def open_wizard_meanwhile(
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109
    ) -> Any:
        if isinstance(method, AnswerCallbackQuery):
            chat.session.make_request = make_request  # type: ignore[method-assign]
            await chat.say("/add")
            await chat.press(keyboards.Region(provider=TOE))
        return await make_request(bot, method, timeout)

    chat.session.make_request = open_wizard_meanwhile  # type: ignore[assignment]
    await chat.press(keyboards.Action(name=shortcut))

    await chat.say("бережанка")

    assert chat.sent_texts()[-1] == texts.ASK_STREET.format(city="Бережанка")


async def test_other_answer_errors_are_not_swallowed(chat: Chat) -> None:
    await start_city_search(chat, "бер")
    chat.session.errors[AnswerCallbackQuery] = TelegramBadRequest(
        AnswerCallbackQuery(callback_query_id="1"), "Bad Request: MESSAGE_TOO_LONG"
    )

    with pytest.raises(TelegramBadRequest):
        await chat.press(keyboards.Pick(kind="city", index=0, generation=1))


async def test_other_telegram_errors_are_not_swallowed(chat: Chat) -> None:
    await start_city_search(chat, "бер")
    chat.session.errors[EditMessageText] = TelegramBadRequest(
        EditMessageText(text="x"), "Bad Request: can't parse entities"
    )

    with pytest.raises(TelegramBadRequest):
        await chat.press(keyboards.Pick(kind="city", index=0, generation=1))


async def test_a_single_search_result_is_chosen_without_a_button(chat: Chat) -> None:
    await start_city_search(chat, "бережани")

    assert chat.sent_texts()[-1] == texts.ASK_STREET.format(city="Бережани")


async def test_a_partial_single_match_still_asks_to_confirm(chat: Chat) -> None:
    await start_city_search(chat, "ережани")

    assert chat.sent_texts()[-1] == texts.CHOOSE_CITY


async def add_address(chat: Chat, building: str) -> None:
    await start_city_search(chat, "бережани", "руська", building)


async def test_start_and_a_finished_add_show_the_phone_menu(chat: Chat) -> None:
    await chat.say("/start")
    [markup] = [
        call.reply_markup
        for call in chat.session.calls
        if isinstance(call, SendMessage) and call.text == texts.GREETING
    ]
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert markup.is_persistent and markup.resize_keyboard
    assert [[button.text for button in row] for row in markup.keyboard] == [
        ["📅 Графік", "⏭ Що далі"],
        ["📋 Мої адреси", "⚙️ Налаштування"],
        ["❓ Допомога", "✉️ Написати розробнику"],
    ]

    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    assert chat.sent_texts()[-1] == texts.ADDED.format(label="Дім")
    assert isinstance(chat.last_reply_markup(), ReplyKeyboardMarkup)


async def test_remove_and_cancelled_forget_show_the_menu_and_forget_removes_it(
    chat: Chat,
) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/remove")
    await chat.press_button("Дім")
    await chat.press_button(texts.BUTTON_REMOVE)
    assert chat.sent_texts()[-1] == texts.REMOVED
    assert isinstance(chat.last_reply_markup(), ReplyKeyboardMarkup)

    await chat.say("/forget")
    await chat.press_button(texts.BUTTON_CANCEL)
    assert chat.sent_texts()[-1] == texts.CANCELLED
    assert isinstance(chat.last_reply_markup(), ReplyKeyboardMarkup)

    await chat.say("/forget")
    await chat.press_button(texts.BUTTON_FORGET)
    assert chat.sent_texts()[-1] == texts.FORGOTTEN
    assert isinstance(chat.last_reply_markup(), ReplyKeyboardRemove)


async def test_removing_an_address_asks_for_confirmation(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    user_id = await chat.subscriptions.find_user("telegram", "1")
    assert user_id is not None

    await chat.say("/remove")
    await chat.press_button("Дім")
    assert chat.edited_texts()[-1] == (
        "Видалити адресу «Дім» (Бережани, вул. Руська, 5)? Це не можна скасувати."
    )
    assert len(await chat.subscriptions.of_user(user_id)) == 1

    await chat.press_button(texts.BUTTON_CANCEL)
    assert chat.edited_texts()[-1] == texts.CANCELLED
    assert len(await chat.subscriptions.of_user(user_id)) == 1


async def test_adding_the_same_address_again_names_the_saved_one(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.subscriptions.rename(1, 1, "Мама <3")

    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    assert chat.sent_texts()[-1] == texts.ALREADY_ADDED.format(label="Мама &lt;3")
    assert isinstance(chat.last_reply_markup(), ReplyKeyboardMarkup)
    assert len(await chat.subscriptions.of_user(1)) == 1


async def test_addresses_with_the_same_name_are_told_apart_by_the_building(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await add_address(chat, "96")
    await chat.press_button(texts.BUTTON_ALL_QUEUES)
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/remove")
    assert button_texts(chat.last_reply_markup()) == [
        ["Дім – вул. Руська, 5, Бережани"],
        ["Дім – вул. Руська, 96, Бережани"],
    ]

    await chat.subscriptions.rename(1, 2, "Робота")
    await chat.say("/remove")
    assert button_texts(chat.last_reply_markup()) == [["Дім"], ["Робота"]]


async def test_the_same_street_and_house_in_two_towns_are_told_apart(chat: Chat) -> None:
    for query in ("бережани", "бережанка"):
        await start_city_search(chat, query, "руська", "5")
        await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/settings")

    assert button_texts(chat.last_reply_markup()) == [
        ["Дім – вул. Руська, 5, Бережани"],
        ["Дім – вул. Руська, 5, Бережанка"],
    ]


async def test_next_offers_the_regions_outages_page(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/next")

    assert chat.last_reply_markup() == keyboards.outages_keyboard("toe")


async def test_next_for_an_address_chosen_from_several_offers_the_outages_page(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.press(keyboards.SubscriptionChoice(action="next", subscription_id=1))

    edits = [call for call in chat.session.calls if isinstance(call, EditMessageText)]
    assert edits[-1].reply_markup == keyboards.outages_keyboard("toe")


async def test_next_says_that_the_schedule_does_not_apply_in_the_district(
    chat: Chat, repository: SqlRepository
) -> None:
    now = datetime.now(UTC)
    today = now.astimezone(KYIV).date()
    await chat.say("/start")
    city, street, building = City(5, "Ківерці", None), Street(6, "Садова"), Building(7, "1", None)
    await chat.subscriptions.add(1, "Дім", city, street, building, ["voe:2.1"], ["voe:2.1"], now)
    slots = day_slots("1" * 48)
    version = ScheduleVersion("voe:2.1", today, now, "hash", slots, now)
    await repository.save_version(version, [])
    await repository.store_catalog(VOE_SETTLEMENTS_KEY, [[5, "Ківерці", "Луцький"]], now)
    days = {today.isoformat(): ["Ковельський"]}
    await repository.store_catalog(VOE_DISTRICTS_KEY, {"days": days, "unreadable": []}, now)

    await chat.say("/next")

    assert chat.sent_texts()[-1] == (
        "✅ <b>Сьогодні у твоєму районі без обмежень</b>\n"
        "Графік лише для районів: Ковельський.\n\n"
        "<b>Дім</b>: найближчим часом змін не заплановано."
    )


class FakeOutageSource:
    """A cable fault on вул. Руська 5, the address `add_address(chat, "5")` saves."""

    async def emergency_outages(
        self, city_id: int, street_id: int, buildings: Collection[str] = ()
    ) -> list[PlannedWork]:
        now = datetime.now(UTC)
        fault = PlannedWork(1, 1, now - timedelta(hours=1), now + timedelta(hours=2), "", ("5",))
        return [fault]

    async def planned_works(
        self, city_id: int, street_id: int, after: datetime, buildings: Collection[str] = ()
    ) -> list[PlannedWork]:
        return []


@pytest.fixture
def emergency_chat(repository: SqlRepository) -> Chat:
    return Chat(repository, outages=CurrentOutages({"toe": FakeOutageSource()}))


async def test_next_starts_with_an_emergency_outage_on_the_building(emergency_chat: Chat) -> None:
    await add_address(emergency_chat, "5")
    await emergency_chat.press_button(texts.BUTTON_SAVE)

    await emergency_chat.say("/next")

    assert emergency_chat.sent_texts()[-1].startswith("⚠️ <b>Зараз аварійне відключення</b>")


async def test_an_empty_day_after_a_fresh_poll_is_shown_as_not_published(
    chat: Chat, repository: SqlRepository
) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    [subscription] = await repository.all_subscriptions()
    for queue in subscription.subqueues:
        await repository.mark_polled(queue, datetime.now(UTC))

    await chat.press(keyboards.DayChoice(subscription_id=1, offset=0))

    assert texts.NOT_PUBLISHED_TODAY in chat.edited_texts()[-1]


async def test_only_todays_schedule_shows_the_emergency_outage(emergency_chat: Chat) -> None:
    await add_address(emergency_chat, "5")
    await emergency_chat.press_button(texts.BUTTON_SAVE)

    await emergency_chat.press(keyboards.DayChoice(subscription_id=1, offset=0))
    await emergency_chat.press(keyboards.DayChoice(subscription_id=1, offset=1))

    today, tomorrow = emergency_chat.edited_texts()[-2:]
    assert today.startswith("⚠️")
    assert not tomorrow.startswith("⚠️")


@pytest.mark.parametrize(
    ("button", "command"),
    [
        (texts.MENU_SCHEDULE, "/schedule"),
        (texts.MENU_NEXT, "/next"),
        (texts.MENU_LIST, "/list"),
        (texts.MENU_ADD, "/add"),
        (texts.MENU_SETTINGS, "/settings"),
        (texts.MENU_REMOVE, "/remove"),
        (texts.MENU_HELP, "/help"),
        (texts.MENU_FEEDBACK, "/feedback"),
        (texts.MENU_FEEDBACK_OLD, "/feedback"),
    ],
)
async def test_each_menu_button_runs_the_command_handler(
    chat: Chat, button: str, command: str
) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say(command)
    await chat.say(button)

    *_, by_command, by_button = chat.sent_texts()
    assert by_button == by_command


@pytest.mark.parametrize("button", [texts.MENU_SCHEDULE, texts.MENU_SETTINGS])
async def test_menu_button_in_the_middle_of_the_wizard_leaves_it(chat: Chat, button: str) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="toe"))
    await chat.say("бережани")
    assert chat.sent_texts()[-1] == texts.ASK_STREET.format(city="Бережани")

    await chat.say(button)
    assert chat.sent_texts()[-1] == texts.NO_SUBSCRIPTIONS

    sent_before = len(chat.sent_texts())
    await chat.say("руська")  # would be the street search if the wizard were still open
    assert len(chat.sent_texts()) == sent_before


async def test_single_queue_building_skips_the_queue_choice(chat: Chat) -> None:
    await add_address(chat, "5")

    assert "Підчерга 4.1" in chat.sent_texts()[-1]


async def test_building_in_several_queues_asks_which_to_track(chat: Chat) -> None:
    await add_address(chat, "96")
    assert chat.sent_texts()[-1] == texts.CHOOSE_QUEUES.format(queues="2.2, 4.1")

    await chat.press_button("Черга 2.2")
    assert "Черги 2.2 (стежу), 4.1" in chat.edited_texts()[-1]
    await chat.press_button(texts.BUTTON_SAVE)

    [subscription] = await chat.subscriptions.of_user(1)
    assert subscription.tracked_subqueues == ("2.2",)
    assert subscription.subqueues == ("2.2", "4.1")


async def test_all_queues_choice_tracks_every_queue(chat: Chat) -> None:
    await add_address(chat, "96")

    await chat.press_button(texts.BUTTON_ALL_QUEUES)
    assert "Черги 2.2 і 4.1" in chat.edited_texts()[-1]
    await chat.press_button(texts.BUTTON_SAVE)

    [subscription] = await chat.subscriptions.of_user(1)
    assert subscription.tracked_subqueues == ("2.2", "4.1")


async def test_untracked_queue_can_be_viewed_with_its_button(
    chat: Chat, repository: SqlRepository
) -> None:
    await add_address(chat, "96")
    await chat.press_button("Черга 2.2")
    await chat.press_button(texts.BUTTON_SAVE)
    now = datetime.now(UTC)
    slots = {f"{hour:02d}:{minute:02d}": "0" for hour in range(24) for minute in (0, 30)}
    for queue in ("2.2", "4.1"):
        version = ScheduleVersion(queue, now.date(), now, data_hash(slots), slots, now)
        await repository.save_version(version, [])

    await chat.say("/schedule")
    await chat.press_button(texts.TODAY)
    assert "Підчерга 2.2" in chat.edited_texts()[-1]

    await chat.press_button("Черга 4.1")
    assert "Підчерга 4.1" in chat.edited_texts()[-1]
    assert "Підчерга 2.2" not in chat.edited_texts()[-1]


@pytest.mark.parametrize("provider", ["voe", "loe", "hoe", "dnem", "cek"])
async def test_untracked_queue_outside_ternopil_can_be_viewed_with_its_button(
    chat: Chat, repository: SqlRepository, provider: str
) -> None:
    await chat.say("/start")
    now = datetime.now(UTC)
    queues = [f"{provider}:2.2", f"{provider}:4.1"]
    await chat.subscriptions.add(
        1,
        "Дім",
        City(7, "Місто", None),
        Street(8, "Садова"),
        Building(9, "1", None),
        queues,
        queues[:1],
        now,
    )
    slots = {f"{hour:02d}:{minute:02d}": "0" for hour in range(24) for minute in (0, 30)}
    for queue in queues:
        version = ScheduleVersion(queue, now.date(), now, data_hash(slots), slots, now)
        await repository.save_version(version, [])

    await chat.say("/schedule")
    await chat.press_button(texts.TODAY)
    assert "Підчерга 2.2" in chat.edited_texts()[-1]

    await chat.press_button(f"Черга {queue_name(queues[1])}")
    assert "Підчерга 4.1" in chat.edited_texts()[-1]
    assert "Підчерга 2.2" not in chat.edited_texts()[-1]


def button_texts(markup: Any) -> list[list[str]]:
    return [[button.text for button in row] for row in markup.inline_keyboard]


async def test_settings_shows_the_state_and_each_press_edits_the_same_message(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/settings")

    assert chat.sent_texts()[-1] == "\n".join(
        [
            "⚙️ Налаштування для <b>Дім</b>",
            "Сповіщення про оновлення графіка, планові й аварійні відключення: увімкнено",
            "🪫 Нагадати перед вимкненням: 30 хв",
            "🔋 Нагадати перед поверненням світла: без",
            "⏱ Нагадувати до: можливого відключення 🟡",
        ]
    )
    assert button_texts(chat.last_reply_markup()) == [
        ["✅ Сповіщення про оновлення"],
        ["🪫 Нагадати до вимкнення: 30 хв"],
        ["🔋 Нагадати до повернення: без"],
        ["⏱ Нагадувати до: можливого 🟡"],
        ["✏️ Змінити назву"],
    ]

    await chat.press_button("✅ Сповіщення про оновлення")
    await chat.press_button("🪫 Нагадати до вимкнення: 30 хв")
    await chat.press_button("🔋 Нагадати до повернення: без")
    await chat.press_button("⏱ Нагадувати до: можливого 🟡")

    assert chat.subscriptions.stored == {
        1: {
            "notify_on_update": False,
            "remind_before_off_min": 60,
            "remind_before_on_min": 15,
            "remind_exact": True,
        }
    }
    assert chat.edited_texts()[-1].splitlines()[1:] == [
        "Сповіщення про оновлення графіка, планові й аварійні відключення: вимкнено",
        "🪫 Нагадати перед вимкненням: 60 хв",
        "🔋 Нагадати перед поверненням світла: 15 хв",
        "⏱ Нагадувати до: точного відключення 🔴",
    ]
    edited_markup = [call for call in chat.session.calls if isinstance(call, EditMessageText)][
        -1
    ].reply_markup
    assert button_texts(edited_markup) == [
        ["🚫 Сповіщення про оновлення"],
        ["🪫 Нагадати до вимкнення: 60 хв"],
        ["🔋 Нагадати до повернення: 15 хв"],
        ["⏱ Нагадувати до: точного 🔴"],
        ["✏️ Змінити назву"],
    ]


async def test_settings_of_an_address_chosen_from_several(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.press(keyboards.SubscriptionChoice(action="settings", subscription_id=1))

    assert chat.edited_texts()[-1].startswith("⚙️ Налаштування для <b>Дім</b>")


async def test_rename_an_address_from_its_settings(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.say("/settings")

    await chat.press_button(texts.BUTTON_RENAME)
    assert chat.edited_texts()[-1] == texts.ASK_NEW_LABEL.format(label="Дім")

    await chat.say("  Терник  ")

    [home] = await chat.subscriptions.of_user(1)
    assert home.label == "Терник"
    assert chat.sent_texts()[-2] == texts.RENAMED.format(label="Терник")
    assert chat.sent_texts()[-1].startswith("⚙️ Налаштування для <b>Терник</b>")

    await chat.say("Ще одна назва")  # the dialogue is over, this is not a rename
    [home] = await chat.subscriptions.of_user(1)
    assert home.label == "Терник"


async def test_rename_cuts_a_long_label(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.press(keyboards.SubscriptionChoice(action="rename", subscription_id=1))

    await chat.say("я" * 100)
    [home] = await chat.subscriptions.of_user(1)
    assert home.label == "я" * texts.LABEL_MAX_LENGTH


async def test_rename_is_left_by_cancel_or_a_menu_button(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.press(keyboards.SubscriptionChoice(action="rename", subscription_id=1))
    await chat.press_button(texts.BUTTON_CANCEL)
    assert chat.edited_texts()[-1].startswith("⚙️ Налаштування для <b>Дім</b>")
    await chat.say("Терник")

    await chat.press(keyboards.SubscriptionChoice(action="rename", subscription_id=1))
    await chat.say(texts.MENU_LIST)
    await chat.say("Терник")

    [home] = await chat.subscriptions.of_user(1)
    assert home.label == "Дім"


async def test_rename_asks_again_for_a_photo_or_an_invisible_name(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.press(keyboards.SubscriptionChoice(action="rename", subscription_id=1))

    await chat.send(photo=[{"file_id": "a", "file_unique_id": "a", "width": 1, "height": 1}])
    await chat.send(text="\u3000")  # Telegram keeps it, Python's strip() does not

    assert chat.sent_texts()[-2:] == [texts.ASK_NEW_LABEL.format(label="Дім")] * 2
    await chat.say("Терник")
    [home] = await chat.subscriptions.of_user(1)
    assert home.label == "Терник"


async def test_a_stale_rename_cancel_leaves_the_add_wizard_alone(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.press(keyboards.SubscriptionChoice(action="rename", subscription_id=1))
    await chat.say("Терник")

    await chat.say("/add")
    await chat.press(keyboards.Decision(action="rename", accepted=False))

    assert chat.alerts()[-1] == texts.STALE_BUTTON


async def test_rename_of_an_address_removed_meanwhile_is_reported(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    await chat.press(keyboards.SubscriptionChoice(action="rename", subscription_id=1))
    await chat.subscriptions.remove(1, 1)

    await chat.say("Терник")

    assert chat.sent_texts()[-1] == texts.ADDRESS_GONE


async def test_setting_of_a_missing_address_is_reported_and_stores_nothing(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.press(
        keyboards.SettingChange(subscription_id=99, field="remind_before_off_min", value=15)
    )

    assert chat.edited_texts()[-1] == texts.ADDRESS_GONE
    assert chat.subscriptions.stored == {}


@pytest.mark.parametrize(
    ("field", "value"),
    [("remind_before_off_min", 45), ("notify_on_update", 2), ("remind_exact", 2), ("label", 1)],
)
async def test_unknown_setting_is_a_stale_button(chat: Chat, field: str, value: int) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.press(keyboards.SettingChange(subscription_id=1, field=field, value=value))

    assert chat.alerts() == [texts.STALE_BUTTON]
    assert chat.subscriptions.stored == {}


async def test_pressing_the_same_setting_twice_ignores_the_unmodified_message(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    chat.session.errors[EditMessageText] = TelegramBadRequest(
        EditMessageText(text="x"), "Bad Request: message is not modified"
    )

    await chat.press(
        keyboards.SettingChange(subscription_id=1, field="remind_before_on_min", value=0)
    )


class FakeStatus:
    async def report(self) -> StatusReport:
        return StatusReport("0.1.0", 2, 3, 0, (), timedelta(minutes=15))


async def test_status_is_answered_to_the_admin_chat(repository: SqlRepository) -> None:
    chat = Chat(repository, status=FakeStatus(), admin_chat_id=CHAT["id"])  # type: ignore[arg-type]
    await chat.say("/start")
    await chat.say("/status")

    assert "0.1.0" in chat.sent_texts()[-1]


async def test_status_is_ignored_in_other_chats(repository: SqlRepository) -> None:
    chat = Chat(repository, status=FakeStatus(), admin_chat_id=999)  # type: ignore[arg-type]
    await chat.say("/start")
    await chat.say("/status")

    assert chat.sent_texts() == [texts.GREETING, texts.ADD_FIRST]


async def test_a_volyn_address_is_saved_with_its_namespaced_queue(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="voe"))
    await chat.press_button(texts.BUTTON_BY_ADDRESS)
    await chat.say("ківерці")
    await chat.say("незалежності")
    await chat.say("19")

    assert "6.1" in chat.sent_texts()[-1]
    assert "voe" not in chat.sent_texts()[-1]
    await chat.press_button(texts.BUTTON_SAVE)
    user_id = await chat.subscriptions.find_user("telegram", "1")
    assert user_id is not None
    [home] = await chat.subscriptions.of_user(user_id)
    assert (home.city_name, home.subqueues) == ("Ківерці", ("voe:6.1",))


async def test_a_lviv_address_is_saved_with_its_namespaced_queue(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="loe"))
    await chat.press_button(texts.BUTTON_BY_ADDRESS)
    await chat.say("львів")
    await chat.say("Ринок. пл.")
    await chat.say("3")

    assert "3.1" in chat.sent_texts()[-1]
    assert "loe" not in chat.sent_texts()[-1]
    await chat.press_button(texts.BUTTON_SAVE)
    user_id = await chat.subscriptions.find_user("telegram", "1")
    assert user_id is not None
    [home] = await chat.subscriptions.of_user(user_id)
    assert (home.city_name, home.subqueues) == ("Львів", ("loe:3.1",))


async def test_a_volyn_building_outside_the_schedules_is_refused(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="voe"))
    await chat.press_button(texts.BUTTON_BY_ADDRESS)
    for text in ("ківерці", "незалежності", "22"):
        await chat.say(text)

    assert chat.sent_texts()[-1] == texts.NO_SCHEDULE_FOR_ADDRESS.format(
        address="Ківерці, Незалежності, 22"
    )


async def test_an_unknown_region_button_is_stale(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="xyz"))

    assert chat.alerts() == [texts.STALE_BUTTON]


async def test_settings_toggle_one_queue_of_several_but_never_the_last(chat: Chat) -> None:
    await add_address(chat, "96")
    await chat.press_button(texts.BUTTON_ALL_QUEUES)
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/settings")
    assert button_texts(chat.last_reply_markup())[:2] == [["✅ Черга 2.2"], ["✅ Черга 4.1"]]

    await chat.press_button("✅ Черга 2.2")
    [subscription] = await chat.subscriptions.of_user(1)
    assert subscription.tracked_subqueues == ("4.1",)
    edited_markup = [call for call in chat.session.calls if isinstance(call, EditMessageText)][
        -1
    ].reply_markup
    assert button_texts(edited_markup)[:2] == [["🚫 Черга 2.2"], ["✅ Черга 4.1"]]

    await chat.press_button("✅ Черга 4.1")
    assert chat.alerts() == [texts.LAST_TRACKED_QUEUE]
    [subscription] = await chat.subscriptions.of_user(1)
    assert subscription.tracked_subqueues == ("4.1",)


async def test_settings_of_a_single_queue_address_have_no_queue_buttons(chat: Chat) -> None:
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.say("/settings")

    buttons = [text for row in button_texts(chat.last_reply_markup()) for text in row]
    assert not [text for text in buttons if "Черга" in text]


async def test_queue_button_of_a_queue_the_address_no_longer_has_is_stale(chat: Chat) -> None:
    await add_address(chat, "96")
    await chat.press_button(texts.BUTTON_ALL_QUEUES)
    await chat.press_button(texts.BUTTON_SAVE)

    await chat.press(keyboards.QueueTracking(subscription_id=1, queue="9.9", tracked=False))

    assert chat.alerts() == [texts.STALE_BUTTON]


async def open_dnipro_street(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press(keyboards.Region(provider="dnipro"))
    await chat.press_button(texts.BUTTON_BY_ADDRESS)
    await chat.say("дніпро")
    await chat.say("Братів Горобців")


async def test_a_dnipro_street_asks_for_the_house_number(chat: Chat) -> None:
    await open_dnipro_street(chat)

    assert chat.sent_texts()[-1] == texts.ASK_BUILDING_NUMBER.format(street="вул. Братів Горобців")


async def test_a_typed_dnipro_house_is_saved_with_its_operator(chat: Chat) -> None:
    await open_dnipro_street(chat)
    await chat.say("12")

    assert "17.1 (ДТЕК)" in chat.sent_texts()[-1]
    await chat.press_button(texts.BUTTON_SAVE)
    [home] = await chat.subscriptions.of_user(1)
    assert (home.city_name, home.address.building_name, home.subqueues) == (
        "м. Дніпро",
        "12",
        ("dnem:17.1",),
    )


async def test_a_part_of_a_number_offers_the_matching_houses(chat: Chat) -> None:
    await open_dnipro_street(chat)
    await chat.say("1")

    assert button_texts(chat.last_reply_markup())[0] == ["10", "12", "12А"]


async def test_a_house_of_both_operators_offers_both_queues(chat: Chat) -> None:
    await open_dnipro_street(chat)
    await chat.say("1")
    await chat.press_button("10")

    assert chat.edited_texts()[-1] == texts.CHOOSE_QUEUES.format(queues="1.2 (ЦЕК), 17.1 (ДТЕК)")


async def test_an_unknown_dnipro_house_asks_again(chat: Chat) -> None:
    await open_dnipro_street(chat)
    await chat.say("99")

    assert chat.sent_texts()[-1] == texts.NOTHING_FOUND


async def test_a_dnipro_house_outside_the_schedules_is_refused(chat: Chat) -> None:
    await open_dnipro_street(chat)
    await chat.say("12А")

    assert chat.sent_texts()[-1] == texts.NO_SCHEDULE_FOR_ADDRESS.format(
        address="м. Дніпро, вул. Братів Горобців, 12А"
    )


async def test_kyiv_goes_straight_to_the_street(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button("Київ (місто)")
    await chat.press_button(texts.BUTTON_BY_ADDRESS)

    assert chat.edited_texts()[-1] == texts.ASK_STREET.format(city="м. Київ")

    await chat.say("Хрещатик")
    await chat.say("4")
    await chat.press_button(texts.BUTTON_SAVE)

    [home] = await chat.subscriptions.of_user(1)
    assert (home.city_name, home.street_name, home.address.building_name, home.subqueues) == (
        "м. Київ",
        "вул. Хрещатик",
        "4",
        ("kem:20.1",),
    )


@pytest.mark.parametrize("typed", ["вул. Шевченка Тараса", "вул. Тараса Шевченка"])
async def test_a_searched_street_with_namesakes_is_never_picked_for_the_user(
    chat: Chat, typed: str
) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button("Київ (місто)")
    await chat.press_button(texts.BUTTON_BY_ADDRESS)
    await chat.say(typed)

    assert chat.sent_texts()[-1] == texts.CHOOSE_STREET
    assert sorted(button_texts(chat.last_reply_markup())[:2]) == [
        ["бул. Шевченка Тараса"],
        ["просп. Тараса Шевченка"],
    ]


async def open_oblast_queues(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button("Київська")


async def test_the_kyiv_oblast_queue_is_picked_by_hand(chat: Chat) -> None:
    await open_oblast_queues(chat)

    assert "https://www.dtek-krem.com.ua/ua/shutdowns" in chat.edited_texts()[-1]
    assert button_texts(chat.last_inline_markup()) == [
        ["1.1", "1.2", "2.1", "2.2"],
        ["3.1", "3.2", "4.1", "4.2"],
        ["5.1", "5.2", "6.1", "6.2"],
        ["Скасувати"],
    ]

    await chat.press_button("2.1")
    assert "<b>Київська область, черга 2.1</b>" in chat.edited_texts()[-1]
    await chat.say("Друзі")
    await chat.press_button(texts.BUTTON_SAVE)

    [friends] = await chat.subscriptions.of_user(1)
    assert (friends.label, friends.subqueues, friends.tracked_subqueues) == (
        "Друзі",
        ("krem:2.1",),
        ("krem:2.1",),
    )
    await chat.say("/list")
    assert "• <b>Друзі</b> – Київська область, черга 2.1" in chat.sent_texts()[-1].splitlines()


async def test_the_same_oblast_queue_is_not_added_twice_but_another_one_is(chat: Chat) -> None:
    for queue in ("2.1", "2.1", "3.2"):
        await open_oblast_queues(chat)
        await chat.press_button(queue)
        await chat.press_button(texts.BUTTON_SAVE)

    homes = await chat.subscriptions.of_user(1)
    assert [home.subqueues for home in homes] == [("krem:2.1",), ("krem:3.2",)]
    await chat.say("/remove")
    assert button_texts(chat.last_reply_markup())[:2] == [["Черга 2.1"], ["Черга 3.2"]]


async def open_queues(chat: Chat, region: str) -> list[list[str]]:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button(region)
    await chat.press_button(texts.BUTTON_BY_QUEUE)
    return button_texts(chat.last_inline_markup())[:-1]


async def test_a_queue_is_picked_instead_of_the_address(chat: Chat) -> None:
    assert await open_queues(chat, "Волинська") == [
        ["1.1", "1.2", "2.1", "2.2"],
        ["3.1", "3.2", "4.1", "4.2"],
        ["5.1", "5.2", "6.1", "6.2"],
    ]

    await chat.press_button("2.1")
    assert "<b>Волинська область, черга 2.1</b>" in chat.edited_texts()[-1]
    await chat.press_button(texts.BUTTON_SAVE)

    [added] = await chat.subscriptions.of_user(1)
    assert (added.label, added.subqueues, added.by_queue) == ("Черга 2.1", ("voe:2.1",), True)


async def test_the_same_queue_of_two_regions_is_two_subscriptions(chat: Chat) -> None:
    for region in ("Волинська", "Львівська"):
        await open_queues(chat, region)
        await chat.press_button("2.1")
        await chat.press_button(texts.BUTTON_SAVE)

    added = await chat.subscriptions.of_user(1)
    assert [(one.city_name, one.subqueues) for one in added] == [
        ("Волинська область", ("voe:2.1",)),
        ("Львівська область", ("loe:2.1",)),
    ]


async def test_all_sixty_kyiv_queues_fit_on_the_screen(chat: Chat) -> None:
    rows = await open_queues(chat, "Київ (місто)")
    assert (rows[0], rows[-1][-1], len(rows)) == (
        ["1.1", "2.1", "3.1", "4.1", "5.1", "6.1"],
        "60.1",
        10,
    )

    await chat.press_button("37.1")
    assert "<b>Київ, черга 37.1</b>" in chat.edited_texts()[-1]


async def test_a_dnipro_queue_names_its_operator(chat: Chat) -> None:
    rows = await open_queues(chat, "Дніпропетровська")
    assert rows[0] == ["1.1 (ДТЕК)", "2.1 (ДТЕК)", "3.1 (ДТЕК)"]
    assert sum(map(len, rows)) == 30

    for queue in ("1.1 (ДТЕК)", "1.1 (ЦЕК)"):
        await open_queues(chat, "Дніпропетровська")
        await chat.press_button(queue)
        await chat.press_button(texts.BUTTON_SAVE)

    added = await chat.subscriptions.of_user(1)
    assert [one.subqueues for one in added] == [("dnem:1.1",), ("cek:1.1",)]


@pytest.mark.parametrize(
    ("region", "outages"),
    [("Волинська", True), ("Львівська", True), ("Хмельницька", True), ("Київ (місто)", False)],
)
async def test_the_choice_says_what_an_address_gives(
    chat: Chat, region: str, outages: bool
) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button(region)

    assert button_texts(chat.last_inline_markup())[:2] == [
        [texts.BUTTON_BY_ADDRESS],
        [texts.BUTTON_BY_QUEUE],
    ]
    assert ("аварійні" in chat.edited_texts()[-1]) is outages


async def test_ternopil_asks_for_the_address_at_once(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button("Тернопільська")

    assert chat.edited_texts()[-1] == texts.ASK_CITY


async def test_text_instead_of_the_choice_points_to_the_buttons(chat: Chat) -> None:
    await chat.say("/start")
    await chat.say("/add")
    await chat.press_button("Волинська")
    await chat.say("Ківерці")

    assert chat.sent_texts()[-1] == texts.PICK_BUTTON
