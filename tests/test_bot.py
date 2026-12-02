import asyncio
import logging

import httpx
import pytest

import config
import bot.telegram_bot as telegram_bot


def test_mask_secrets_never_returns_token(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123456789:ABCdefGhIJKlmNoPQRsTUVwxyz")
    monkeypatch.setattr(config, "API_TOKEN", "api-secret-value")
    text = "https://api.telegram.org/bot123456789:ABCdefGhIJKlmNoPQRsTUVwxyz/getMe api-secret-value"
    masked = telegram_bot.mask_secrets(text)
    assert "123456789:ABCdefGhIJKlmNoPQRsTUVwxyz" not in masked
    assert "api-secret-value" not in masked
    assert "bot****" in masked
    assert "api****" in masked


def test_redaction_filter_changes_log_record(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "999:secret-token-value")
    record = logging.LogRecord(
        "bot.telegram", logging.ERROR, __file__, 1, "fallo %s %d", ("999:secret-token-value", 200), None
    )
    telegram_bot._RedactionFilter().filter(record)
    assert "999:secret-token-value" not in str(record.msg)
    assert all("999:secret-token-value" not in str(arg) for arg in record.args)
    # El filtro no debe romper %d al convertir enteros a string.
    assert record.getMessage() == "fallo bot**** 200"


def test_extract_chat_id():
    payload = {
        "ok": True,
        "result": [
            {"message": {"chat": {"id": 111}}},
            {"message": {"chat": {"id": 222}}},
        ],
    }
    assert telegram_bot._extract_chat_id(payload) == 222
    assert telegram_bot._extract_chat_id({"result": []}) is None


def test_save_env_value_preserves_other_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=token\nTELEGRAM_CHAT_ID=\nOTHER=x\n", encoding="utf-8")
    assert telegram_bot._save_env_value("TELEGRAM_CHAT_ID", "12345", env) is True
    text = env.read_text(encoding="utf-8")
    assert "TELEGRAM_CHAT_ID=12345" in text
    assert "TELEGRAM_BOT_TOKEN=token" in text
    assert "OTHER=x" in text


def test_resolve_chat_id_from_get_updates(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "")
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123:token\nTELEGRAM_CHAT_ID=\n", encoding="utf-8")

    def handler(request):
        return httpx.Response(
            200,
            json={"ok": True, "result": [{"message": {"chat": {"id": 777}}}]},
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        telegram_bot,
        "_new_client",
        lambda timeout=15: real_client(transport=httpx.MockTransport(handler), timeout=timeout),
    )
    chat_id = asyncio.run(telegram_bot.resolve_chat_id(env))
    assert chat_id == 777
    assert "TELEGRAM_CHAT_ID=777" in env.read_text(encoding="utf-8")


def test_request_json_retries_5xx(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="temporal")
        return httpx.Response(200, json={"ok": True})

    real_client = httpx.AsyncClient

    def factory(timeout=40):
        return real_client(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(telegram_bot, "_new_client", factory)
    result = asyncio.run(telegram_bot._request_json("GET", "/health", attempts=2, timeout=2))
    assert result == {"ok": True}
    assert calls["n"] == 2


class _Msg:
    def __init__(self):
        self.text = ""

    async def reply_text(self, text, **kwargs):
        self.text = text


class _Update:
    def __init__(self):
        self.message = _Msg()


class _Context:
    def __init__(self, args):
        self.args = args


def test_cmd_props_formats_api_response(monkeypatch):
    async def fake_get(path, timeout=40):
        assert "player=" in path
        return {
            "updated_at": "2026-12-02T00:00:00Z",
            "props": [
                {
                    "match_name": "Lakers @ Celtics",
                    "player": "LeBron James",
                    "market": "player_points",
                    "line": 24.5,
                    "over_odds": 1.9,
                    "under_odds": 1.95,
                    "bookmaker": "BetPlay",
                }
            ],
        }

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    update = _Update()
    asyncio.run(telegram_bot.cmd_props(update, _Context(["LeBron", "James"])))
    assert "LeBron" in update.message.text
    assert "24.5" in update.message.text


def test_cmd_summary_formats_funnel(monkeypatch):
    async def fake_get(path, timeout=40):
        return {
            "updated_at": "2026-12-02T00:00:00Z",
            "summary": {
                "tier_a_count": 0,
                "tier_b_count": 0,
                "tier_c_count": 0,
                "funnel": {
                    "raw_entries": 212,
                    "unique_lines": 106,
                    "stages": [
                        {"key": "captured", "label": "Lineas capturadas", "count": 106, "pct_of_captured": 100},
                        {"key": "risk", "label": "Riesgo/Kelly OK", "count": 0, "pct_of_captured": 0},
                    ],
                    "top_reason": {"reason": "kelly_below_min", "count": 22},
                    "reasons": [{"reason": "kelly_below_min", "count": 22}],
                    "unmatched_players": [],
                },
            },
        }

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    update = _Update()
    asyncio.run(telegram_bot.cmd_summary(update, _Context([])))
    assert "Embudo" in update.message.text
    assert "kelly_below_min" in update.message.text
    assert "MIN_STAKE_COP" in update.message.text


def test_main_without_token_returns_error(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "")
    assert telegram_bot.main() == 1
