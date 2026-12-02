from unittest.mock import Mock
import asyncio

import config
import bot.telegram_bot as telegram_bot
from storage.db import Database

VALID_TOKEN = "123456789:" + "A" * 35


def test_placeholder_token_and_chat_are_absent(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tu_token_aqui")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "tu_chat_id_aqui")
    assert config._clean_env("TELEGRAM_BOT_TOKEN") == ""
    assert config.telegram_token_valid("tu_token_aqui") is False
    assert config.telegram_chat_valid("tu_chat_id_aqui") is False
    assert config.telegram_chat_valid("12345") is True
    assert config.telegram_chat_valid("-1001234567890") is True


def test_build_application_uses_chat_filter_and_rejects_invalid():
    try:
        telegram_bot.build_application("tu_token_aqui", "123")
    except RuntimeError:
        pass
    else:
        raise AssertionError("token placeholder debe fallar")
    app = telegram_bot.build_application(VALID_TOKEN, "12345")
    handlers = [h for group in app.handlers.values() for h in group]
    assert handlers
    for handler in handlers:
        assert isinstance(handler.filters, telegram_bot.filters.Chat)


def test_foreign_chat_is_rejected_by_filter():
    chat_filter = telegram_bot.filters.Chat(chat_id=12345)
    allowed = Mock()
    allowed.effective_message.chat.id = 12345
    foreign = Mock()
    foreign.effective_message.chat.id = 99999
    assert chat_filter.check_update(allowed) is True
    assert chat_filter.check_update(foreign) is False


def test_telegram_metadata_from_pick():
    pick = {
        "selection": "LeBron James — Más de 24.5 Puntos",
        "match_key": "BOS_vs_LAL_2026-12-02",
        "match_name": "Lakers @ Celtics",
        "bookmaker": "BetPlay",
        "market": "Puntos",
        "market_code": "player_points",
        "player": "LeBron James",
        "line": 24.5,
    }
    assert telegram_bot._find_pick([pick], "LeBron James — Más de 24.5 Puntos") is pick
    assert telegram_bot._pick_side(pick) == "over"


class _Msg:
    def __init__(self):
        self.text = ""
        self.kwargs = {}

    async def reply_text(self, text, **kwargs):
        self.text = text
        self.kwargs = kwargs


class _Update:
    def __init__(self):
        self.message = _Msg()


class _Ctx:
    def __init__(self, args):
        self.args = args


def test_bet_payload_uses_pick_metadata_and_equity(monkeypatch):
    pick = {
        "selection": "LeBron James — Más de 24.5 Puntos",
        "match_key": "BOS_vs_LAL_2026-12-02",
        "match_name": "Lakers @ Celtics",
        "bookmaker": "BetPlay",
        "market": "Puntos",
        "market_code": "player_points",
        "player": "LeBron James",
        "line": 24.5,
    }
    payloads = []

    async def fake_get(path, timeout=40):
        if path == "/api/bankroll":
            return {"current_cop": 10_000, "in_play_cop": 2_000}
        return {"tier_a": [pick], "tier_b": [], "tier_c": []}

    async def fake_post(path, payload=None, timeout=90):
        payloads.append(payload)
        return {"bet_id": 7, "bankroll": {"current_cop": 9_000}}

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    monkeypatch.setattr(telegram_bot, "_api_post", fake_post)
    update = _Update()
    ctx = _Ctx(["BetPlay | LeBron James — Más de 24.5 Puntos | 1.80 | 200 | A"])
    asyncio.run(telegram_bot.cmd_bet(update, ctx))
    assert payloads
    assert payloads[0]["match_key"] == "BOS_vs_LAL_2026-12-02"
    assert payloads[0]["player"] == "LeBron James"
    assert payloads[0]["side"] == "over"
    assert payloads[0]["line"] == 24.5
    assert payloads[0]["market_code"] == "player_points"


def test_bet_confirmation_has_no_parse_mode(monkeypatch):
    pick = {
        "selection": "a_b", "match_key": "K", "match_name": "M", "bookmaker": "Rushbet",
        "market": "Puntos", "market_code": "player_points", "player": "a_b", "line": 24.5,
    }

    async def fake_get(path, timeout=40):
        if path == "/api/bankroll":
            return {"current_cop": 10_000, "in_play_cop": 0}
        return {"tier_a": [pick], "tier_b": [], "tier_c": []}

    async def fake_post(path, payload=None, timeout=90):
        return {"bet_id": 1, "bankroll": {"current_cop": 9_500}}

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    monkeypatch.setattr(telegram_bot, "_api_post", fake_post)
    update = _Update()
    asyncio.run(telegram_bot.cmd_bet(update, _Ctx(["Rushbet | a_b | 1.8 | 200 | A"])))
    assert "#1" in update.message.text
    assert "parse_mode" not in update.message.kwargs


def test_foreign_chat_never_calls_api(monkeypatch):
    calls = {"n": 0}

    async def fake_get(path, timeout=40):
        calls["n"] += 1
        return {}

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "12345")
    app = telegram_bot.build_application(VALID_TOKEN, "12345")
    handlers = [h for group in app.handlers.values() for h in group]
    props_handler = next(h for h in handlers if "props" in getattr(h, "commands", set()))
    update = Mock()
    update.effective_chat.id = 99999
    update.message = _Msg()
    asyncio.run(props_handler.callback(update, _Ctx(["LeBron"])))
    assert calls["n"] == 0


def test_main_rejects_missing_chat_id(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", VALID_TOKEN)
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "")
    assert telegram_bot.main() == 1


def test_html_escape_in_pick_card():
    card = telegram_bot._format_pick_card(1, {
        "selection": "<b>LeBron</b>",
        "match_name": "A & B",
        "bookmaker": "Bet<Play>",
        "odds": 1.8, "est_prob_pct": 60, "ev_pct": 5,
        "payout": {"stake_cop": 500, "return_cop": 900, "profit_cop": 400, "per_1000_profit": 800},
        "warnings": ["<script>"],
    })
    assert "&lt;b&gt;LeBron&lt;/b&gt;" in card
    assert "A &amp; B" in card
    assert "<script>" not in card


def test_clv_from_bot_metadata(tmp_path):
    db = Database(str(tmp_path / "bot_clv.sqlite"))
    payload = {
        "match_name": "Lakers @ Celtics",
        "bookmaker": "BetPlay",
        "market": "Puntos",
        "selection": "LeBron James — Más de 24.5 Puntos",
        "odds": 1.95,
        "stake_cop": 500,
        "tier": "A",
        "match_key": "BOS_vs_LAL_2026-12-02",
        "market_code": "player_points",
        "player": "LeBron James",
        "side": "over",
        "line": 24.5,
    }
    bet_id = db.add_bet(**payload)
    db.save_closing_lines([{
        "match_key": "BOS_vs_LAL_2026-12-02", "market": "player_points",
        "selection": "LeBron James", "player": "LeBron James", "side": "over",
        "line": 24.5, "bookmaker": "Rushbet", "closing_odds": 1.80,
    }])
    clv = db.compute_clv(bet_id)
    assert clv["available"] is True
    assert clv["clv_pct"] > 0
