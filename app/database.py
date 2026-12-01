"""SQLite access layer.

Schema evolution
----------------
The legacy configurator stores the heartbeat period as whole seconds in
``devices.heartbeat_period``.  The online migration adds a nullable
``heartbeat_period_ms`` column which becomes the canonical value (ms).

Rows written by the *new* configurator always have a ms value; rows still
written by the *old* configurator have a NULL ms value and are picked up by
the background backfill.  A dedicated ``migration_state`` row keeps the
high-water mark (last migrated rowid) so the backfill resumes after a
restart and reports the number of rows still waiting.
"""
from __future__ import annotations

import math
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from .config import Settings


def _connect(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # Don't open implicit DML transactions for us: every write block uses
    # an explicit BEGIN/COMMIT below.
    conn.isolation_level = None
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# --- DDL -----------------------------------------------------------------

# Legacy table as shipped in the old (seconds-only) sample database.
LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    heartbeat_period INTEGER NOT NULL,
    enabled          INTEGER NOT NULL DEFAULT 1,
    revision         INTEGER NOT NULL DEFAULT 1
)
"""

MIGRATION_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS migration_state (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    last_migrated_id INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

# Heartbeat state is additive: older rows simply have no heartbeat yet.
# ``last_heartbeat_seq`` is the device sequence of the last *accepted*
# report; ``last_heartbeat_at_ms`` is the service receive time of that
# report.  Both are kept on duplicate/out-of-order reports.
HEARTBEAT_DDL = {
    "last_heartbeat_at_ms": (
        "ALTER TABLE devices ADD COLUMN last_heartbeat_at_ms INTEGER"
    ),
    "last_heartbeat_seq": (
        "ALTER TABLE devices ADD COLUMN last_heartbeat_seq INTEGER"
    ),
}

# One partial expression index per supported patrol depth.  The patrol
# query filters and sorts on the same expression, so SQLite can seek
# straight to the overdue rows instead of scanning all reporting devices.
# ``heartbeat_period_ms`` is non-NULL once a row is migrated; the COALESCE
# fallback also covers legacy rows before the backfill reaches them, and
# this seconds*1000 value equals what the pure unit backfill will store,
# so the due time never moves just because a row was converted.
PATROL_INDEXES = tuple(
    f"""
    CREATE INDEX IF NOT EXISTS idx_devices_patrol_due_{missed}
    ON devices (
        last_heartbeat_at_ms
        + COALESCE(heartbeat_period_ms, heartbeat_period * 1000) * {missed}
    )
    WHERE enabled = 1 AND last_heartbeat_at_ms IS NOT NULL
    """
    for missed in (2, 3)
)


def init_db(db_path: str) -> None:
    """Create the schema on a fresh database and upgrade a legacy one.

    The upgrade only *adds* a nullable column; existing rows and their
    revisions are untouched.  The actual unit conversion happens lazily in
    the backfill so a crashed start never leaves half-converted data.
    """
    conn = _connect(db_path)
    try:
        conn.execute(LEGACY_SCHEMA)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(devices)")}
        if "heartbeat_period_ms" not in cols:
            conn.execute(
                "ALTER TABLE devices ADD COLUMN heartbeat_period_ms INTEGER"
            )
        conn.execute(MIGRATION_STATE_SCHEMA)
        # Additive heartbeat columns; safe on both legacy and fresh rows.
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(devices)")}
        for column, ddl in HEARTBEAT_DDL.items():
            if column not in cols:
                conn.execute(ddl)
        for ddl in PATROL_INDEXES:
            conn.execute(ddl)
        conn.execute(
            "INSERT OR IGNORE INTO migration_state (id, last_migrated_id) "
            "VALUES (1, 0)"
        )
    finally:
        conn.close()


# --- connection management ----------------------------------------------

@contextmanager
def get_conn(settings: Settings) -> Iterator[sqlite3.Connection]:
    conn = _connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


# --- unit conversion helpers --------------------------------------------

def seconds_to_ms(seconds: int) -> int:
    return int(seconds) * 1000


def ms_to_seconds_ceil(ms: int) -> int:
    """What the old configurator sees: seconds rounded *up*."""
    return math.ceil(int(ms) / 1000)


# --- device queries ------------------------------------------------------

def get_device(conn: sqlite3.Connection, device_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM devices WHERE id = ?", (device_id,)
    ).fetchone()


def get_device_by_no(
    conn: sqlite3.Connection, device_no: str
) -> sqlite3.Row | None:
    """Devices identify themselves by their stable, unique device number."""
    return conn.execute(
        "SELECT * FROM devices WHERE name = ?", (device_no,)
    ).fetchone()


def record_heartbeat(
    conn: sqlite3.Connection,
    *,
    device_no: str,
    seq: int,
    received_at_ms: int,
) -> tuple[sqlite3.Row | None, bool]:
    """Record one heartbeat report for a single device.

    Returns ``(row, accepted)``.  ``row is None`` means the device number is
    unknown.  A report is accepted only when its sequence is strictly newer
    than the last accepted one.  Duplicate or smaller sequences are ignored
    as a whole and the original receive time is kept.

    The UPDATE touches only the heartbeat columns and a single row, so it
    never conflicts with the configurators (which own the period/enabled
    columns), never bumps ``revision``, and no other device is scanned.
    The sequence comparison lives in the WHERE clause so concurrent reports
    can never move the accepted sequence backwards; RETURNING makes the
    accepted row and the write one atomic statement.
    """
    accepted_row = conn.execute(
        "UPDATE devices "
        "SET last_heartbeat_at_ms = ?, last_heartbeat_seq = ? "
        "WHERE name = ? "
        "AND (last_heartbeat_seq IS NULL OR ? > last_heartbeat_seq) "
        "RETURNING name, last_heartbeat_at_ms, last_heartbeat_seq",
        (received_at_ms, seq, device_no, seq),
    ).fetchone()
    if accepted_row is not None:
        return accepted_row, True

    # Either the device is unknown or the report was a duplicate/regression;
    # in both cases the stored row is returned unchanged.
    row = get_device_by_no(conn, device_no)
    if row is None:
        return None, False
    return row, False


def due_expression(missed: int) -> str:
    """SQL expression for the overdue instant of a reporting device.

    ``last receive + actual period * missed count``.  Kept in one place so
    the patrol query, the partial indexes and any diagnostics agree.
    """
    return (
        "last_heartbeat_at_ms "
        "+ COALESCE(heartbeat_period_ms, heartbeat_period * 1000) "
        f"* {int(missed)}"
    )


def find_overdue_devices(
    conn: sqlite3.Connection,
    *,
    missed: int,
    as_of_ms: int,
    limit: int,
) -> list[sqlite3.Row]:
    """Return enabled, reporting devices whose due time has been reached.

    One statement sees one committed snapshot; ``as_of_ms`` is the single
    patrol instant.  The predicate and ORDER BY both use
    :func:`due_expression`, which is backed by a partial expression index,
    so this seeks directly to overdue rows instead of scanning devices.
    """
    due = due_expression(missed)
    return list(
        conn.execute(
            f"SELECT id, name, last_heartbeat_at_ms, last_heartbeat_seq, "
            f"{due} AS due_at_ms "
            "FROM devices "
            "WHERE enabled = 1 AND last_heartbeat_at_ms IS NOT NULL "
            f"AND {due} <= ? "
            "ORDER BY due_at_ms ASC, id ASC LIMIT ?",
            (as_of_ms, limit),
        )
    )


def list_devices(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM devices ORDER BY id"))


def create_device(
    conn: sqlite3.Connection,
    *,
    name: str,
    enabled: bool,
    heartbeat_period: int | None = None,
    heartbeat_period_ms: int | None = None,
) -> sqlite3.Row:
    """Insert a row from either configurator version.

    Exactly one of the two period representations is supplied; the other
    side is derived so both APIs keep working while migration is in flight.
    """
    if heartbeat_period_ms is not None:
        ms = int(heartbeat_period_ms)
        seconds = ms_to_seconds_ceil(ms)
    else:
        assert heartbeat_period is not None
        seconds = int(heartbeat_period)
        ms = seconds_to_ms(seconds)

    cur = conn.execute(
        "INSERT INTO devices "
        "(name, heartbeat_period, heartbeat_period_ms, enabled, revision) "
        "VALUES (?, ?, ?, ?, 1)",
        (name, seconds, ms, 1 if enabled else 0),
    )
    return get_device(conn, cur.lastrowid)  # type: ignore[arg-type]


def update_legacy(
    conn: sqlite3.Connection,
    *,
    device_id: int,
    expected_revision: int,
    seconds: int,
    enabled: bool,
) -> tuple[sqlite3.Row | None, bool]:
    """Old-configurator write with optimistic locking.

    Returns ``(row, conflict)``.  ``conflict=True`` means the supplied
    revision was stale and the whole write was rejected.

    Rules (see README):
      * unchanged seconds -> only ``enabled`` is written, the real ms period
        is preserved, and the revision is NOT bumped;
      * changed seconds   -> the period is overwritten (sec -> ms) and the
        revision is bumped like any normal edit.
    """
    row = get_device(conn, device_id)
    if row is None:
        return None, False
    if row["revision"] != expected_revision:
        return row, True

    currently_seen_seconds = ms_to_seconds_ceil(
        row["heartbeat_period_ms"]
        if row["heartbeat_period_ms"] is not None
        else seconds_to_ms(row["heartbeat_period"])
    )

    conn.execute("BEGIN")
    try:
        if seconds == currently_seen_seconds:
            # Round-trip save: touch start/stop only, keep the real period.
            conn.execute(
                "UPDATE devices SET enabled = ? WHERE id = ? AND revision = ?",
                (1 if enabled else 0, device_id, expected_revision),
            )
        else:
            # User actually changed the (rounded) seconds value: overwrite
            # the real period and bump the revision.
            conn.execute(
                "UPDATE devices SET heartbeat_period = ?, "
                "heartbeat_period_ms = ?, enabled = ?, revision = revision + 1 "
                "WHERE id = ? AND revision = ?",
                (seconds, seconds_to_ms(seconds), 1 if enabled else 0,
                 device_id, expected_revision),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_device(conn, device_id), False


def update_v2(
    conn: sqlite3.Connection,
    *,
    device_id: int,
    expected_revision: int,
    period_ms: int,
    enabled: bool,
) -> tuple[sqlite3.Row | None, bool]:
    """New-configurator write with optimistic locking."""
    row = get_device(conn, device_id)
    if row is None:
        return None, False
    if row["revision"] != expected_revision:
        return row, True

    seconds = ms_to_seconds_ceil(period_ms)
    conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE devices SET heartbeat_period_ms = ?, heartbeat_period = ?, "
            "enabled = ?, revision = revision + 1 "
            "WHERE id = ? AND revision = ?",
            (period_ms, seconds, 1 if enabled else 0,
             device_id, expected_revision),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_device(conn, device_id), False


# --- migration backfill --------------------------------------------------

def migration_progress(conn: sqlite3.Connection) -> dict[str, Any]:
    state = conn.execute(
        "SELECT last_migrated_id FROM migration_state WHERE id = 1"
    ).fetchone()
    last_id = int(state["last_migrated_id"]) if state else 0
    total = int(conn.execute("SELECT COUNT(*) AS c FROM devices").fetchone()["c"])
    remaining = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE heartbeat_period_ms IS NULL"
        ).fetchone()["c"]
    )
    migrated = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE heartbeat_period_ms IS NOT NULL"
        ).fetchone()["c"]
    )
    return {
        "last_migrated_id": last_id,
        "total_rows": total,
        "migrated_rows": migrated,
        "remaining_rows": remaining,
        "done": remaining == 0,
    }


def run_backfill_batch(
    conn: sqlite3.Connection, *, batch_limit: int
) -> dict[str, Any]:
    """Convert up to ``batch_limit`` legacy rows in one transaction.

    Only rows with ``heartbeat_period_ms IS NULL`` are touched, so a period
    already saved by either configurator is never overwritten.  The revision
    column is deliberately excluded from the UPDATE: pure unit conversion
    must not look like a configuration edit.
    """
    conn.execute("BEGIN")
    try:
        rows = conn.execute(
            "SELECT id, heartbeat_period FROM devices "
            "WHERE heartbeat_period_ms IS NULL ORDER BY id LIMIT ?",
            (batch_limit,),
        ).fetchall()

        converted: list[dict[str, Any]] = []
        max_id: int | None = None
        for row in rows:
            ms = seconds_to_ms(row["heartbeat_period"])
            conn.execute(
                "UPDATE devices SET heartbeat_period_ms = ? "
                "WHERE id = ? AND heartbeat_period_ms IS NULL",
                (ms, row["id"]),
            )
            converted.append(
                {"id": row["id"], "heartbeat_period_ms": ms}
            )
            max_id = row["id"]

        if max_id is not None:
            conn.execute(
                "UPDATE migration_state SET last_migrated_id = ?, "
                "updated_at = datetime('now') WHERE id = 1",
                (max_id,),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    progress = migration_progress(conn)
    progress["batch_converted"] = len(converted)
    progress["converted"] = converted
    return progress
