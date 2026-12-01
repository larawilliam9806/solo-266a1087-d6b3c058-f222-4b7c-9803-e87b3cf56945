"""Heartbeat ingestion and the missed-heartbeat patrol.

Timing rules
------------
* The service times a heartbeat by the instant it *receives* a valid report,
  not by any device-side timestamp.
* A device restarts and its sequence starts over / regresses.  Only a
  strictly greater sequence is accepted; duplicates and smaller sequences
  leave the previously accepted receive time untouched.
* That receive time is persisted, so a service restart simply continues
  from it.
* The patrol only considers devices that are enabled and have reported at
  least once.
* Due time = last accepted receive time + actual period * missed count.
  ``missed`` is chosen by the caller (2 or 3) and so is the row cap.
* The patrol evaluates one snapshot at one instant: ``as_of_ms`` is read
  once and the query runs in one read transaction, while heartbeats and
  configuration edits may keep arriving on other connections.
* Due times come from the device's *actual* period.  Two-version saves
  commit a new enabled/period immediately and therefore change the patrol;
  the pure seconds->milliseconds backfill stores a numerically identical
  period and does not move the due time.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from .. import clock
from .. import database as db
from ..schemas import (
    HeartbeatAccepted,
    HeartbeatReport,
    OverdueDevice,
    PatrolReport,
)

router = APIRouter(tags=["heartbeat"])


@router.post(
    "/api/heartbeats",
    response_model=HeartbeatAccepted,
    status_code=status.HTTP_201_CREATED,
)
def report_heartbeat(payload: HeartbeatReport, request: Request) -> HeartbeatAccepted:
    """Record one device heartbeat.

    Unknown device numbers are rejected.  Reports with a duplicate or
    smaller sequence are accepted as a no-op (``accepted=false``) and keep
    the original timing, which makes retries and post-reboot races safe.
    """
    received_at_ms = clock.now_ms()
    with db.get_conn(request.app.state.settings) as conn:
        row, accepted = db.record_heartbeat(
            conn,
            device_no=payload.device_no,
            seq=payload.seq,
            received_at_ms=received_at_ms,
        )
        if row is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"unknown device_no: {payload.device_no}",
            )
        return HeartbeatAccepted(
            device_no=row["name"],
            accepted=accepted,
            last_heartbeat_at_ms=row["last_heartbeat_at_ms"],
            last_heartbeat_seq=row["last_heartbeat_seq"],
        )


@router.get("/api/patrol/offline", response_model=PatrolReport)
def patrol_offline(
    request: Request,
    missed: int = Query(
        ...,
        ge=2,
        le=3,
        description="consecutive missed heartbeats that count as offline",
    ),
    limit: int = Query(
        ...,
        ge=1,
        description="maximum number of devices to return "
        "(capped by MAX_PATROL_LIMIT)",
    ),
) -> PatrolReport:
    """List enabled, reporting devices whose due time has been reached.

    Results are ordered by due time (earliest first), then by id for a
    stable tie-break.  ``as_of_ms`` is the single patrol instant.
    """
    settings = request.app.state.settings
    if limit > settings.max_patrol_limit:
        raise HTTPException(
            422,
            f"limit {limit} exceeds maximum {settings.max_patrol_limit}",
        )

    as_of_ms = clock.now_ms()
    with db.get_conn(settings) as conn:
        rows = db.find_overdue_devices(
            conn, missed=missed, as_of_ms=as_of_ms, limit=limit + 1
        )
    # Ask for one extra row so ``overdue_count`` can signal truncation
    # without a second scan.
    truncated = len(rows) > limit
    rows = rows[:limit]
    return PatrolReport(
        as_of_ms=as_of_ms,
        missed=missed,
        limit=limit,
        overdue_count=len(rows),
        devices=[
            OverdueDevice(device_no=r["name"], due_at_ms=r["due_at_ms"])
            for r in rows
        ],
        truncated=truncated,
    )
