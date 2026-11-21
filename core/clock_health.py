"""Wall-clock health probe for the Ring 0 time gate (``P0-10``).

``sec_011``/``E5`` require Ring 0 to refuse a live order when the host clock has
drifted past its budget: every statutory timestamp (exchange algo ID, session
window, TTL, tax lot) is meaningless if the box thinks it is three minutes in the
future.  The firewall already understands the contract -- a callable returning
``{"ok": bool, "offset_ms": int, "budget_ms": int}`` -- but nothing produced it,
so the gate was wired to ``None`` and never ran.

This module is the honest, offline-deterministic producer:

* **No network, ever.**  A time API call inside the pre-trade path would be a
  blocking I/O hop in the microsecond budget (``sec_010``), so the check is
  purely local.
* **Monotonic vs wall drift.**  The anchor is taken once at first use
  (:func:`_anchor`).  From then on the module compares *elapsed monotonic* time
  with *elapsed wall* time.  A real NTP step, a suspended laptop resuming with a
  stale RTC, or a deliberate ``SetSystemTime`` shows up as a divergence between
  the two clocks; ordinary scheduling jitter does not.
* **Plausible epoch.**  A clock before the 2024 floor or more than a year past
  the build reference is refused outright: a host that thinks it is 1970 cannot
  be trusted to price a session.
* **Cheap and thread-safe.**  Two ``time`` calls and an integer subtraction.

The default budget is deliberately tighter than any venue tolerance and looser
than any plausible scheduling artefact.
"""

from __future__ import annotations

import threading
import time
from typing import Any

__all__ = [
    "CLOCK_BUDGET_MS",
    "MIN_PLAUSIBLE_UTC_NS",
    "clock_health",
    "clock_health_probe",
    "reset_clock_health_anchor",
]

#: Divergence between monotonic and wall-clock elapsed time that trips the gate.
CLOCK_BUDGET_MS: int = 250

#: 2024-01-01T00:00:00Z.  An earlier wall clock is a mis-set RTC, not a drift.
MIN_PLAUSIBLE_UTC_NS: int = 1_704_067_200 * 1_000_000_000

#: Hard ceiling: 2027-01-01T00:00:00Z.  Beyond this the anchor itself is wrong.
MAX_PLAUSIBLE_UTC_NS: int = 1_798_761_600 * 1_000_000_000

_LOCK = threading.Lock()
_ANCHOR_WALL_NS: int | None = None
_ANCHOR_MONO_NS: int | None = None


def _anchor() -> tuple[int, int]:
    """Return (and lazily create) the process-wide (wall, monotonic) anchor."""

    global _ANCHOR_WALL_NS, _ANCHOR_MONO_NS
    with _LOCK:
        if _ANCHOR_WALL_NS is None or _ANCHOR_MONO_NS is None:
            _ANCHOR_WALL_NS = int(time.time_ns())
            _ANCHOR_MONO_NS = int(time.monotonic_ns())
        return _ANCHOR_WALL_NS, _ANCHOR_MONO_NS


def reset_clock_health_anchor() -> None:
    """Re-take the anchor (a test seam; production never calls this)."""

    global _ANCHOR_WALL_NS, _ANCHOR_MONO_NS
    with _LOCK:
        _ANCHOR_WALL_NS = None
        _ANCHOR_MONO_NS = None


def clock_health(
    now_ns: int | None = None,
    *,
    budget_ms: int = CLOCK_BUDGET_MS,
) -> dict[str, Any]:
    """Report whether the wall clock is trustworthy right now.

    ``now_ns`` lets a caller inject the authoritative instant it is about to
    stamp.  When supplied, the drift measured is ``now_ns`` against the local
    wall clock *as of this call*; when omitted the module measures wall-vs-
    monotonic drift since the anchor.
    """

    budget = max(1, int(budget_ms))
    wall_ns = int(time.time_ns())
    mono_ns = int(time.monotonic_ns())
    anchor_wall, anchor_mono = _anchor()

    wall_elapsed_ns = wall_ns - anchor_wall
    mono_elapsed_ns = mono_ns - anchor_mono
    drift_ms = int(round(abs(wall_elapsed_ns - mono_elapsed_ns) / 1_000_000))

    offset_ms = drift_ms
    reason = ""
    ok = True

    if drift_ms > budget:
        ok = False
        reason = "WALL_MONOTONIC_DIVERGENCE"

    if wall_ns < MIN_PLAUSIBLE_UTC_NS:
        ok = False
        reason = reason or "CLOCK_BEFORE_PLAUSIBLE_EPOCH"
        offset_ms = max(
            offset_ms,
            int(round((MIN_PLAUSIBLE_UTC_NS - wall_ns) / 1_000_000)),
        )
    elif wall_ns > MAX_PLAUSIBLE_UTC_NS:  # pragma: no cover - far-future host
        ok = False
        reason = reason or "CLOCK_AFTER_PLAUSIBLE_EPOCH"
        offset_ms = max(
            offset_ms,
            int(round((wall_ns - MAX_PLAUSIBLE_UTC_NS) / 1_000_000)),
        )

    if now_ns is not None:
        # The caller holds an instant it believes is authoritative (a venue
        # timestamp, a replay watermark).  Measure the local clock against it.
        claimed = int(now_ns)
        local_delta_ms = int(round(abs(claimed - wall_ns) / 1_000_000))
        if local_delta_ms > budget:
            ok = False
            reason = reason or "AUTHORITATIVE_INSTANT_DIVERGENCE"
            offset_ms = max(offset_ms, local_delta_ms)

    return {
        "ok": bool(ok),
        "offset_ms": int(offset_ms),
        "budget_ms": budget,
        "reason": reason,
        "wall_utc_ns": wall_ns,
        "monotonic_ns": mono_ns,
        "source": "cpu",
    }


def clock_health_probe(*, budget_ms: int = CLOCK_BUDGET_MS) -> Any:
    """A zero-argument probe for the firewall's ``clock_health`` slot."""

    def _probe() -> dict[str, Any]:
        return clock_health(budget_ms=budget_ms)

    return _probe
