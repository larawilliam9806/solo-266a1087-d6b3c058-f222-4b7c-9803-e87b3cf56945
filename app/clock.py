"""Indirection for the service clock.

Production code reads the wall clock in milliseconds since the Unix epoch.
Tests replace :func:`now_ms` with a fake so heartbeat timing and patrol
boundaries are deterministic.
"""
from __future__ import annotations

import time


def now_ms() -> int:
    return time.time_ns() // 1_000_000
