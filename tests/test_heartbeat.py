"""Heartbeat ingestion and the missed-heartbeat patrol."""
from __future__ import annotations

import sqlite3

import pytest

from app import clock
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient

T0 = 1_700_000_000_000


@pytest.fixture()
def fake_clock(monkeypatch):
    """A settable service clock shared by every code path under test."""
    state = {"now": T0}

    def now_ms() -> int:
        return state["now"]

    monkeypatch.setattr(clock, "now_ms", now_ms)
    return state


def beat(client, device_no: str, seq: int, **extra):
    return client.post(
        "/api/heartbeats", json={"device_no": device_no, "seq": seq, **extra}
    )


def patrol(client, missed: int, limit: int = 100):
    return client.get(
        "/api/patrol/offline", params={"missed": missed, "limit": limit}
    )


# --- ingestion -----------------------------------------------------------

def test_heartbeat_accepted_and_timed_by_service_clock(client, fake_clock):
    r = beat(client, "gateway-alpha", 1)
    assert r.status_code == 201, r.text
    assert r.json() == {
        "device_no": "gateway-alpha",
        "accepted": True,
        "last_heartbeat_at_ms": T0,
        "last_heartbeat_seq": 1,
    }

    fake_clock["now"] = T0 + 30_000
    r = beat(client, "gateway-alpha", 2)
    body = r.json()
    assert body["accepted"] is True
    assert body["last_heartbeat_at_ms"] == T0 + 30_000
    assert body["last_heartbeat_seq"] == 2


def test_duplicate_and_smaller_sequences_keep_original_timing(client, fake_clock):
    beat(client, "gateway-beta", 7)
    original = T0

    fake_clock["now"] = T0 + 5_000
    duplicate = beat(client, "gateway-beta", 7).json()
    assert duplicate["accepted"] is False
    assert duplicate["last_heartbeat_at_ms"] == original
    assert duplicate["last_heartbeat_seq"] == 7

    # Device rebooted and its counter restarted: smaller -> ignored.
    fake_clock["now"] = T0 + 9_000
    smaller = beat(client, "gateway-beta", 3).json()
    assert smaller["accepted"] is False
    assert smaller["last_heartbeat_at_ms"] == original
    assert smaller["last_heartbeat_seq"] == 7

    # A later genuinely newer report is accepted and moves the clock.
    fake_clock["now"] = T0 + 20_000
    newer = beat(client, "gateway-beta", 8).json()
    assert newer["accepted"] is True
    assert newer["last_heartbeat_at_ms"] == T0 + 20_000
    assert newer["last_heartbeat_seq"] == 8


def test_unknown_device_is_rejected_and_nothing_is_created(client):
    r = beat(client, "no-such-device", 1)
    assert r.status_code == 404
    assert "unknown device_no" in r.json()["detail"]
    assert all(
        d["name"] != "no-such-device"
        for d in client.get("/api/v2/devices").json()
    )


def test_heartbeat_touches_only_its_own_device_and_not_revision(
    client, fake_clock, raw_conn
):
    before = {
        row[0]: (row[1], row[2], row[3])
        for row in raw_conn.execute(
            "SELECT name, last_heartbeat_at_ms, last_heartbeat_seq, revision "
            "FROM devices"
        )
    }
    beat(client, "meter-water", 1)

    after = {
        row[0]: (row[1], row[2], row[3])
        for row in raw_conn.execute(
            "SELECT name, last_heartbeat_at_ms, last_heartbeat_seq, revision "
            "FROM devices"
        )
    }
    assert after["meter-water"] == (T0, 1, before["meter-water"][2])
    for name in before:
        if name != "meter-water":
            assert after[name] == before[name]
    # Reporting is not a configuration edit.
    assert client.get("/api/v2/devices/9").json()["revision"] == 1


def test_sequence_is_tracked_per_device(client, fake_clock):
    beat(client, "gateway-alpha", 100)
    beat(client, "gateway-beta", 1)
    fake_clock["now"] = T0 + 1_000
    assert beat(client, "gateway-beta", 2).json()["accepted"] is True


# --- patrol selection ----------------------------------------------------

def test_patrol_ignores_disabled_and_never_reporting_devices(client, fake_clock):
    # sensor-hall-2 (id 4) and camera-yard (id 7) are disabled in the sample.
    beat(client, "sensor-hall-2", 1)
    disabled = client.get("/api/v2/devices/4").json()
    assert disabled["enabled"] is False
    # Only gateway-alpha reports; everyone else is enabled but silent.
    beat(client, "gateway-alpha", 1)

    fake_clock["now"] = T0 + 10 * 24 * 3600 * 1000
    body = patrol(client, missed=2, limit=100).json()
    assert [d["device_no"] for d in body["devices"]] == ["gateway-alpha"]


def test_patrol_due_time_and_boundary(client, fake_clock):
    # gateway-alpha period 30 s -> due at T0 + 60 s for two missed beats.
    beat(client, "gateway-alpha", 1)

    fake_clock["now"] = T0 + 59_999
    assert patrol(client, missed=2).json()["devices"] == []

    fake_clock["now"] = T0 + 60_000  # due exactly now -> overdue
    body = patrol(client, missed=2).json()
    assert body["as_of_ms"] == T0 + 60_000
    assert body["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 60_000}
    ]


def test_patrol_missed_two_versus_three(client, fake_clock):
    # alpha: 30 s period, beta: 45 s period.
    beat(client, "gateway-alpha", 1)
    beat(client, "gateway-beta", 1)

    fake_clock["now"] = T0 + 90_000
    two = patrol(client, missed=2).json()
    # alpha due 60 s, beta due 90 s -> both, earliest first.
    assert two["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 60_000},
        {"device_no": "gateway-beta", "due_at_ms": T0 + 90_000},
    ]

    fake_clock["now"] = T0 + 90_000
    three = patrol(client, missed=3).json()
    # alpha due 90 s, beta due 135 s -> only alpha.
    assert three["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 90_000}
    ]


def test_patrol_orders_by_due_time_and_honours_limit(client, fake_clock):
    # camera-door 5 s -> due 10 s; controller 1 s -> due 2 s; alpha 30 s.
    beat(client, "gateway-alpha", 1)
    beat(client, "camera-door", 1)
    beat(client, "controller-line-a", 1)

    fake_clock["now"] = T0 + 100_000
    body = patrol(client, missed=2, limit=2).json()
    assert body["limit"] == 2
    assert body["truncated"] is True
    assert body["overdue_count"] == 2
    assert body["devices"] == [
        {"device_no": "controller-line-a", "due_at_ms": T0 + 2_000},
        {"device_no": "camera-door", "due_at_ms": T0 + 10_000},
    ]

    full = patrol(client, missed=2, limit=3).json()
    assert full["truncated"] is False
    assert [d["device_no"] for d in full["devices"]] == [
        "controller-line-a",
        "camera-door",
        "gateway-alpha",
    ]


def test_patrol_uses_latest_accepted_heartbeat_only(client, fake_clock):
    beat(client, "gateway-alpha", 1)
    fake_clock["now"] = T0 + 50_000
    beat(client, "gateway-alpha", 2)  # accepted; resets the countdown
    fake_clock["now"] = T0 + 70_000
    assert patrol(client, missed=2).json()["devices"] == []
    fake_clock["now"] = T0 + 110_000
    assert patrol(client, missed=2).json()["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 110_000}
    ]


# --- configuration interaction ------------------------------------------

def test_configuration_save_immediately_changes_patrol(client, fake_clock):
    beat(client, "gateway-alpha", 1)

    # New period 120 s via v2: due time now T0+240 s.
    seen = client.get("/api/v2/devices/1").json()
    r = client.put(
        "/api/v2/devices/1",
        json={
            "revision": seen["revision"],
            "heartbeat_period_ms": 120_000,
            "enabled": True,
        },
    )
    assert r.status_code == 200

    fake_clock["now"] = T0 + 100_000
    assert patrol(client, missed=2).json()["devices"] == []
    fake_clock["now"] = T0 + 240_000
    assert patrol(client, missed=2).json()["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 240_000}
    ]


def test_disabling_removes_device_and_enabling_restores_old_timing(
    client, fake_clock
):
    beat(client, "gateway-alpha", 1)
    fake_clock["now"] = T0 + 100_000

    seen = client.get("/api/v1/devices/1").json()
    assert (
        client.put(
            "/api/v1/devices/1",
            json={
                "revision": seen["revision"],
                "heartbeat_period": seen["heartbeat_period"],
                "enabled": False,
            },
        ).status_code
        == 200
    )
    assert patrol(client, missed=2).json()["devices"] == []

    fake_clock["now"] = T0 + 100_000
    enabled = client.get("/api/v1/devices/1").json()
    assert (
        client.put(
            "/api/v1/devices/1",
            json={
                "revision": enabled["revision"],
                "heartbeat_period": enabled["heartbeat_period"],
                "enabled": True,
            },
        ).status_code
        == 200
    )
    # Enabling does not fabricate a heartbeat: the old receive time stands,
    # so the device is immediately overdue.  It clears after it reports.
    assert patrol(client, missed=2).json()["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 60_000}
    ]
    beat(client, "gateway-alpha", 2)
    assert patrol(client, missed=2).json()["devices"] == []


def test_pure_unit_backfill_keeps_due_time(client, fake_clock):
    # Row not backfilled yet; the patrol must still work from legacy seconds.
    beat(client, "gateway-alpha", 1)
    fake_clock["now"] = T0 + 60_000
    before = patrol(client, missed=2).json()["devices"]
    assert before == [{"device_no": "gateway-alpha", "due_at_ms": T0 + 60_000}]

    body = client.post("/admin/migration/run", json={"batch_limit": 100}).json()
    assert body["batch_converted"] == 10

    fake_clock["now"] = T0 + 60_000
    after = patrol(client, missed=2).json()["devices"]
    assert after == before
    assert client.get("/api/v2/devices/1").json()["revision"] == 1


def test_service_restart_continues_heartbeat_timing(settings, fake_clock):
    with TestClient(create_app(settings)) as first:
        beat(first, "gateway-alpha", 4)
        fake_clock["now"] = T0 + 30_000
        beat(first, "gateway-alpha", 5)

    fake_clock["now"] = T0 + 80_000
    with TestClient(create_app(settings)) as second:
        # Still measured from T0+30 s: due at T0+90 s for missed=2.
        assert patrol(second, missed=2).json()["devices"] == []
        fake_clock["now"] = T0 + 90_000
        assert patrol(second, missed=2).json()["devices"] == [
            {"device_no": "gateway-alpha", "due_at_ms": T0 + 90_000}
        ]
        # A replayed old sequence after restart is still a no-op.
        assert beat(second, "gateway-alpha", 2).json()["accepted"] is False


def test_patrol_snapshot_is_stable_while_heartbeats_arrive(client, fake_clock):
    beat(client, "gateway-alpha", 1)
    fake_clock["now"] = T0 + 60_000
    body = patrol(client, missed=2).json()
    assert body["as_of_ms"] == T0 + 60_000
    assert body["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 60_000}
    ]

    # A heartbeat lands after the patrol instant; the next patrol sees it.
    assert beat(client, "gateway-alpha", 2).json()["last_heartbeat_at_ms"] == (
        T0 + 60_000
    )
    assert patrol(client, missed=2).json()["devices"] == []
    fake_clock["now"] = T0 + 120_000
    assert patrol(client, missed=2).json()["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 120_000}
    ]


def test_stale_heartbeat_after_config_change_keeps_new_config_timing(
    client, fake_clock
):
    """Reconfigure, then an old/duplicate report arrives.

    The report must not roll the timing back, and the patrol must keep using
    the newly committed period for the next evaluation.
    """
    beat(client, "gateway-alpha", 10)
    fake_clock["now"] = T0 + 10_000

    # v2 shortens the period to 5 s.
    seen = client.get("/api/v2/devices/1").json()
    assert (
        client.put(
            "/api/v2/devices/1",
            json={
                "revision": seen["revision"],
                "heartbeat_period_ms": 5_000,
                "enabled": True,
            },
        ).status_code
        == 200
    )

    # A duplicate of the pre-change report arrives 10 s later: ignored.
    fake_clock["now"] = T0 + 20_000
    stale = beat(client, "gateway-alpha", 10).json()
    assert stale["accepted"] is False
    assert stale["last_heartbeat_at_ms"] == T0
    assert stale["last_heartbeat_seq"] == 10

    # Due time is still measured from T0, now with the new 5 s period:
    # T0 + 5 s * 2 = T0 + 10 s, already reached.
    fake_clock["now"] = T0 + 20_000
    assert patrol(client, missed=2).json()["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 10_000}
    ]

    # A genuinely newer report is accepted at its receive time.
    newer = beat(client, "gateway-alpha", 11).json()
    assert newer["accepted"] is True
    assert newer["last_heartbeat_at_ms"] == T0 + 20_000
    assert patrol(client, missed=2).json()["devices"] == []

    # The new period still governs the next countdown.
    fake_clock["now"] = T0 + 30_000
    assert patrol(client, missed=2).json()["devices"] == [
        {"device_no": "gateway-alpha", "due_at_ms": T0 + 30_000}
    ]


# --- validation and query shape -----------------------------------------

@pytest.mark.parametrize("missed", [0, 1, 4, -2])
def test_patrol_rejects_unsupported_missed_counts(client, missed):
    r = client.get(
        "/api/patrol/offline", params={"missed": missed, "limit": 10}
    )
    assert r.status_code == 422


@pytest.mark.parametrize("limit", [0, -1])
def test_patrol_rejects_non_positive_limit(client, limit):
    r = client.get(
        "/api/patrol/offline", params={"missed": 2, "limit": limit}
    )
    assert r.status_code == 422


def test_patrol_rejects_limit_above_configured_maximum(db_path):
    app = create_app(
        Settings(db_path=str(db_path), default_batch_limit=3,
                 max_batch_limit=10_000, max_patrol_limit=5)
    )
    with TestClient(app) as c:
        assert c.get(
            "/api/patrol/offline", params={"missed": 2, "limit": 6}
        ).status_code == 422
        assert c.get(
            "/api/patrol/offline", params={"missed": 2, "limit": 5}
        ).status_code == 200


def test_patrol_query_seeks_expression_index(client, raw_conn):
    from app.database import due_expression

    for missed in (2, 3):
        due = due_expression(missed)
        plan = raw_conn.execute(
            "EXPLAIN QUERY PLAN "
            f"SELECT id, {due} AS due_at_ms FROM devices "
            "WHERE enabled = 1 AND last_heartbeat_at_ms IS NOT NULL "
            f"AND {due} <= ? ORDER BY due_at_ms ASC, id ASC LIMIT ?",
            (T0, 10),
        ).fetchall()
        detail = " ".join(row["detail"] for row in plan)
        assert f"idx_devices_patrol_due_{missed}" in detail
        assert "SCAN devices" not in detail


def test_heartbeat_validation(client):
    assert client.post(
        "/api/heartbeats", json={"device_no": "", "seq": 1}
    ).status_code == 422
    assert client.post(
        "/api/heartbeats", json={"device_no": "gateway-alpha", "seq": -1}
    ).status_code == 422
    assert client.post(
        "/api/heartbeats", json={"seq": 1}
    ).status_code == 422


def test_patrol_on_fresh_empty_database(fresh_client, fake_clock):
    body = patrol(fresh_client, missed=2).json()
    assert body["devices"] == []
    assert body["overdue_count"] == 0
    assert body["truncated"] is False


# --- concurrency ----------------------------------------------------------

def test_concurrent_reports_are_monotonic_and_patrols_do_not_fail(
    client, fake_clock
):
    """Many reporters, config writers and patrol readers at the same time."""
    import threading

    errors: list[Exception] = []
    stop = threading.Event()
    per_device_max: dict[str, int] = {
        "gateway-alpha": 60,
        "gateway-beta": 60,
        "camera-door": 60,
    }

    def reporter(device_no: str, top: int) -> None:
        try:
            for seq in range(1, top + 1):
                r = beat(client, device_no, seq)
                if r.status_code != 201:
                    raise AssertionError(f"heartbeat failed: {r.status_code}")
                body = r.json()
                if body["accepted"] and body["last_heartbeat_seq"] < seq:
                    raise AssertionError("accepted sequence moved backwards")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def patrol_reader() -> None:
        try:
            while not stop.is_set():
                for missed in (2, 3):
                    r = patrol(client, missed=missed, limit=50)
                    if r.status_code != 200:
                        raise AssertionError(f"patrol failed: {r.status_code}")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def config_writer() -> None:
        try:
            while not stop.is_set():
                seen = client.get("/api/v2/devices/2").json()
                r = client.put(
                    "/api/v2/devices/2",
                    json={
                        "revision": seen["revision"],
                        "heartbeat_period_ms": seen["heartbeat_period_ms"],
                        "enabled": True,
                    },
                )
                if r.status_code not in (200, 409):
                    raise AssertionError(f"config save failed: {r.status_code}")
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    workers = [
        threading.Thread(target=reporter, args=(name, top))
        for name, top in per_device_max.items()
    ]
    readers = [
        threading.Thread(target=patrol_reader),
        threading.Thread(target=config_writer),
    ]
    for w in workers + readers:
        w.start()
    for w in workers:
        w.join(timeout=60)
    stop.set()
    for w in readers:
        w.join(timeout=15)

    assert not errors
    import sqlite3

    conn = sqlite3.connect(client.app.state.settings.db_path)
    try:
        stored = {
            name: (seq, at)
            for name, seq, at in conn.execute(
                "SELECT name, last_heartbeat_seq, last_heartbeat_at_ms "
                "FROM devices WHERE name IN ('gateway-alpha', 'gateway-beta', "
                "'camera-door')"
            )
        }
    finally:
        conn.close()
    for name, top in per_device_max.items():
        seq, at = stored[name]
        assert seq == top
        assert at is not None
