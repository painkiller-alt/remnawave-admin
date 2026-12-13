"""Карточка пользователя в чате поддержки: /internal/support-card.

Support-бот платформы зовёт ручку сервер-сервер, карточку отправляет этот
бот — поэтому проверяем и защиту (секрет, allowlist, админ), и то, что
сообщение уходит в нужный топик ответом на /get без дублей.
"""
import asyncio
import contextlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.services import support_card

SECRET = "test-internal-secret"
CHAT_ID = -1001234567890


def _make_app(monkeypatch, chat_id: int = CHAT_ID) -> FastAPI:
    monkeypatch.setenv("INTERNAL_API_SECRET", SECRET)
    monkeypatch.setenv("SUPPORT_CARD_CHATS", str(chat_id))
    support_card._card_cache.clear()

    application = FastAPI()
    application.include_router(support_card.router)
    application.state.bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=55))
    )
    return application


@pytest.fixture
def client(monkeypatch):
    return TestClient(_make_app(monkeypatch))


def _payload(**overrides):
    body = {
        "chat_id": CHAT_ID,
        "topic_id": 42,
        "reply_to": 777,
        "actor_telegram_id": 111,
        "query": "@ivan",
        "request_id": "req-1",
    }
    body.update(overrides)
    return body


def test_secret_is_required(client):
    resp = client.post("/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": "nope"})
    assert resp.status_code == 401


def test_secret_missing_in_env(monkeypatch):
    application = _make_app(monkeypatch)
    monkeypatch.delenv("INTERNAL_API_SECRET")
    resp = TestClient(application).post("/internal/support-card", json=_payload())
    assert resp.status_code == 401


def test_foreign_chat_is_rejected(monkeypatch):
    application = _make_app(monkeypatch, chat_id=-100999)
    resp = TestClient(application).post(
        "/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET}
    )
    assert resp.status_code == 403


def test_allowlist_falls_back_to_notifications_chat(monkeypatch):
    application = _make_app(monkeypatch)
    monkeypatch.delenv("SUPPORT_CARD_CHATS")
    monkeypatch.setenv("NOTIFICATIONS_CHAT_ID", str(CHAT_ID))
    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=SimpleNamespace(username="adm", account_id=None)))
    monkeypatch.setattr(support_card, "_load_user", AsyncMock(return_value={"response": {"username": "ivan"}}))
    monkeypatch.setattr(support_card, "_render_card", AsyncMock(return_value=("text", "KB")))
    resp = TestClient(application).post(
        "/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET}
    )
    assert resp.status_code == 200


def test_actor_must_be_bot_admin(client, monkeypatch):
    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=None))
    resp = client.post("/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET})
    assert resp.status_code == 403


def test_query_is_required(client, monkeypatch):
    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=SimpleNamespace(username="adm", account_id=None)))
    resp = client.post(
        "/internal/support-card", json=_payload(query="   "), headers={"X-Internal-Api-Secret": SECRET}
    )
    assert resp.status_code == 400


def test_unknown_user_returns_404(client, monkeypatch):
    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=SimpleNamespace(username="adm", account_id=None)))
    monkeypatch.setattr(support_card, "_load_user", AsyncMock(side_effect=ValueError("not found")))
    resp = client.post("/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET})
    assert resp.status_code == 404


def test_slow_panel_returns_504_instead_of_hanging(client, monkeypatch):
    """Панель может отвечать до 60 с с повторами — карточка должна сдаваться раньше.

    Иначе support-бот получает таймаут своего запроса и пишет «панель не
    ответила» без причины, а оператор ждёт 15+ секунд.
    """
    async def slow_load(*_args, **_kwargs):
        await asyncio.sleep(1)
        return {"response": {"username": "ivan"}}

    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=SimpleNamespace(username="adm", account_id=None)))
    monkeypatch.setattr(support_card, "_load_user", slow_load)
    monkeypatch.setattr(support_card, "_deadline_sec", lambda: 0.05)

    resp = client.post("/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET})

    assert resp.status_code == 504
    client.app.state.bot.send_message.assert_not_awaited()


def test_card_is_sent_to_topic_as_reply(client, monkeypatch):
    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=SimpleNamespace(username="adm", account_id=None)))
    monkeypatch.setattr(
        support_card,
        "_load_user",
        AsyncMock(return_value={"response": {"username": "ivan", "uuid": "u-1", "status": "ACTIVE"}}),
    )
    monkeypatch.setattr(support_card, "_render_card", AsyncMock(return_value=("карточка", "KEYBOARD")))

    resp = client.post(
        "/internal/support-card",
        json=_payload(context="🎫 #1234 · не работает подписка"),
        headers={"X-Internal-Api-Secret": SECRET},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["message_id"] == 55
    assert body["username"] == "ivan"

    kwargs = client.app.state.bot.send_message.await_args
    assert kwargs.args[0] == CHAT_ID
    assert kwargs.args[1] == "карточка"
    assert kwargs.kwargs["message_thread_id"] == 42
    assert kwargs.kwargs["reply_markup"] == "KEYBOARD"
    assert kwargs.kwargs["parse_mode"] == "HTML"
    # aiogram в conftest замокан, поэтому ReplyParameters проверяем по вызову.
    reply_cls = sys.modules["aiogram.types"].ReplyParameters
    assert kwargs.kwargs["reply_parameters"] is reply_cls.return_value
    assert reply_cls.call_args.kwargs == {"message_id": 777, "allow_sending_without_reply": True}


def test_repeat_with_same_request_id_is_not_duplicated(client, monkeypatch):
    monkeypatch.setattr(support_card, "_resolve_admin", AsyncMock(return_value=SimpleNamespace(username="adm", account_id=None)))
    monkeypatch.setattr(support_card, "_load_user", AsyncMock(return_value={"response": {"username": "ivan"}}))
    monkeypatch.setattr(support_card, "_render_card", AsyncMock(return_value=("text", "KB")))

    first = client.post("/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET})
    second = client.post("/internal/support-card", json=_payload(), headers={"X-Internal-Api-Secret": SECRET})

    assert first.status_code == 200 and second.status_code == 200
    assert second.json()["message_id"] == first.json()["message_id"]
    assert client.app.state.bot.send_message.await_count == 1


def test_nav_rows_are_stripped_and_empty_rows_dropped():
    def btn(cb):
        return SimpleNamespace(callback_data=cb)

    rows = [
        [btn("user:u-1:disable"), btn("user:u-1:reset")],
        [btn("nav:home")],
        [btn("ucfg:u-1")],
    ]
    kept = support_card._strip_nav_rows(rows)
    assert [[b.callback_data for b in row] for row in kept] == [
        ["user:u-1:disable", "user:u-1:reset"],
        ["ucfg:u-1"],
    ]


def test_render_card_sets_i18n_context(monkeypatch):
    """В HTTP-запросе нет i18n-middleware, поэтому инстанс I18n ставим сами.

    gettext() берёт переводчик из ContextVar ``I18n.set_current``; одного
    ``use_locale`` мало, и без этого карточка падала с LookupError
    «I18n context is not set» — backend отдавал 502 вместо профиля.
    """
    from aiogram.utils.i18n import I18n

    from src.utils import i18n as i18n_module

    # package src.handlers тянет все роутеры и под мокнутым aiogram не
    # импортируется — подменяем сам модуль, который _render_card импортирует.
    handlers_pkg = ModuleType("src.handlers")
    users_module = ModuleType("src.handlers.users")
    users_module._user_detail_uuid = AsyncMock(return_value="u-1")
    handlers_pkg.users = users_module
    keyboards_pkg = ModuleType("src.keyboards")
    kb_module = ModuleType("src.keyboards.user_actions")
    kb_module.user_actions_keyboard = lambda *a, **kw: SimpleNamespace(inline_keyboard=[])
    keyboards_pkg.user_actions = kb_module
    for name, module in (
        ("src.handlers", handlers_pkg),
        ("src.handlers.users", users_module),
        ("src.keyboards", keyboards_pkg),
        ("src.keyboards.user_actions", kb_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    sentinel = SimpleNamespace(default_locale="ru")
    sentinel.use_locale = MagicMock(return_value=contextlib.nullcontext())
    monkeypatch.setattr(i18n_module, "get_i18n", lambda: sentinel)
    monkeypatch.setattr(I18n, "set_current", MagicMock(return_value="token"))
    monkeypatch.setattr(I18n, "reset_current", MagicMock())

    text, _keyboard = asyncio.run(
        support_card._render_card(
            {"response": {"username": "ivan", "status": "ACTIVE"}},
            SimpleNamespace(username="adm"),
        )
    )

    assert text
    I18n.set_current.assert_called_once_with(sentinel)
    I18n.reset_current.assert_called_once_with("token")
