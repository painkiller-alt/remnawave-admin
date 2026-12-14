"""HTML-разметка сообщений бота — регрессия «сырого Markdown» в статистике.

Тексты статистики/подсказок отправляются с parse_mode="HTML", поэтому в
локалях и сборщиках текста должны быть HTML-теги, а динамические значения —
экранированы.
"""
import importlib
import json
import re
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOCALES_DIR = PROJECT_ROOT / "locales"
HANDLERS_DIR = PROJECT_ROOT / "src" / "handlers"

HTML_SECTIONS = ("stats", "node", "billing", "provider", "billing_nodes", "bot_config")


def _flatten(data: dict, prefix: str = "") -> dict:
    flat = {}
    for key, value in data.items():
        full = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten(value, full))
        else:
            flat[full] = value
    return flat


def _locale(lang: str = "ru") -> dict:
    path = LOCALES_DIR / lang / "messages.json"
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _translator(lang: str = "ru"):
    flat = _flatten(_locale(lang))

    def translate(key: str, default: str | None = None) -> str:
        return flat.get(key, default if default is not None else key)

    return translate


@pytest.fixture(scope="module")
def handler_modules():
    """Импортирует только нужные хендлеры, минуя src/handlers/__init__.py.

    conftest подменяет aiogram моками, а пакет handlers импортирует все
    роутеры сразу и цепляется за несуществующие атрибуты FSM-состояний.
    """
    inserted_package = "src.handlers" not in sys.modules
    if inserted_package:
        package = types.ModuleType("src.handlers")
        package.__path__ = [str(HANDLERS_DIR)]
        sys.modules["src.handlers"] = package

    before = set(sys.modules)
    system = importlib.import_module("src.handlers.system")
    nodes = importlib.import_module("src.handlers.nodes")
    yield system, nodes

    if inserted_package:
        for name in list(sys.modules):
            if name == "src.handlers" or name.startswith("src.handlers."):
                if name not in before or name == "src.handlers":
                    sys.modules.pop(name, None)


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_html_sections_have_no_markdown_leftovers(lang):
    data = _locale(lang)
    for section in HTML_SECTIONS:
        for key, value in _flatten(data[section]).items():
            assert "`" not in value, f"{lang}: {section}.{key} содержит Markdown-код"
            assert not re.search(r"\*[^*\n]+\*", value), (
                f"{lang}: {section}.{key} содержит Markdown-жирный"
            )


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_converted_templates_use_html_tags(lang):
    data = _locale(lang)
    assert "<code>" in data["stats"]["uptime"]
    assert "<b>" in data["node"]["prompt_address"]
    assert "<b>" in data["provider"]["prompt_name"]
    assert "<b>" in data["bot_config"]["saved_with_value"]
    # Угловые скобки-подсказки в <code> должны быть HTML-экранированы,
    # иначе Telegram отвергнет сообщение как неизвестный тег.
    assert "&lt;" in data["billing"]["prompt_amount_date"]


@pytest.mark.asyncio
async def test_extended_stats_uses_html_and_escapes_status(handler_modules, monkeypatch):
    system, _ = handler_modules
    monkeypatch.setattr(system, "_", _translator())

    api = MagicMock()
    api.get_stats = AsyncMock(return_value={
        "response": {
            "users": {"totalUsers": 2, "statusCounts": {"BAD<&>": 1}},
            "onlineStats": {"onlineNow": 1, "lastDay": 2, "lastWeek": 3},
            "nodes": {},
        }
    })
    api.get_nodes = AsyncMock(return_value={"response": []})
    api.get_hosts = AsyncMock(return_value={"response": []})

    with patch.object(system, "internal_api_client", api):
        text = await system._fetch_extended_stats_text()

    assert "<b>" in text and "</b>" in text
    assert "`" not in text and "*" not in text
    assert "BAD&lt;&amp;&gt;" in text
    assert "BAD<&>" not in text


@pytest.mark.asyncio
async def test_traffic_stats_uses_html_and_escapes_node_fields(handler_modules, monkeypatch):
    system, _ = handler_modules
    monkeypatch.setattr(system, "_", _translator())

    api = MagicMock()
    api.get_nodes_usage_range = AsyncMock(return_value={
        "response": {
            "topNodes": [{
                "name": "Node<&>",
                "countryCode": "RU<&>",
                "total": 2048,
                "totalDownloadBytes": 1024,
                "totalUploadBytes": 1024,
            }]
        }
    })

    with patch.object(system, "internal_api_client", api):
        text = await system._fetch_traffic_stats_text("2025-01-01", "2025-01-02")

    assert "<b>Node&lt;&amp;&gt;</b>" in text
    assert "<code>2.0 KB</code>" in text
    assert "RU&lt;&amp;&gt;" in text
    assert "`" not in text


@pytest.mark.asyncio
async def test_health_uses_html_and_escapes_process_name(handler_modules, monkeypatch):
    system, _ = handler_modules
    monkeypatch.setattr(system, "_", _translator())

    api = MagicMock()
    api.get_health = AsyncMock(return_value={
        "response": {
            "runtimeMetrics": [{
                "instanceId": "x",
                "instanceType": "api<&>",
                "pid": 42,
                "rss": 1024,
                "heapUsed": 2048,
                "eventLoopDelayMs": 1.5,
                "uptime": 3600,
            }]
        }
    })

    with patch.object(system, "internal_api_client", api):
        text = await system._fetch_health_text()

    assert "<b>api&lt;&amp;&gt;</b>" in text
    assert "<code>1.0 KB</code>" in text
    assert "`" not in text


def test_node_snapshot_and_prompts_are_html_escaped(handler_modules, monkeypatch):
    _, nodes = handler_modules
    monkeypatch.setattr(nodes, "_", _translator())

    snapshot = nodes._format_node_edit_snapshot(
        {
            "name": "<script>&",
            "address": "1.2.3.4",
            "provider": {"name": "A&B"},
            "tags": ["<x>"],
        },
        _translator(),
    )
    assert "<b>" in snapshot and "<code>" in snapshot
    assert "&lt;script&gt;&amp;" in snapshot
    assert "A&amp;B" in snapshot
    assert "<script>" not in snapshot
    assert "`" not in snapshot

    prompt = nodes._prompt_text("node.prompt_address", name="<script>&")
    assert "<b>" in prompt
    assert "&lt;script&gt;&amp;" in prompt
    assert "<script>" not in prompt
