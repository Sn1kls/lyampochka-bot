from datetime import datetime
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BotCommandScopeChat, InlineKeyboardMarkup

from poweron.adapters.db.repository import SqlRepository
from poweron.adapters.telegram import handlers, texts
from poweron.adapters.telegram.bot import publish_profile
from poweron.adapters.telegram.render import render_router_reminder
from poweron.core.domain.models import MessageKind
from tests.services.conftest import TODAY
from tests.services.test_schedules import kyiv
from tests.telegram.test_handlers import Chat, add_address, button_texts
from tests.telegram.test_notifier import FakeBot, notifier_with

PILOT_CHAT_ID = 1
PAYLOAD = {
    "subscription_id": 1,
    "label": "Дім <&>",
    "address_count": 1,
    "minutes": 10,
    "at": kyiv(TODAY, 20).isoformat(),
}


@pytest.fixture
async def chat(repository: SqlRepository) -> Chat:
    """A pilot user with one address."""
    chat = Chat(repository, router_pilot=frozenset({PILOT_CHAT_ID}))
    await add_address(chat, "5")
    await chat.press_button(texts.BUTTON_SAVE)
    return chat


def clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(handlers, "_now", lambda: moment)


async def test_router_is_for_the_pilot_only(repository: SqlRepository) -> None:
    stranger = Chat(repository)
    await add_address(stranger, "5")
    await stranger.press_button(texts.BUTTON_SAVE)
    sent_before = stranger.sent_texts()

    await stranger.say("/router")

    assert stranger.sent_texts() == sent_before


async def test_router_card_goes_from_off_to_powerbank_and_back(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock(monkeypatch, kyiv(TODAY, 9, 10))

    await chat.say("/router")
    assert chat.sent_texts()[-1] == (
        "🔌 <b>Дім</b>: за роутером не стежу.\n\n"
        "Увімкни, і я нагадаю перемкнути його на павербанк за 10 і за 5 хв до вимкнення."
    )
    assert button_texts(chat.last_reply_markup()) == [["Стежити за роутером"]]

    await chat.press_button("Стежити за роутером")
    assert chat.edited_texts()[-1].startswith("🔌 <b>Дім</b>: роутер працює від розетки.")

    await chat.press_button("🔋 Роутер на павербанку")
    assert chat.edited_texts()[-1] == (
        "🔋 <b>Дім</b>: роутер на павербанку з 09:10.\n\n"
        "Заряду має вистачити приблизно до 13:10. "
        "Перед поверненням світла нагадаю перемкнути роутер назад."
    )

    await chat.press_button("🔌 Роутер на розетці")
    assert chat.edited_texts()[-1].startswith("🔌 <b>Дім</b>: роутер працює від розетки.")

    await chat.press_button("Не стежити")
    assert "не стежу" in chat.edited_texts()[-1]


async def test_an_empty_powerbank_is_shown_with_its_date_and_can_be_switched_either_way(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock(monkeypatch, kyiv(TODAY, 22))
    await chat.say("/router")
    await chat.press_button("Стежити за роутером")
    await chat.press_button("🔋 Роутер на павербанку")

    clock(monkeypatch, kyiv(TODAY.replace(day=18), 9))
    await chat.say("/router")

    assert chat.sent_texts()[-1] == (
        "🪫 <b>Дім</b>: роутер на павербанку з 17.10 22:00, тож заряд, мабуть, закінчився.\n\n"
        "Де роутер зараз?"
    )
    assert button_texts(chat.last_reply_markup()) == [
        ["🔋 Роутер на павербанку"],
        ["🔌 Роутер на розетці"],
        ["Не стежити"],
    ]

    await chat.press_button("🔋 Роутер на павербанку")
    assert "на павербанку з 09:00" in chat.edited_texts()[-1]


async def test_router_button_of_a_removed_address_says_so(chat: Chat) -> None:
    await chat.say("/router")
    user_id = await chat.subscriptions.find_user("telegram", "1")
    assert user_id is not None
    await chat.subscriptions.remove(user_id, 1)

    await chat.press_button("Стежити за роутером")

    assert chat.edited_texts()[-1] == texts.ADDRESS_GONE


@pytest.mark.parametrize(
    ("kind", "text", "button"),
    [
        (
            "router_to_powerbank",
            "🔌 За 10 хв можуть вимкнути світло (о 20:00). Перемкни роутер на павербанк.",
            "🔋 Роутер на павербанку",
        ),
        (
            "router_to_mains",
            "💡 Світло має повернутися о 20:00. Коли з'явиться, перемкни роутер назад на розетку.",
            "🔌 Роутер на розетці",
        ),
        (
            "router_powerbank_low",
            "🪫 Заряд павербанка, мабуть, закінчиться о 20:00. "
            "Якщо світло є і скоро не вимкнуть, перемкни роутер на розетку.",
            "🔌 Роутер на розетці",
        ),
    ],
)
async def test_router_reminder_brings_the_button_that_answers_it(
    kind: str, text: str, button: str
) -> None:
    bot = FakeBot()

    await notifier_with(bot).send("42", kind, PAYLOAD)

    assert bot.sent == [(42, text)]
    [markup] = bot.markups
    assert isinstance(markup, InlineKeyboardMarkup)
    assert button_texts(markup) == [[button]]


def test_router_reminder_names_the_address_if_there_are_several() -> None:
    text = render_router_reminder(MessageKind.ROUTER_TO_POWERBANK, {**PAYLOAD, "address_count": 2})

    assert text.endswith(" · <b>Дім &lt;&amp;&gt;</b>")


async def test_only_pilot_chats_see_the_router_command() -> None:
    class RecordingBot:
        def __init__(self) -> None:
            self.commands: dict[Any, list[str]] = {}

        async def set_my_commands(
            self, commands: list[Any], scope: BotCommandScopeChat | None = None
        ) -> None:
            if scope is not None and scope.chat_id == 8:  # never opened the bot
                raise TelegramBadRequest(method=None, message="chat not found")  # type: ignore[arg-type]
            self.commands[scope and scope.chat_id] = [item.command for item in commands]

        async def set_my_short_description(self, short_description: str) -> None: ...

        async def set_my_description(self, description: str) -> None: ...

    bot = RecordingBot()
    await publish_profile(bot, router_pilot=frozenset({7, 8}))  # type: ignore[arg-type]

    assert "router" not in bot.commands[None]
    assert bot.commands[7] == [*bot.commands[None], "router"]
    assert 8 not in bot.commands
