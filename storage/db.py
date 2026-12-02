"""Persistencia SQLite v3.2: WAL, transacciones, CLV y control de exposicion.

Compatibilidad: las tablas de v2.2 se migran con ``ALTER TABLE``; no se
borra ni se recrea ``odds_history`` ni ``bets``.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
from typing import Any, Dict, Iterator, List, Optional, Tuple

import config
from utils.player_aliases import canonical_player
from utils.teams import normalize_name

try:  # pragma: no cover - sqlite3 siempre esta en stdlib
    from sqlite3 import Connection
except Exception:  # pragma: no cover
    Connection = Any  # type: ignore


class ExposureLimitError(ValueError):
    """La apuesta supera un limite de riesgo configurado."""


class BankrollError(ValueError):
    """No hay bankroll suficiente."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_tz() -> ZoneInfo:
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:
        return ZoneInfo("UTC")


def _today_local() -> str:
    """Fecha operativa local (default America/Bogota), no UTC."""
    return datetime.now(_local_tz()).date().isoformat()


def _local_day_bounds_utc() -> Tuple[str, str]:
    tz = _local_tz()
    today = datetime.now(tz).date()
    start = datetime.combine(today, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(today, time.max, tzinfo=tz).astimezone(timezone.utc)
    return start.isoformat(), end.isoformat()


# Compatibilidad con tests/scripts viejos.
def _today_utc() -> str:
    return _today_local()


def _json_map(raw: Any) -> Dict[str, float]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    out: Dict[str, float] = {}
    for key, value in (data or {}).items():
        try:
            out[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return out


class Database:
    def __init__(self, db_path: str = config.DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_schema()

    # ------------------------------------------------------------------
    # Conexion / transacciones
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_snapshots_kind_time
                    ON snapshots(kind, created_at DESC);

                CREATE TABLE IF NOT EXISTS odds_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    captured_at TEXT NOT NULL,
                    match_key TEXT NOT NULL,
                    bookmaker TEXT NOT NULL,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    line REAL,
                    odds REAL NOT NULL,
                    player TEXT,
                    side TEXT,
                    closing_odds REAL,
                    closing_at TEXT,
                    result TEXT,
                    bet_id INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_odds_hist_lookup
                    ON odds_history(match_key, market, selection, captured_at DESC);

                CREATE TABLE IF NOT EXISTS closing_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    match_key TEXT NOT NULL,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    player TEXT,
                    side TEXT,
                    line REAL,
                    bookmaker TEXT,
                    closing_odds REAL NOT NULL,
                    captured_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_closing_lookup
                    ON closing_lines(match_key, market, selection, captured_at DESC);

                CREATE TABLE IF NOT EXISTS bankroll_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    initial_cop REAL NOT NULL,
                    current_cop REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    daily_exposure_cop REAL DEFAULT 0,
                    daily_exposure_date TEXT,
                    player_exposure_cop TEXT DEFAULT '{}',
                    market_exposure_cop TEXT DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    match_name TEXT NOT NULL,
                    bookmaker TEXT NOT NULL,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    tier TEXT DEFAULT 'B',
                    odds REAL NOT NULL,
                    stake_cop REAL NOT NULL,
                    potential_return_cop REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    profit_cop REAL DEFAULT 0,
                    settled_at TEXT,
                    match_key TEXT,
                    market_code TEXT,
                    player TEXT,
                    side TEXT,
                    line REAL,
                    odds_close REAL,
                    clv REAL
                );
                CREATE TABLE IF NOT EXISTS player_positions (
                    player_key TEXT PRIMARY KEY,
                    player_name TEXT,
                    position TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            # Migraciones idempotentes sobre instalaciones v2.2.
            for col, ddl in (
                ("player", "TEXT"),
                ("side", "TEXT"),
                ("closing_odds", "REAL"),
                ("closing_at", "TEXT"),
                ("result", "TEXT"),
                ("bet_id", "INTEGER"),
            ):
                self._ensure_column(conn, "odds_history", col, ddl)
            for col, ddl in (
                ("daily_exposure_cop", "REAL DEFAULT 0"),
                ("daily_exposure_date", "TEXT"),
                ("player_exposure_cop", "TEXT DEFAULT '{}'"),
                ("market_exposure_cop", "TEXT DEFAULT '{}'"),
            ):
                self._ensure_column(conn, "bankroll_state", col, ddl)
            for col, ddl in (
                ("match_key", "TEXT"),
                ("market_code", "TEXT"),
                ("player", "TEXT"),
                ("side", "TEXT"),
                ("line", "REAL"),
                ("odds_close", "REAL"),
                ("clv", "REAL"),
            ):
                self._ensure_column(conn, "bets", col, ddl)

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_odds_clv
                    ON odds_history(match_key, market, selection, closing_at);
                CREATE INDEX IF NOT EXISTS idx_odds_bet
                    ON odds_history(bet_id);
                CREATE INDEX IF NOT EXISTS idx_bets_created
                    ON bets(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bets_player
                    ON bets(player, status);
                CREATE INDEX IF NOT EXISTS idx_bets_market
                    ON bets(market_code, status);
                """
            )

            row = conn.execute("SELECT id FROM bankroll_state WHERE id = 1").fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO bankroll_state
                        (id, initial_cop, current_cop, updated_at, daily_exposure_cop,
                         daily_exposure_date, player_exposure_cop, market_exposure_cop)
                    VALUES (1, ?, ?, ?, 0, ?, '{}', '{}')
                    """,
                    (config.INITIAL_BANKROLL_COP, config.INITIAL_BANKROLL_COP, _utc_now(), _today_local()),
                )
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------
    def save_snapshot(self, kind: str, payload: Any) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (_utc_now(), kind, json.dumps(payload, ensure_ascii=False, default=str)),
            )
            conn.execute(
                """
                DELETE FROM snapshots
                WHERE kind = ? AND id NOT IN (
                    SELECT id FROM snapshots WHERE kind = ? ORDER BY id DESC LIMIT 30
                )
                """,
                (kind, kind),
            )

    def get_latest_snapshot(self, kind: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT created_at, payload_json FROM snapshots WHERE kind = ? ORDER BY id DESC LIMIT 1",
                (kind,),
            ).fetchone()
            if not row:
                return None
            return {"created_at": row["created_at"], "data": json.loads(row["payload_json"])}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Odds / CLV
    # ------------------------------------------------------------------
    def record_odds_batch(self, rows: List[Dict[str, Any]]) -> None:
        if not rows:
            return
        now = _utc_now()
        with self._transaction() as conn:
            conn.executemany(
                """
                INSERT INTO odds_history
                    (captured_at, match_key, bookmaker, market, selection, line, odds,
                     player, side)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r.get("captured_at") or now,
                        r["match_key"],
                        r["bookmaker"],
                        r["market"],
                        r["selection"],
                        r.get("line"),
                        r["odds"],
                        r.get("player"),
                        r.get("side"),
                    )
                    for r in rows
                ],
            )

    def save_closing_lines(self, rows: List[Dict[str, Any]]) -> int:
        """Guarda cierres y actualiza odds_history/bets con CLV."""
        if not rows:
            return 0
        now = _utc_now()
        saved = 0
        with self._transaction() as conn:
            for row in rows:
                odds = row.get("closing_odds", row.get("odds"))
                if odds is None or float(odds) <= 1.0:
                    continue
                captured_at = row.get("captured_at") or now
                existing = conn.execute(
                    """
                    SELECT id FROM closing_lines
                    WHERE match_key = ? AND market = ?
                      AND (selection = ? OR (player IS NOT NULL AND player = ?))
                      AND (side = ? OR (side IS NULL AND ? IS NULL))
                      AND (line = ? OR (line IS NULL AND ? IS NULL))
                    ORDER BY id DESC LIMIT 1
                    """,
                    (
                        row["match_key"],
                        row["market"],
                        row.get("selection") or "",
                        row.get("player"),
                        row.get("side"),
                        row.get("side"),
                        row.get("line"),
                        row.get("line"),
                    ),
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE closing_lines
                        SET closing_odds = ?, captured_at = ?, bookmaker = ?
                        WHERE id = ?
                        """,
                        (float(odds), captured_at, row.get("bookmaker"), existing["id"]),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO closing_lines
                            (match_key, market, selection, player, side, line, bookmaker,
                             closing_odds, captured_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row["match_key"],
                            row["market"],
                            row.get("selection") or "",
                            row.get("player"),
                            row.get("side"),
                            row.get("line"),
                            row.get("bookmaker"),
                            float(odds),
                            captured_at,
                        ),
                    )
                saved += 1
                # Actualiza el histórico de cuotas del partido.
                conn.execute(
                    """
                    UPDATE odds_history
                    SET closing_odds = ?, closing_at = ?
                    WHERE match_key = ? AND market = ?
                      AND (selection = ? OR (player IS NOT NULL AND player = ?))
                      AND (line = ? OR (line IS NULL AND ? IS NULL))
                      AND (side = ? OR (side IS NULL AND ? IS NULL))
                      AND closing_odds IS NULL
                    """,
                    (
                        float(odds),
                        captured_at,
                        row["match_key"],
                        row["market"],
                        row.get("selection") or "",
                        row.get("player"),
                        row.get("line"),
                        row.get("line"),
                        row.get("side"),
                        row.get("side"),
                    ),
                )
                # CLV de apuestas vinculadas.
                bets = conn.execute(
                    """
                    SELECT b.id, b.odds
                    FROM bets b
                    JOIN odds_history oh ON oh.bet_id = b.id
                    WHERE oh.match_key = ? AND oh.market = ?
                      AND (oh.selection = ? OR (oh.player IS NOT NULL AND oh.player = ?))
                      AND (oh.line = ? OR (oh.line IS NULL AND ? IS NULL))
                      AND (oh.side = ? OR (oh.side IS NULL AND ? IS NULL))
                    """,
                    (
                        row["match_key"],
                        row["market"],
                        row.get("selection") or "",
                        row.get("player"),
                        row.get("line"),
                        row.get("line"),
                        row.get("side"),
                        row.get("side"),
                    ),
                ).fetchall()
                for bet in bets:
                    bet_odds = float(bet["odds"])
                    close = max(1.0001, float(odds))
                    clv = math.log(bet_odds / close)
                    conn.execute(
                        "UPDATE bets SET odds_close = ?, clv = ? WHERE id = ?",
                        (close, clv, bet["id"]),
                    )
        return saved

    def get_closing_line(
        self,
        match_key: str,
        market: str,
        selection: str = "",
        player: Optional[str] = None,
        side: Optional[str] = None,
        line: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM closing_lines
                WHERE match_key = ? AND market = ?
                  AND (selection = ? OR (player IS NOT NULL AND player = ?))
                  AND (line = ? OR (line IS NULL AND ? IS NULL))
                  AND (side = ? OR (side IS NULL AND ? IS NULL))
                ORDER BY id DESC LIMIT 1
                """,
                (match_key, market, selection, player, line, line, side, side),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def compute_clv(self, bet_id: int) -> Dict[str, Any]:
        conn = self._connect()
        try:
            bet = conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone()
            if not bet:
                raise ValueError("Apuesta no encontrada")
            bet = dict(bet)
            close = None
            if bet.get("match_key"):
                close = conn.execute(
                    """
                    SELECT closing_odds, captured_at, bookmaker
                    FROM closing_lines
                    WHERE match_key = ? AND market = ?
                      AND (selection = ? OR (player IS NOT NULL AND player = ?))
                      AND (line = ? OR (line IS NULL AND ? IS NULL))
                      AND (side = ? OR (side IS NULL AND ? IS NULL))
                    ORDER BY id DESC LIMIT 1
                    """,
                    (
                        bet["match_key"],
                        bet.get("market_code") or bet["market"],
                        bet.get("selection") or "",
                        bet.get("player"),
                        bet.get("line"),
                        bet.get("line"),
                        bet.get("side"),
                        bet.get("side"),
                    ),
                ).fetchone()
                if close:
                    close = dict(close)
            if not close and bet.get("odds_close"):
                close = {"closing_odds": bet["odds_close"], "captured_at": None, "bookmaker": None}
            if not close:
                return {
                    "bet_id": bet_id,
                    "available": False,
                    "reason": "Sin closing line capturada",
                    "odds_bet": bet["odds"],
                }
            close_odds = float(close["closing_odds"])
            clv = math.log(float(bet["odds"]) / max(1.0001, close_odds))
            return {
                "bet_id": bet_id,
                "available": True,
                "odds_bet": float(bet["odds"]),
                "closing_odds": close_odds,
                "clv_log": round(clv, 5),
                "clv_pct": round((math.exp(clv) - 1.0) * 100, 3),
                "closing_at": close.get("captured_at"),
                "closing_book": close.get("bookmaker"),
            }
        finally:
            conn.close()

    def get_clv_summary(self) -> Dict[str, Any]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT tier, market, clv FROM bets WHERE clv IS NOT NULL"
            ).fetchall()
        finally:
            conn.close()
        by_tier: Dict[str, List[float]] = {}
        by_market: Dict[str, List[float]] = {}
        for row in rows:
            clv = float(row["clv"])
            by_tier.setdefault(str(row["tier"] or "?"), []).append(clv)
            by_market.setdefault(str(row["market"] or "?"), []).append(clv)

        def _agg(values: List[float]) -> Dict[str, Any]:
            if not values:
                return {"n": 0, "avg_clv_pct": 0.0, "positive_rate": 0.0}
            return {
                "n": len(values),
                "avg_clv_pct": round((math.exp(sum(values) / len(values)) - 1.0) * 100, 3),
                "positive_rate": round(sum(1 for v in values if v > 0) / len(values), 3),
            }

        return {
            "n": len(rows),
            "by_tier": {k: _agg(v) for k, v in sorted(by_tier.items())},
            "by_market": {k: _agg(v) for k, v in sorted(by_market.items())},
        }

    # ------------------------------------------------------------------
    # Bankroll / exposicion
    # ------------------------------------------------------------------
    def _bankroll_row(self, conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT * FROM bankroll_state WHERE id = 1").fetchone()
        if not row:
            raise BankrollError("bankroll_state no inicializado")
        return dict(row)

    def get_bankroll(self) -> Dict[str, Any]:
        conn = self._connect()
        try:
            st = dict(self._bankroll_row(conn))
            stats = conn.execute(
                """
                SELECT
                    COUNT(*) as total_bets,
                    SUM(CASE WHEN status = 'WON' THEN 1 ELSE 0 END) as won,
                    SUM(CASE WHEN status = 'LOST' THEN 1 ELSE 0 END) as lost,
                    SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) as pending,
                    COALESCE(SUM(CASE WHEN status IN ('WON','LOST') THEN stake_cop ELSE 0 END), 0) as staked_settled,
                    COALESCE(SUM(CASE WHEN status IN ('WON','LOST') THEN profit_cop ELSE 0 END), 0) as total_profit,
                    COALESCE(SUM(CASE WHEN status = 'PENDING' THEN stake_cop ELSE 0 END), 0) as in_play_cop
                FROM bets
                """
            ).fetchone()
            st.update(dict(stats))
            staked = float(st["staked_settled"] or 0)
            st["roi_pct"] = round((float(st["total_profit"] or 0) / staked) * 100, 2) if staked > 0 else 0.0
            if st.get("daily_exposure_date") != _today_local():
                st["daily_exposure_cop"] = 0.0
            st["player_exposure"] = _json_map(st.get("player_exposure_cop"))
            st["market_exposure"] = _json_map(st.get("market_exposure_cop"))
            st["limits"] = {
                "max_stake_pct": config.MAX_STAKE_PCT,
                "max_daily_exposure_pct": config.MAX_DAILY_EXPOSURE_PCT,
                "max_player_exposure_pct": config.MAX_PLAYER_EXPOSURE_PCT,
                "max_market_exposure_pct": config.MAX_MARKET_EXPOSURE_PCT,
            }
            return st
        finally:
            conn.close()

    def set_bankroll(self, new_cop: float) -> None:
        if float(new_cop) < 0:
            raise ValueError("Bankroll no puede ser negativo")
        with self._transaction() as conn:
            conn.execute(
                "UPDATE bankroll_state SET current_cop = ?, updated_at = ? WHERE id = 1",
                (float(new_cop), _utc_now()),
            )

    def add_bet(
        self,
        match_name: str,
        bookmaker: str,
        market: str,
        selection: str,
        odds: float,
        stake_cop: float,
        tier: str = "B",
        *,
        match_key: Optional[str] = None,
        market_code: Optional[str] = None,
        player: Optional[str] = None,
        side: Optional[str] = None,
        line: Optional[float] = None,
        enforce_limits: bool = True,
    ) -> int:
        odds = float(odds)
        stake = float(stake_cop)
        if odds <= 1.0:
            raise ValueError("La cuota debe ser > 1.00")
        if stake <= 0:
            raise ValueError("El stake debe ser > 0")
        tier = (tier or "B").upper()
        if tier not in ("A", "B", "C"):
            raise ValueError("Tier debe ser A, B o C")
        player_key = normalize_name(canonical_player(player)) if player else ""
        market_key = market_code or market

        with self._transaction() as conn:
            st = self._bankroll_row(conn)
            current = float(st["current_cop"])
            pending = float(
                conn.execute("SELECT COALESCE(SUM(stake_cop), 0) FROM bets WHERE status='PENDING'").fetchone()[0]
            )
            equity = max(current, 0.0) + pending
            if stake > current:
                raise BankrollError(f"Bankroll insuficiente: disponible {current:.0f} COP")
            if enforce_limits:
                if stake > equity * config.MAX_STAKE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Stake {stake:.0f} supera MAX_STAKE_PCT={config.MAX_STAKE_PCT:.0%} del equity"
                    )

            today = _today_local()
            daily_used = float(st.get("daily_exposure_cop") or 0.0)
            if st.get("daily_exposure_date") != today:
                daily_used = 0.0
            player_map = _json_map(st.get("player_exposure_cop"))
            market_map = _json_map(st.get("market_exposure_cop"))

            if enforce_limits:
                risk_equity = max(1.0, equity)
                if daily_used + stake > risk_equity * config.MAX_DAILY_EXPOSURE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Exposicion diaria superaria {config.MAX_DAILY_EXPOSURE_PCT:.0%} del equity"
                    )
                if player_key and player_map.get(player_key, 0.0) + stake > risk_equity * config.MAX_PLAYER_EXPOSURE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Exposicion por jugador superaria {config.MAX_PLAYER_EXPOSURE_PCT:.0%} del equity"
                    )
                if market_map.get(market_key, 0.0) + stake > risk_equity * config.MAX_MARKET_EXPOSURE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Exposicion por mercado superaria {config.MAX_MARKET_EXPOSURE_PCT:.0%} del equity"
                    )

            potential = round(stake * odds, 2)
            cur = conn.execute(
                """
                INSERT INTO bets
                    (created_at, match_name, bookmaker, market, selection, tier, odds,
                     stake_cop, potential_return_cop, status, match_key, market_code,
                     player, side, line)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now(),
                    match_name,
                    bookmaker,
                    market,
                    selection,
                    tier,
                    odds,
                    stake,
                    potential,
                    match_key,
                    market_code,
                    player,
                    side,
                    line,
                ),
            )
            bet_id = int(cur.lastrowid)

            if player_key:
                player_map[player_key] = round(player_map.get(player_key, 0.0) + stake, 2)
            market_map[market_key] = round(market_map.get(market_key, 0.0) + stake, 2)

            conn.execute(
                """
                UPDATE bankroll_state
                SET current_cop = current_cop - ?, updated_at = ?,
                    daily_exposure_cop = ?, daily_exposure_date = ?,
                    player_exposure_cop = ?, market_exposure_cop = ?
                WHERE id = 1
                """,
                (
                    stake,
                    _utc_now(),
                    round(daily_used + stake, 2),
                    today,
                    json.dumps(player_map, ensure_ascii=False),
                    json.dumps(market_map, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT INTO odds_history
                    (captured_at, match_key, bookmaker, market, selection, line, odds,
                     player, side, bet_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now(),
                    match_key or "",
                    bookmaker,
                    market_code or market,
                    selection,
                    line,
                    odds,
                    player,
                    side,
                    bet_id,
                ),
            )
            return bet_id

    def settle_bet(self, bet_id: int, result: str) -> Optional[Dict[str, Any]]:
        result = result.upper()
        if result not in ("WON", "LOST", "VOID"):
            raise ValueError("Resultado debe ser WON, LOST o VOID")
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone()
            if not row or row["status"] != "PENDING":
                return None
            stake = float(row["stake_cop"])
            odds = float(row["odds"])
            if result == "WON":
                returned = round(stake * odds, 2)
                profit = round(returned - stake, 2)
            elif result == "VOID":
                returned = stake
                profit = 0.0
            else:
                returned = 0.0
                profit = -stake

            conn.execute(
                "UPDATE bets SET status = ?, profit_cop = ?, settled_at = ? WHERE id = ?",
                (result, profit, _utc_now(), bet_id),
            )
            if returned > 0:
                conn.execute(
                    "UPDATE bankroll_state SET current_cop = current_cop + ?, updated_at = ? WHERE id = 1",
                    (returned, _utc_now()),
                )
            # Exposicion pendiente por jugador/mercado: se libera al liquidar.
            st = self._bankroll_row(conn)
            player_map = _json_map(st.get("player_exposure_cop"))
            market_map = _json_map(st.get("market_exposure_cop"))
            player_key = normalize_name(canonical_player(row["player"])) if row["player"] else ""
            market_key = row["market_code"] or row["market"]
            if player_key and player_key in player_map:
                player_map[player_key] = round(max(0.0, player_map[player_key] - stake), 2)
            if market_key in market_map:
                market_map[market_key] = round(max(0.0, market_map[market_key] - stake), 2)
            conn.execute(
                "UPDATE bankroll_state SET player_exposure_cop = ?, market_exposure_cop = ? WHERE id = 1",
                (json.dumps(player_map, ensure_ascii=False), json.dumps(market_map, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE odds_history SET result = ? WHERE bet_id = ?",
                (result, bet_id),
            )
            updated = dict(conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone())
            return updated

    def list_bets(self, status: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM bets WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status.upper(), limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM bets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def pending_exposure(self) -> Dict[str, Any]:
        """Exposicion viva calculada desde la tabla, para auditar los campos."""
        conn = self._connect()
        try:
            today = _today_local()
            tz = _local_tz()
            rows = conn.execute("SELECT created_at, stake_cop FROM bets").fetchall()
            daily = 0.0
            for row in rows:
                try:
                    created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    if created.astimezone(tz).date().isoformat() == today:
                        daily += float(row["stake_cop"] or 0.0)
                except (TypeError, ValueError):
                    continue
            pending = conn.execute(
                "SELECT COALESCE(SUM(stake_cop),0) FROM bets WHERE status='PENDING'"
            ).fetchone()[0]
            return {"daily_stakes": float(daily or 0), "pending_cop": float(pending or 0)}
        finally:
            conn.close()

    def get_odds_history(
        self,
        *,
        match_key: Optional[str] = None,
        market: Optional[str] = None,
        line: Optional[float] = None,
        player: Optional[str] = None,
        limit: int = 120,
    ) -> List[Dict[str, Any]]:
        """Historial de cuotas para el panel de detalle del dashboard."""
        clauses: List[str] = []
        params: List[Any] = []
        if match_key:
            clauses.append("match_key = ?")
            params.append(match_key)
        if market:
            clauses.append("market = ?")
            params.append(market)
        if line is not None:
            clauses.append("line = ?")
            params.append(float(line))
        if player:
            clauses.append("(player = ? OR selection = ?)")
            params.extend([player, player])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT captured_at, match_key, bookmaker, market, selection, line,
                       odds, player, side, closing_odds, closing_at, bet_id
                FROM odds_history
                {where}
                ORDER BY captured_at DESC, id DESC
                LIMIT ?
                """,
                (*params, min(max(int(limit), 1), 500)),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_player_positions(self) -> Dict[str, str]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT player_key, position FROM player_positions").fetchall()
            return {str(row["player_key"]): str(row["position"]) for row in rows if row["position"]}
        finally:
            conn.close()

    def upsert_player_positions(self, positions: Dict[str, str]) -> int:
        if not positions:
            return 0
        now = _utc_now()
        with self._transaction() as conn:
            conn.executemany(
                """
                INSERT INTO player_positions (player_key, player_name, position, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(player_key) DO UPDATE SET
                    position = excluded.position,
                    updated_at = excluded.updated_at
                """,
                [(key, key, str(pos).upper(), now) for key, pos in positions.items() if pos],
            )
        return len(positions)

    def purge_old_odds(self, days: int = config.ODDS_HISTORY_DAYS) -> int:
        days = max(1, int(days))
        cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM odds_history WHERE captured_at < ? AND bet_id IS NULL",
                (cutoff_iso,),
            )
            return int(cur.rowcount or 0)
