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
    assert record.args == ()
    assert record.getMessage() == "fallo bot**** 200"


def test_redaction_filter_handles_url_object_and_exc_info(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "999:secret-token-value")

    class Url:
        def __str__(self):
            return "https://api.telegram.org/bot999:secret-token-value/getMe"

    try:
        raise RuntimeError("fallo con https://api.telegram.org/bot999:secret-token-value/getMe")
    except RuntimeError:
        import sys
        exc_info = sys.exc_info()
    record = logging.LogRecord(
        "httpx", logging.ERROR, __file__, 1, "url %s", (Url(),), exc_info
    )
    telegram_bot._RedactionFilter().filter(record)
    assert "999:secret-token-value" not in record.getMessage()
    assert record.args == ()
    assert "999:secret-token-value" not in (record.exc_text or "")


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


def test_api_post_timeout_has_no_retry_and_unknown_state(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("timeout", request=request)

    real_client = httpx.AsyncClient

    def factory(timeout=40):
        return real_client(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(telegram_bot, "_new_client", factory)
    with pytest.raises(RuntimeError, match="Estado desconocido"):
        asyncio.run(telegram_bot._api_post("/api/bets", {"x": 1}, timeout=1))
    assert calls["n"] == 1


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
