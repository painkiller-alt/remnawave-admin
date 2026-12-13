"""Карточка пользователя панели в чате поддержки по HTTP-запросу.

Support-бот платформы знает контекст обращения (тикет, тему форума), но
карточку должен показывать этот бот: кнопки ``user:<uuid>:...`` обрабатывает
он, и нажатия приходят именно ему. Боты не видят сообщения друг друга,
поэтому запуск идёт сервер-сервер: support-бот зовёт
``POST /internal/support-card``, а бот отправляет карточку в тот же топик.

Отличие от ``/internal/telegram-send``: там бэкенд присылает готовый HTML,
здесь карточку собирает сам бот из тех же функций, что и приватный
профиль (``build_user_summary`` + ``user_actions_keyboard``), поэтому она
всегда совпадает с UI и права кнопок считаются по нажавшему админу.

Безопасность: секрет (``INTERNAL_API_SECRET``), allowlist чатов
(``SUPPORT_CARD_CHATS``) и проверка, что актор — админ бота. В карточке
есть ``subscriptionUrl`` и UUID, поэтому чаты ограничиваем явно.

Время ответа ограничено ``SUPPORT_CARD_TIMEOUT_SEC`` (по умолчанию 10 с):
клиент internal API ходит в панель с read-таймаутом 60 с и повторами, а
support-бот ждёт ответа считанные секунды. Без дедлайна запрос висел до
таймаута вызывающей стороны, и оператор видел «панель не ответила» вместо
понятной причины.
"""
import asyncio
import html
import os
import secrets
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from shared.logger import logger

router = APIRouter()

# Повтор того же запроса (ретрай support-бота) не должен плодить карточки.
_CARD_TTL_SEC = 120
_CARD_CACHE_MAX = 200
_card_cache: dict[str, tuple[float, int]] = {}


def _deadline_sec() -> float:
    """Сколько секунд ждём панель и Telegram, прежде чем ответить ошибкой."""
    raw = os.environ.get("SUPPORT_CARD_TIMEOUT_SEC", "")
    try:
        value = float(raw) if raw else 10.0
    except ValueError:
        value = 10.0
    return value if 1.0 <= value <= 30.0 else 10.0



def _verify_secret(request: Request) -> bool:
    """Тот же контракт, что у колбэков бэкенда (X-Internal-Api-Secret)."""
    expected = os.environ.get("INTERNAL_API_SECRET", "")
    if not expected:
        logger.error("INTERNAL_API_SECRET not set, rejecting support card")
        return False
    received = request.headers.get("X-Internal-Api-Secret", "")
    if not received or not secrets.compare_digest(received, expected):
        logger.warning("Invalid INTERNAL_API_SECRET in support card request")
        return False
    return True


def _allowed_chats() -> set[int]:
    """Чаты, куда разрешено отправлять карточку.

    Пусто — берём NOTIFICATIONS_CHAT_ID (обычная группа поддержки). Совсем
    пусто — ни одного чата: лучше отказать, чем отправить профиль клиента
    первому, кто узнал секрет.
    """
    raw = os.environ.get("SUPPORT_CARD_CHATS", "") or os.environ.get("NOTIFICATIONS_CHAT_ID", "")
    allowed: set[int] = set()
    for item in raw.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            allowed.add(int(item))
        except ValueError:
            logger.warning("SUPPORT_CARD_CHATS: %r is not a chat id", item)
    return allowed


def _cache_get(request_id: Optional[str]) -> Optional[int]:
    if not request_id:
        return None
    entry = _card_cache.get(request_id)
    if not entry:
        return None
    expires_at, message_id = entry
    if expires_at < time.monotonic():
        _card_cache.pop(request_id, None)
        return None
    return message_id


def _cache_put(request_id: Optional[str], message_id: int) -> None:
    if not request_id:
        return
    if len(_card_cache) >= _CARD_CACHE_MAX:
        # Самый старый ключ уходит первым: dict хранит порядок вставки.
        _card_cache.pop(next(iter(_card_cache)), None)
    _card_cache[request_id] = (time.monotonic() + _CARD_TTL_SEC, message_id)


def _strip_nav_rows(rows: list[list[Any]]) -> list[list[Any]]:
    """Убрать навигационные кнопки: «Главное меню» в группе бессмысленна.

    Ряды, где после фильтра ничего не осталось, тоже выкидываем.
    """
    kept: list[list[Any]] = []
    for row in rows:
        buttons = [
            btn for btn in row
            if not str(getattr(btn, "callback_data", "") or "").startswith("nav:")
        ]
        if buttons:
            kept.append(buttons)
    return kept


async def _resolve_admin(telegram_id: int):
    from src.utils.auth import resolve_admin

    return await resolve_admin(telegram_id)


async def _load_user(query: str) -> dict:
    """Профиль из БД/панели — те же правила поиска, что у /user."""
    from src.handlers.users import _fetch_user

    return await _fetch_user(query)


async def _render_card(user: dict, admin, context: str = "") -> tuple[str, Any]:
    """Текст и клавиатура карточки — ровно как в приватном профиле."""
    from aiogram.types import InlineKeyboardMarkup
    from aiogram.utils.i18n import I18n
    from aiogram.utils.i18n import gettext as _

    from src.handlers.users import _user_detail_uuid
    from src.keyboards.user_actions import user_actions_keyboard
    from src.utils.formatters import build_user_summary
    from src.utils.i18n import get_i18n

    info = user.get("response", user)
    uuid = await _user_detail_uuid(info)
    status = info.get("status", "UNKNOWN")
    i18n = get_i18n()

    # HTTP-запрос не проходит через i18n-middleware, а gettext() берёт инстанс
    # I18n из ContextVar (I18n.set_current), а не из use_locale. Без этого
    # build_user_summary падает с «I18n context is not set».
    token = I18n.set_current(i18n)
    try:
        with i18n.use_locale(i18n.default_locale):
            text = build_user_summary(user, _)
            keyboard = user_actions_keyboard(uuid, status, back_to=None, admin=admin)
    finally:
        I18n.reset_current(token)

    if context:
        text = f"{text}\n\n<i>{html.escape(context)[:300]}</i>"
    return text, InlineKeyboardMarkup(inline_keyboard=_strip_nav_rows(keyboard.inline_keyboard))


@router.post("/internal/support-card")
async def support_card(request: Request):
    """Отправить профиль пользователя панели в чат поддержки.

    Body:
    {
        "chat_id": -1001234567890,
        "topic_id": 42,                    # необязательно
        "reply_to": 777,                   # необязательно, ответ на /get
        "actor_telegram_id": 123456,       # кто попросил (должен быть админом)
        "query": "123456789" | "@ivan" | "<uuid>",
        "context": "🎫 #1234 · не работает подписка",   # необязательно
        "request_id": "<uuid4>"            # необязательно, защита от дублей
    }
    """
    if not _verify_secret(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be an object")

    try:
        chat_id = int(body["chat_id"])
        actor_telegram_id = int(body["actor_telegram_id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="chat_id and actor_telegram_id are required")

    query = str(body.get("query") or "").strip().lstrip("@")
    if not query:
        raise HTTPException(status_code=400, detail="query is required")

    topic_id = body.get("topic_id")
    reply_to = body.get("reply_to")
    request_id = str(body.get("request_id") or "") or None

    allowed = _allowed_chats()
    if not allowed:
        logger.error("SUPPORT_CARD_CHATS is empty, support card refused")
        raise HTTPException(status_code=403, detail="No support chats configured")
    if chat_id not in allowed:
        logger.warning("Support card refused for chat %s (not in allowlist)", chat_id)
        raise HTTPException(status_code=403, detail="Chat is not allowed")

    admin = await _resolve_admin(actor_telegram_id)
    if admin is None:
        logger.warning("Support card refused: %s is not a bot admin", actor_telegram_id)
        raise HTTPException(status_code=403, detail="Actor is not a bot admin")

    cached = _cache_get(request_id)
    if cached is not None:
        return JSONResponse(status_code=200, content={"ok": True, "message_id": cached, "cached": True})

    # В proxy-режиме бэкенд ждёт RBAC-заголовки админа; без них запрос уходит
    # как сервисный, в обход области видимости админа.
    try:
        from shared.internal_api import _admin_ctx

        _admin_ctx.set({"username": admin.username, "account_id": admin.account_id})
    except Exception:  # noqa: BLE001 — заголовки не критичны для самой отправки
        logger.debug("Cannot set admin context for internal API", exc_info=True)

    from shared.internal_api import ApiClientError, NotFoundError

    deadline = _deadline_sec()
    started = time.monotonic()
    try:
        async with asyncio.timeout(deadline):
            user = await _load_user(query)
    except (TimeoutError, asyncio.TimeoutError):
        logger.error(
            "Support card: panel lookup for %s timed out after %.1fs",
            query, time.monotonic() - started,
        )
        raise HTTPException(status_code=504, detail="Panel did not answer in time")
    except (ValueError, NotFoundError):
        raise HTTPException(status_code=404, detail="User not found")
    except ApiClientError as exc:
        logger.error("Support card: panel error for %s: %s", query, exc)
        raise HTTPException(status_code=502, detail="Panel is unavailable")
    logger.info(
        "Support card: panel lookup for %s took %.2fs",
        query, time.monotonic() - started,
    )

    try:
        text, keyboard = await _render_card(user, admin, str(body.get("context") or ""))
    except Exception as exc:  # noqa: BLE001 — карточка не должна валить сервер
        logger.exception("Support card render failed for %s: %s", query, exc)
        raise HTTPException(status_code=500, detail="Cannot build user card")

    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        logger.error("Support card: bot instance is not available")
        raise HTTPException(status_code=500, detail="Bot instance not available")

    from aiogram.types import ReplyParameters

    reply_parameters = None
    try:
        reply_id = int(reply_to) if reply_to else 0
    except (TypeError, ValueError):
        reply_id = 0
    if reply_id:
        reply_parameters = ReplyParameters(message_id=reply_id, allow_sending_without_reply=True)

    try:
        async with asyncio.timeout(deadline):
            message = await bot.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                reply_markup=keyboard,
                message_thread_id=int(topic_id) if topic_id else None,
                reply_parameters=reply_parameters,
            )
    except (TimeoutError, asyncio.TimeoutError):
        logger.error(
            "Support card: Telegram send to chat %s timed out after %.1fs",
            chat_id, deadline,
        )
        raise HTTPException(status_code=504, detail="Telegram did not answer in time")
    except Exception as exc:  # noqa: BLE001 — Telegram ответит причиной
        logger.exception("Support card: send failed to chat %s: %s", chat_id, exc)
        raise HTTPException(status_code=502, detail="Telegram rejected the message")

    info = user.get("response", user)
    _cache_put(request_id, message.message_id)
    logger.info(
        "Support card for %s sent to chat %s topic %s by admin %s",
        info.get("username") or query, chat_id, topic_id, actor_telegram_id,
    )
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "message_id": message.message_id,
            "uuid": info.get("uuid"),
            "username": info.get("username"),
            "status": info.get("status"),
        },
    )
