"""SQLite-backed rate-limit slot reservation, cooldowns, and browser concurrency leases."""

from __future__ import annotations

import contextlib
import os
import random
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class RateGuard:
    """Cross-invocation atomic rate limiter, circuit breaker, and concurrency limiter."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            if not mode_row or str(mode_row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            with self._immediate_tx(conn):
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS rate_slots (
                        channel TEXT PRIMARY KEY,
                        next_allowed_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cooldowns (
                        channel TEXT PRIMARY KEY,
                        until_ts REAL NOT NULL,
                        reason TEXT NOT NULL,
                        tripped_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS concurrency_leases (
                        resource TEXT NOT NULL,
                        slot_id TEXT NOT NULL,
                        pid INTEGER NOT NULL,
                        expires_at REAL NOT NULL,
                        PRIMARY KEY (resource, slot_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meta_kv (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _immediate_tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        # Explicit BEGIN IMMEDIATE serializes writers across threads/processes without
        # triggering read-to-write lock upgrade SQLITE_BUSY errors.
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")

    def check_cooldown(self, channel: str, now: float | None = None) -> float | None:
        """Return remaining cooldown seconds (> 0) for `channel`, or `None`."""
        cur_now = time.time() if now is None else float(now)
        with self._connect() as conn, self._immediate_tx(conn):
            row = conn.execute(
                "SELECT until_ts FROM cooldowns WHERE channel = ?",
                (channel,),
            ).fetchone()
            if row is None:
                return None
            until_ts = float(row[0])
            if until_ts <= cur_now:
                conn.execute("DELETE FROM cooldowns WHERE channel = ?", (channel,))
                return None
            return until_ts - cur_now

    def trip_cooldown(
        self,
        channel: str,
        cooldown_sec: int,
        reason: str,
        now: float | None = None,
    ) -> float:
        """Open a channel-scoped circuit breaker until `now + cooldown_sec`."""
        cur_now = time.time() if now is None else float(now)
        until_ts = cur_now + float(cooldown_sec)
        with self._connect() as conn, self._immediate_tx(conn):
            conn.execute(
                """
                INSERT INTO cooldowns (channel, until_ts, reason, tripped_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    until_ts = excluded.until_ts,
                    reason = excluded.reason,
                    tripped_at = excluded.tripped_at
                """,
                (channel, until_ts, reason, cur_now),
            )
        return until_ts

    def clear_cooldown(self, channel: str) -> bool:
        """Delete an existing cooldown for `channel`; return True if one existed."""
        with self._connect() as conn, self._immediate_tx(conn):
            cur = conn.execute("DELETE FROM cooldowns WHERE channel = ?", (channel,))
            return cur.rowcount > 0

    def cooldown_status(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Return all active (unexpired) channel cooldowns keyed by channel name."""
        cur_now = time.time() if now is None else float(now)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT channel, until_ts, reason, tripped_at
                FROM cooldowns
                WHERE until_ts > ?
                ORDER BY channel ASC
                """,
                (cur_now,),
            ).fetchall()
        return {
            str(channel): {
                "until_ts": float(until_ts),
                "remaining_sec": float(until_ts) - cur_now,
                "reason": str(reason),
                "tripped_at": float(tripped_at),
            }
            for channel, until_ts, reason, tripped_at in rows
        }

    def reserve_slot(
        self,
        channel: str,
        min_interval: float,
        max_interval: float,
        now: float | None = None,
        rand_fn: Callable[[float, float], float] = random.uniform,
    ) -> float:
        """Atomically reserve the next rate-limit slot and return caller wait seconds."""
        cur_now = time.time() if now is None else float(now)
        with self._connect() as conn, self._immediate_tx(conn):
            row = conn.execute(
                "SELECT next_allowed_at FROM rate_slots WHERE channel = ?",
                (channel,),
            ).fetchone()
            next_allowed_at = float(row[0]) if row is not None else 0.0
            scheduled_at = max(cur_now, next_allowed_at)
            wait_sec = max(0.0, scheduled_at - cur_now)
            jitter = float(rand_fn(min_interval, max_interval))
            updated_next_allowed = scheduled_at + jitter
            conn.execute(
                """
                INSERT INTO rate_slots (channel, next_allowed_at)
                VALUES (?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    next_allowed_at = excluded.next_allowed_at
                """,
                (channel, updated_next_allowed),
            )
            return wait_sec

    @contextlib.contextmanager
    def acquire_concurrency(
        self,
        resource: str,
        max_slots: int,
        *,
        lease_sec: float = 120.0,
        wait_timeout_sec: float = 120.0,
        poll_sec: float = 0.25,
        sleep_fn: Callable[[float], None] = time.sleep,
        pid_alive_fn: Callable[[int], bool] = _pid_is_alive,
    ) -> Iterator[None]:
        """Acquire a cross-process concurrency lease for `resource` (<= 0 disables limit)."""
        limit = int(max_slots)
        if limit <= 0:
            yield
            return

        slot_id = uuid.uuid4().hex
        my_pid = os.getpid()
        deadline = time.monotonic() + max(0.0, float(wait_timeout_sec))

        while True:
            cur_now = time.time()
            acquired = False
            with self._connect() as conn, self._immediate_tx(conn):
                conn.execute(
                    "DELETE FROM concurrency_leases WHERE resource = ? AND expires_at <= ?",
                    (resource, cur_now),
                )
                rows = conn.execute(
                    "SELECT slot_id, pid FROM concurrency_leases WHERE resource = ?",
                    (resource,),
                ).fetchall()
                stale_ids = [str(sid) for sid, pid in rows if not pid_alive_fn(int(pid))]
                for sid in stale_ids:
                    conn.execute(
                        "DELETE FROM concurrency_leases WHERE resource = ? AND slot_id = ?",
                        (resource, sid),
                    )
                active_count = len(rows) - len(stale_ids)
                if active_count < limit:
                    conn.execute(
                        """
                        INSERT INTO concurrency_leases (resource, slot_id, pid, expires_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (resource, slot_id, my_pid, cur_now + max(1.0, float(lease_sec))),
                    )
                    acquired = True

            if acquired:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for concurrency slot on '{resource}' (limit={limit})"
                )
            sleep_fn(min(max(0.01, float(poll_sec)), remaining))

        try:
            yield
        finally:
            with self._connect() as conn, self._immediate_tx(conn):
                conn.execute(
                    "DELETE FROM concurrency_leases WHERE resource = ? AND slot_id = ?",
                    (resource, slot_id),
                )

    def record_review_signal(
        self,
        channel: str,
        *,
        ok: bool,
        degraded: bool,
    ) -> tuple[int, int]:
        """Increment run counter since last review and track per-channel consecutive issues."""
        streak_key = f"streak_issue:{channel}"
        with self._connect() as conn, self._immediate_tx(conn):
            row_runs = conn.execute(
                "SELECT value FROM meta_kv WHERE key = 'runs_since_review'"
            ).fetchone()
            runs_since = (int(row_runs[0]) if row_runs else 0) + 1
            conn.execute(
                "INSERT INTO meta_kv (key, value) VALUES ('runs_since_review', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(runs_since),),
            )
            if not ok or degraded:
                row_st = conn.execute(
                    "SELECT value FROM meta_kv WHERE key = ?",
                    (streak_key,),
                ).fetchone()
                streak = (int(row_st[0]) if row_st else 0) + 1
            else:
                streak = 0
            conn.execute(
                "INSERT INTO meta_kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (streak_key, str(streak)),
            )
        return runs_since, streak

    def reset_review_watermark(self, now: float | None = None) -> None:
        """Reset review reminder counter and consecutive-issue streaks after running review."""
        ts = time.time() if now is None else float(now)
        with self._connect() as conn, self._immediate_tx(conn):
            conn.execute(
                "INSERT INTO meta_kv (key, value) VALUES ('runs_since_review', '0') "
                "ON CONFLICT(key) DO UPDATE SET value = '0'"
            )
            conn.execute(
                "INSERT INTO meta_kv (key, value) VALUES ('last_review_ts', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(ts),),
            )
            conn.execute("DELETE FROM meta_kv WHERE key LIKE 'streak_issue:%'")
