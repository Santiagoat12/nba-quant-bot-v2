import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import config


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, db_path: str = config.DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        with self._connect() as conn:
            conn.executescript("""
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
                    odds REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_odds_hist_lookup
                    ON odds_history(match_key, market, selection, captured_at DESC);

                CREATE TABLE IF NOT EXISTS bankroll_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    initial_cop REAL NOT NULL,
                    current_cop REAL NOT NULL,
                    updated_at TEXT NOT NULL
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
                    settled_at TEXT
                );
            """)
            row = conn.execute("SELECT id FROM bankroll_state WHERE id = 1").fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO bankroll_state (id, initial_cop, current_cop, updated_at) VALUES (1, ?, ?, ?)",
                    (config.INITIAL_BANKROLL_COP, config.INITIAL_BANKROLL_COP, _utc_now()),
                )

    def save_snapshot(self, kind: str, payload: Any):
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (_utc_now(), kind, json.dumps(payload, ensure_ascii=False)),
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
        with self._connect() as conn:
            row = conn.execute(
                "SELECT created_at, payload_json FROM snapshots WHERE kind = ? ORDER BY id DESC LIMIT 1",
                (kind,),
            ).fetchone()
            if not row:
                return None
            return {
                "created_at": row["created_at"],
                "data": json.loads(row["payload_json"]),
            }

    def record_odds_batch(self, rows: List[Dict[str, Any]]):
        if not rows:
            return
        now = _utc_now()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO odds_history (captured_at, match_key, bookmaker, market, selection, line, odds)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        now,
                        r["match_key"],
                        r["bookmaker"],
                        r["market"],
                        r["selection"],
                        r.get("line"),
                        r["odds"],
                    )
                    for r in rows
                ],
            )

    def get_bankroll(self) -> Dict[str, Any]:
        with self._connect() as conn:
            st = dict(conn.execute("SELECT * FROM bankroll_state WHERE id = 1").fetchone())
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
            staked = st["staked_settled"] or 0
            st["roi_pct"] = round((st["total_profit"] / staked) * 100, 2) if staked > 0 else 0.0
            return st

    def set_bankroll(self, new_cop: float):
        with self._connect() as conn:
            conn.execute(
                "UPDATE bankroll_state SET current_cop = ?, updated_at = ? WHERE id = 1",
                (new_cop, _utc_now()),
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
    ) -> int:
        potential = round(stake_cop * odds, 2)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO bets (created_at, match_name, bookmaker, market, selection, tier, odds, stake_cop, potential_return_cop, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
                """,
                (_utc_now(), match_name, bookmaker, market, selection, tier, odds, stake_cop, potential),
            )
            conn.execute(
                "UPDATE bankroll_state SET current_cop = current_cop - ?, updated_at = ? WHERE id = 1",
                (stake_cop, _utc_now()),
            )
            return int(cur.lastrowid)

    def settle_bet(self, bet_id: int, result: str) -> Optional[Dict[str, Any]]:
        result = result.upper()
        if result not in ("WON", "LOST", "VOID"):
            raise ValueError("Resultado debe ser WON, LOST o VOID")
        with self._connect() as conn:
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
            updated = dict(conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone())
            return updated

    def list_bets(self, status: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM bets WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status.upper(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bets ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
