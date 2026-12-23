"""SQLite persistence for cross-day query deduplication and daily resume state."""

from __future__ import annotations

from contextlib import contextmanager
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator

from .paths import STATE_DB_PATH, ensure_directories


@dataclass
class DailyState:
    """Persisted progress for a single calendar day."""

    day: str
    pc_points: int = 0
    pc_max_points: int = 60
    pc_searches_done: int = 0
    slack_searches: int = -1  # -1 means not decided yet today
    mobile_checkin_done: bool = False
    mobile_read_count: int = 0
    mobile_read_points: int = 0
    mobile_read_max_points: int = 30
    daily_set_done: int = 0
    daily_set_total: int = 3
    daily_set_points: int = 0
    daily_set_max_points: int = 30
    more_act_done: int = 0
    more_act_total: int = 0
    more_act_points: int = 0
    more_act_max_points: int = 0
    desktop_rewards_done: bool = False
    cooldown_until: float = 0.0
    scheduled_time: str = ""  # HH:MM chosen randomly for today
    schedule_triggered: bool = False
    completed: bool = False
    updated_at: float = 0.0


class StateStore:
    """Thread-safe SQLite store for query history and daily run progress."""

    def __init__(self, db_path: Path = STATE_DB_PATH) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        ensure_directories()
        with self._lock, self._connect() as conn:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.OperationalError:
                pass
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS query_history (
                    query TEXT PRIMARY KEY,
                    used_at REAL NOT NULL,
                    day TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_query_history_used_at ON query_history(used_at);

                CREATE TABLE IF NOT EXISTS daily_state (
                    day TEXT PRIMARY KEY,
                    pc_points INTEGER NOT NULL DEFAULT 0,
                    pc_max_points INTEGER NOT NULL DEFAULT 60,
                    pc_searches_done INTEGER NOT NULL DEFAULT 0,
                    slack_searches INTEGER NOT NULL DEFAULT -1,
                    mobile_checkin_done INTEGER NOT NULL DEFAULT 0,
                    mobile_read_count INTEGER NOT NULL DEFAULT 0,
                    mobile_read_points INTEGER NOT NULL DEFAULT 0,
                    mobile_read_max_points INTEGER NOT NULL DEFAULT 30,
                    daily_set_done INTEGER NOT NULL DEFAULT 0,
                    daily_set_total INTEGER NOT NULL DEFAULT 3,
                    daily_set_points INTEGER NOT NULL DEFAULT 0,
                    daily_set_max_points INTEGER NOT NULL DEFAULT 30,
                    more_act_done INTEGER NOT NULL DEFAULT 0,
                    more_act_total INTEGER NOT NULL DEFAULT 0,
                    more_act_points INTEGER NOT NULL DEFAULT 0,
                    more_act_max_points INTEGER NOT NULL DEFAULT 0,
                    desktop_rewards_done INTEGER NOT NULL DEFAULT 0,
                    cooldown_until REAL NOT NULL DEFAULT 0.0,
                    scheduled_time TEXT NOT NULL DEFAULT '',
                    schedule_triggered INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                """
            )
            # Safe schema migration for existing state.db files
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(daily_state)").fetchall()
            }
            migrations = [
                ("daily_set_done", "INTEGER NOT NULL DEFAULT 0"),
                ("daily_set_total", "INTEGER NOT NULL DEFAULT 3"),
                ("daily_set_points", "INTEGER NOT NULL DEFAULT 0"),
                ("daily_set_max_points", "INTEGER NOT NULL DEFAULT 30"),
                ("more_act_done", "INTEGER NOT NULL DEFAULT 0"),
                ("more_act_total", "INTEGER NOT NULL DEFAULT 0"),
                ("more_act_points", "INTEGER NOT NULL DEFAULT 0"),
                ("more_act_max_points", "INTEGER NOT NULL DEFAULT 0"),
                ("desktop_rewards_done", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE daily_state ADD COLUMN {col_name} {col_def}")

    @staticmethod
    def today_str() -> str:
        return date.today().isoformat()

    def get_recent_queries(self, days: int = 30) -> set[str]:
        cutoff = time.time() - days * 86400
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT query FROM query_history WHERE used_at >= ?",
                (cutoff,),
            ).fetchall()
            return {row["query"] for row in rows}

    def record_query(self, query: str) -> None:
        normalized = query.strip()
        if not normalized:
            return
        now = time.time()
        today = self.today_str()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO query_history (query, used_at, day)
                VALUES (?, ?, ?)
                ON CONFLICT(query) DO UPDATE SET used_at = excluded.used_at, day = excluded.day
                """,
                (normalized, now, today),
            )

    def prune_old_queries(self, keep_days: int = 45) -> int:
        cutoff = time.time() - keep_days * 86400
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM query_history WHERE used_at < ?", (cutoff,))
            return cur.rowcount

    def get_daily_state(self, day: str | None = None) -> DailyState:
        target_day = day or self.today_str()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM daily_state WHERE day = ?", (target_day,)).fetchone()
            if row is None:
                state = DailyState(day=target_day, updated_at=time.time())
                self._upsert_locked(conn, state)
                return state
            return DailyState(
                day=row["day"],
                pc_points=int(row["pc_points"]),
                pc_max_points=int(row["pc_max_points"]),
                pc_searches_done=int(row["pc_searches_done"]),
                slack_searches=int(row["slack_searches"]),
                mobile_checkin_done=bool(row["mobile_checkin_done"]),
                mobile_read_count=int(row["mobile_read_count"]),
                mobile_read_points=int(row["mobile_read_points"]),
                mobile_read_max_points=int(row["mobile_read_max_points"]),
                daily_set_done=int(row["daily_set_done"]),
                daily_set_total=int(row["daily_set_total"]),
                daily_set_points=int(row["daily_set_points"]),
                daily_set_max_points=int(row["daily_set_max_points"]),
                more_act_done=int(row["more_act_done"]),
                more_act_total=int(row["more_act_total"]),
                more_act_points=int(row["more_act_points"]),
                more_act_max_points=int(row["more_act_max_points"]),
                desktop_rewards_done=bool(row["desktop_rewards_done"]),
                cooldown_until=float(row["cooldown_until"]),
                scheduled_time=str(row["scheduled_time"]),
                schedule_triggered=bool(row["schedule_triggered"]),
                completed=bool(row["completed"]),
                updated_at=float(row["updated_at"]),
            )

    def save_daily_state(self, state: DailyState) -> None:
        state.updated_at = time.time()
        with self._lock, self._connect() as conn:
            self._upsert_locked(conn, state)

    def update_daily_fields(self, day: str | None = None, **fields: object) -> DailyState:
        """Atomically update specific columns of a day's record without overwriting sibling fields."""
        target_day = day or self.today_str()
        valid_fields = DailyState.__dataclass_fields__.keys() - {"day"}
        updates = {k: v for k, v in fields.items() if k in valid_fields}
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM daily_state WHERE day = ?", (target_day,)).fetchone()
            if row is None:
                state = DailyState(day=target_day, updated_at=time.time())
            else:
                state = self._row_to_state(row)
            for k, v in updates.items():
                setattr(state, k, v)
            state.updated_at = time.time()
            self._upsert_locked(conn, state)
            return state

    @staticmethod
    def _row_to_state(row: sqlite3.Row) -> DailyState:
        return DailyState(
            day=row["day"],
            pc_points=int(row["pc_points"]),
            pc_max_points=int(row["pc_max_points"]),
            pc_searches_done=int(row["pc_searches_done"]),
            slack_searches=int(row["slack_searches"]),
            mobile_checkin_done=bool(row["mobile_checkin_done"]),
            mobile_read_count=int(row["mobile_read_count"]),
            mobile_read_points=int(row["mobile_read_points"]),
            mobile_read_max_points=int(row["mobile_read_max_points"]),
            daily_set_done=int(row["daily_set_done"]),
            daily_set_total=int(row["daily_set_total"]),
            daily_set_points=int(row["daily_set_points"]),
            daily_set_max_points=int(row["daily_set_max_points"]),
            more_act_done=int(row["more_act_done"]),
            more_act_total=int(row["more_act_total"]),
            more_act_points=int(row["more_act_points"]),
            more_act_max_points=int(row["more_act_max_points"]),
            desktop_rewards_done=bool(row["desktop_rewards_done"]),
            cooldown_until=float(row["cooldown_until"]),
            scheduled_time=str(row["scheduled_time"]),
            schedule_triggered=bool(row["schedule_triggered"]),
            completed=bool(row["completed"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _upsert_locked(conn: sqlite3.Connection, state: DailyState) -> None:
        conn.execute(
            """
            INSERT INTO daily_state (
                day, pc_points, pc_max_points, pc_searches_done, slack_searches,
                mobile_checkin_done, mobile_read_count, mobile_read_points, mobile_read_max_points,
                daily_set_done, daily_set_total, daily_set_points, daily_set_max_points,
                more_act_done, more_act_total, more_act_points, more_act_max_points,
                desktop_rewards_done, cooldown_until, scheduled_time, schedule_triggered, completed, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(day) DO UPDATE SET
                pc_points = excluded.pc_points,
                pc_max_points = excluded.pc_max_points,
                pc_searches_done = excluded.pc_searches_done,
                slack_searches = excluded.slack_searches,
                mobile_checkin_done = excluded.mobile_checkin_done,
                mobile_read_count = excluded.mobile_read_count,
                mobile_read_points = excluded.mobile_read_points,
                mobile_read_max_points = excluded.mobile_read_max_points,
                daily_set_done = excluded.daily_set_done,
                daily_set_total = excluded.daily_set_total,
                daily_set_points = excluded.daily_set_points,
                daily_set_max_points = excluded.daily_set_max_points,
                more_act_done = excluded.more_act_done,
                more_act_total = excluded.more_act_total,
                more_act_points = excluded.more_act_points,
                more_act_max_points = excluded.more_act_max_points,
                desktop_rewards_done = excluded.desktop_rewards_done,
                cooldown_until = excluded.cooldown_until,
                scheduled_time = excluded.scheduled_time,
                schedule_triggered = excluded.schedule_triggered,
                completed = excluded.completed,
                updated_at = excluded.updated_at
            """,
            (
                state.day,
                state.pc_points,
                state.pc_max_points,
                state.pc_searches_done,
                state.slack_searches,
                int(state.mobile_checkin_done),
                state.mobile_read_count,
                state.mobile_read_points,
                state.mobile_read_max_points,
                state.daily_set_done,
                state.daily_set_total,
                state.daily_set_points,
                state.daily_set_max_points,
                state.more_act_done,
                state.more_act_total,
                state.more_act_points,
                state.more_act_max_points,
                int(state.desktop_rewards_done),
                state.cooldown_until,
                state.scheduled_time,
                int(state.schedule_triggered),
                int(state.completed),
                state.updated_at,
            ),
        )

    def prune_old_daily_states(self, keep_days: int = 90) -> int:
        cutoff_day = (datetime.now() - timedelta(days=keep_days)).date().isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM daily_state WHERE day < ?", (cutoff_day,))
            return cur.rowcount

    def list_daily_states(self, limit: int = 30) -> list[DailyState]:
        """Return recent daily execution records sorted by day descending."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM daily_state ORDER BY day DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [
                DailyState(
                    day=row["day"],
                    pc_points=int(row["pc_points"]),
                    pc_max_points=int(row["pc_max_points"]),
                    pc_searches_done=int(row["pc_searches_done"]),
                    slack_searches=int(row["slack_searches"]),
                    mobile_checkin_done=bool(row["mobile_checkin_done"]),
                    mobile_read_count=int(row["mobile_read_count"]),
                    mobile_read_points=int(row["mobile_read_points"]),
                    mobile_read_max_points=int(row["mobile_read_max_points"]),
                    daily_set_done=int(row["daily_set_done"]),
                    daily_set_total=int(row["daily_set_total"]),
                    daily_set_points=int(row["daily_set_points"]),
                    daily_set_max_points=int(row["daily_set_max_points"]),
                    more_act_done=int(row["more_act_done"]),
                    more_act_total=int(row["more_act_total"]),
                    more_act_points=int(row["more_act_points"]),
                    more_act_max_points=int(row["more_act_max_points"]),
                    desktop_rewards_done=bool(row["desktop_rewards_done"]),
                    cooldown_until=float(row["cooldown_until"]),
                    scheduled_time=str(row["scheduled_time"]),
                    schedule_triggered=bool(row["schedule_triggered"]),
                    completed=bool(row["completed"]),
                    updated_at=float(row["updated_at"]),
                )
                for row in rows
            ]
