"""NIOS V2.1 -- closed-loop trade-close profit-split saga (``G1``).

A single realized trade is not a single ledger write.  It is a short saga:

``COST_ESCROW`` -> ``PROFIT_SPLIT`` -> ``CUSTODY_SWEEP`` -> ``RESERVE_LOCK``

Each stage is an independently observable checkpoint, and every checkpoint is
persisted in the Ring 0 :class:`AtomicStateJournal` **before** the next stage
runs.  A process that dies mid-saga therefore leaves a durable record naming the
exact stage it reached and the compensating action that undoes it, so a restart
recovers deterministically instead of guessing.

Harvest note (Rule 1): the compensation shape is translated from
``temporalio/sdk-python``'s deterministic saga pattern -- a reverse-order list of
compensating callables -- without importing or vendoring that project.

Constitutional constraints:

* all money is integer micro-units (``sec_009``); no float ever enters the ledger;
* ``sum(splits) == realized`` to the last micro;
* capital never crosses a silo boundary (``cross_border_wire_bps == 0``);
* a positive crypto close physically sweeps ``UMFUTURE_MAIN -> MAIN`` through the
  existing :class:`CryptoWalletSweeper` gate ladder;
* a positive regulated-silo close locks the reserve slice as a **virtual**
  :class:`VirtualMarginQuota` instead of wiring money anywhere.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from core.schemas import SplitPolicy, VaultName
from ring0_vault.ibor.ledger_outbox import (
    MICROS_PER_UNIT,
    TAX_ESCROW_ACCOUNT,
    AccountCode,
    DynamicFundSplitEngine,
    IBORLedger,
    LedgerError,
    OverdraftError,
    TransferCode,
    to_micros,
)
from ring0_vault.ibor.tax_and_cost_engine import StatutoryCostEngine
from ring0_vault.kernel.mission_pacing import MissionPacingController
from ring0_vault.silos.crypto_wallet_sweep import (
    CASH_ACCOUNT,
    CRYPTO_SILO,
    DIRECTION_FUTURE_TO_SPOT,
    CryptoWalletSweeper,
    SweepRejected,
)
from ring0_vault.silos.virtual_margin_quota import (
    QuotaRejected,
    VirtualMarginQuotaEngine,
)

__all__ = [
    "PENDING_STATES",
    "SAGA_STAGES",
    "SAGA_JOURNAL_KEY",
    "TradeCloseSaga",
    "ProfitSplitSagaCoordinator",
]

#: ``G1``: the ordered checkpoint ladder of one trade-close saga.
SAGA_STAGES: tuple[str, ...] = (
    "COST_ESCROW",
    "PROFIT_SPLIT",
    "CUSTODY_SWEEP",
    "RESERVE_LOCK",
    "COMPLETED",
)

#: ``G1``: non-terminal states that a restart must surface, never swallow.
#:
#: ``PENDING_SWEEP_VERIFICATION`` is the state a venue call lands in when the
#: transport answers with an unknown outcome (a timeout, a 5xx, a dropped
#: socket).  It is deliberately *not* a failure: the transfer may have been
#: accepted, so compensating blind could strand or double-book capital.  Only the
#: read-only :class:`core.lifecycle_worker.TransactionStateChecker` may resolve it.
PENDING_STATES: tuple[str, ...] = (
    "IN_PROGRESS",
    "RECOVERED_INCOMPLETE",
    "COMPENSATION_REQUIRED",
    "PENDING_SWEEP_VERIFICATION",
    "PENDING_REVERSAL",
)

#: ``G1``: states a *stage* parks the saga in, which must not be sealed COMPLETED.
#:
#: Distinct from :data:`PENDING_STATES` on purpose: ``IN_PROGRESS`` is the normal
#: running state, so sealing on it would make every saga stop one step early.
PARKED_STATES: tuple[str, ...] = (
    "PENDING_SWEEP_VERIFICATION",
    "COMPENSATION_REQUIRED",
    "PENDING_REVERSAL",
)

#: ``G1``: the journal section holding durable saga records.
SAGA_JOURNAL_KEY: str = "profit_split_sagas"

#: Sagas kept in the journal document (bounded so the journal cannot grow forever).
MAX_SAGA_RECORDS: int = 256

#: ``A5``: the statutory drag is accrued into the ledger's fee/tax bucket.  It is
#: deliberately **not** ``TAX_ESCROW``: that account holds the split's own tax
#: leg, and mixing a fill charge into it would make the split's escrow
#: un-reconcilable against ``SplitResult.tax_escrow_micros``.
FEE_TAX_ACCRUAL_ACCOUNT: str = str(AccountCode.FEES)

#: The account the statutory escrow is debited from when the P&L hub can pay.
STATUTORY_SOURCE_ACCOUNTS: tuple[str, ...] = (str(AccountCode.PNL), "CASH")

_NS_PER_SECOND = 1_000_000_000

#: Serialises the *merge* half of :meth:`ProfitSplitSagaCoordinator._persist`.
#:
#: ``AtomicStateJournal.update`` replaces one section wholesale inside its own
#: ``BEGIN IMMEDIATE`` transaction, and a section is a list, so the journal can
#: serialise the write but never the caller's read-merge-write.  Two coordinators
#: over one journal (a rebuilt control plane, a request thread plus the lifecycle
#: worker, two control surfaces) therefore need one process-wide lock around the
#: read, the merge and the write, or the last writer erases the other's rows.
#: Cross-process writers remain the journal's contract: it serialises the
#: transactions, not another process's merge.
_JOURNAL_WRITE_LOCK = threading.RLock()


def _seal(payload: Mapping[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class TradeCloseSaga:
    """One durable, replayable record of a realized trade close."""

    saga_id: str
    silo: str
    symbol: str
    side: str
    mission_id: str
    tranche_id: str
    regime: str
    gross_pnl_micros: int
    notional_micros: int
    statutory_cost_micros: int
    realized_net_micros: int
    state: str
    stage: str
    stages: list[dict[str, Any]] = field(default_factory=list)
    rollbacks: list[str] = field(default_factory=list)
    split: dict[str, Any] | None = None
    sweep: dict[str, Any] | None = None
    reserve_lock: dict[str, Any] | None = None
    #: ``A4``: the pacing mutation this close booked, so the cockpit can prove
    #: the mission actually advanced instead of only claiming it did.
    pacing: dict[str, Any] | None = None
    liquidity_available_at_utc_ns: int | None = None
    cross_border_wire_bps: float = 0.0
    created_at_utc_ns: int = 0
    updated_at_utc_ns: int = 0
    reason: str = ""
    #: Idempotency token (operator supplied or ``client_order_id``).  Two closes
    #: that carry the same token are the same close, and only one may book.
    idempotency_key: str = ""
    #: ``True`` when the caller supplied an already-net P&L (a filled paper order)
    #: so no statutory breakdown was escrowed a second time.
    statutory_prepaid: bool = False

    # -- checkpointing ----------------------------------------------------
    def checkpoint(
        self, stage: str, status: str, *, now_ns: int, detail: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Append one immutable stage checkpoint and advance the cursor."""
        row = {
            "stage": str(stage),
            "status": str(status),
            "at_utc_ns": int(now_ns),
            "detail": dict(detail or {}),
        }
        row["checkpoint_sha256"] = _seal(row)
        self.stages.append(row)
        self.stage = str(stage)
        self.updated_at_utc_ns = int(now_ns)
        return row

    @property
    def progress_pct(self) -> float:
        if not SAGA_STAGES:
            return 0.0
        index = SAGA_STAGES.index(self.stage) if self.stage in SAGA_STAGES else 0
        return round(100.0 * (index + 1) / len(SAGA_STAGES), 4)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "saga_id": self.saga_id,
            "silo": self.silo,
            "symbol": self.symbol,
            "side": self.side,
            "mission_id": self.mission_id,
            "tranche_id": self.tranche_id,
            "regime": self.regime,
            "gross_pnl_micros": int(self.gross_pnl_micros),
            "notional_micros": int(self.notional_micros),
            "statutory_cost_micros": int(self.statutory_cost_micros),
            "realized_net_micros": int(self.realized_net_micros),
            "state": self.state,
            "stage": self.stage,
            "progress_pct": self.progress_pct,
            "stages": [dict(row) for row in self.stages],
            "rollbacks": list(self.rollbacks),
            "split": self.split,
            "sweep": self.sweep,
            "reserve_lock": self.reserve_lock,
            "pacing": self.pacing,
            "liquidity_available_at_utc_ns": self.liquidity_available_at_utc_ns,
            "cross_border_wire_bps": float(self.cross_border_wire_bps),
            "created_at_utc_ns": int(self.created_at_utc_ns),
            "updated_at_utc_ns": int(self.updated_at_utc_ns),
            "reason": self.reason,
            "idempotency_key": self.idempotency_key,
            "statutory_prepaid": bool(self.statutory_prepaid),
        }
        payload["saga_sha256"] = _seal(
            {key: value for key, value in payload.items() if key != "saga_sha256"}
        )
        return payload

    @classmethod
    def from_dict(cls, row: Mapping[str, Any]) -> "TradeCloseSaga":
        return cls(
            saga_id=str(row.get("saga_id", "")),
            silo=str(row.get("silo", "")),
            symbol=str(row.get("symbol", "")),
            side=str(row.get("side", "SELL")),
            mission_id=str(row.get("mission_id", "")),
            tranche_id=str(row.get("tranche_id", "")),
            regime=str(row.get("regime", "NEUTRAL")),
            gross_pnl_micros=int(row.get("gross_pnl_micros", 0)),
            notional_micros=int(row.get("notional_micros", 0)),
            statutory_cost_micros=int(row.get("statutory_cost_micros", 0)),
            realized_net_micros=int(row.get("realized_net_micros", 0)),
            state=str(row.get("state", "IN_PROGRESS")),
            stage=str(row.get("stage", "COST_ESCROW")),
            stages=[dict(item) for item in row.get("stages", ()) if isinstance(item, Mapping)],
            rollbacks=[str(item) for item in row.get("rollbacks", ())],
            split=dict(row["split"]) if isinstance(row.get("split"), Mapping) else None,
            sweep=dict(row["sweep"]) if isinstance(row.get("sweep"), Mapping) else None,
            reserve_lock=(
                dict(row["reserve_lock"])
                if isinstance(row.get("reserve_lock"), Mapping)
                else None
            ),
            pacing=(
                dict(row["pacing"]) if isinstance(row.get("pacing"), Mapping) else None
            ),
            liquidity_available_at_utc_ns=(
                int(row["liquidity_available_at_utc_ns"])
                if row.get("liquidity_available_at_utc_ns") is not None
                else None
            ),
            cross_border_wire_bps=float(row.get("cross_border_wire_bps", 0.0)),
            created_at_utc_ns=int(row.get("created_at_utc_ns", 0)),
            updated_at_utc_ns=int(row.get("updated_at_utc_ns", 0)),
            reason=str(row.get("reason", "")),
            idempotency_key=str(row.get("idempotency_key", "") or ""),
            statutory_prepaid=bool(row.get("statutory_prepaid", False)),
        )


class ProfitSplitSagaCoordinator:
    """Ring 0 coordinator for every realized trade close (``G1``).

    The coordinator owns no broker key and opens no socket.  It composes objects
    that already do the enforcing: the statutory cost engine (``TAX_ESCROW``),
    the dynamic split engine (integer-micro legs), the physical crypto sweeper
    and the virtual margin quota engine.
    """

    def __init__(
        self,
        *,
        ledger: IBORLedger,
        journal: Any,
        split_engine: DynamicFundSplitEngine | None = None,
        pacing: MissionPacingController | None = None,
        sweeper: CryptoWalletSweeper | None = None,
        quota_engine: VirtualMarginQuotaEngine | None = None,
        cost_engine: StatutoryCostEngine | None = None,
        alert_center: Any = None,
        regulated_silos: tuple[str, ...] = ("INDIA_ZERODHA_DHAN", "US_IBKR", "FX_MT5"),
        max_records: int = MAX_SAGA_RECORDS,
    ) -> None:
        self.ledger = ledger
        self.journal = journal
        self.split_engine = split_engine if split_engine is not None else DynamicFundSplitEngine(ledger)
        self.pacing = pacing if pacing is not None else MissionPacingController()
        self.sweeper = sweeper
        self.quota_engine = quota_engine
        self.cost_engine = cost_engine if cost_engine is not None else StatutoryCostEngine()
        #: ``G9``: a reachable incident centre.  Optional on purpose -- Ring 0
        #: must still run headless, but a persistence failure is exactly the kind
        #: of silent corruption an operator has to hear about.
        self.alert_center = alert_center
        self.regulated_silos = tuple(str(item) for item in regulated_silos)
        self.max_records = max(8, int(max_records))
        self._lock = threading.RLock()
        self._records: dict[str, TradeCloseSaga] = {}
        self._order: list[str] = []
        #: ``G1``: a durable saga that could not be written is a lie the next
        #: restart believes.  Never swallowed -- counted, surfaced and alerted.
        self.persist_errors: int = 0
        self.last_persist_error: str | None = None
        self._load()

    # -- persistence ------------------------------------------------------
    def _load(self) -> None:
        #: V2.8 Pass 1: a journal failure used to be an invisible ``return`` that
        #: presented a corrupt saga journal as a clean slate.  ``load_errors``
        #: and ``last_load_error`` make that state observable instead.
        self.load_errors: int = 0
        self.last_load_error: str | None = None
        self.corrupt_journal_detected: bool = False
        try:
            state = self.journal.load()
        except Exception as exc:  # pragma: no cover - a broken journal is not "clean"
            self.load_errors += 1
            self.last_load_error = f"{type(exc).__name__}: {exc}"[:400]
            self.corrupt_journal_detected = True
            return
        rows = state.get(SAGA_JOURNAL_KEY) if isinstance(state, Mapping) else None
        if rows is not None and not isinstance(rows, (list, tuple)):
            self.load_errors += 1
            self.last_load_error = (
                f"SAGA_JOURNAL_NOT_A_SEQUENCE: {type(rows).__name__}"
            )
            self.corrupt_journal_detected = True
            return
        if not isinstance(rows, (list, tuple)):
            return
        for row in rows:
            if not isinstance(row, Mapping):
                self.load_errors += 1
                self.last_load_error = (
                    f"SAGA_ROW_NOT_A_MAPPING: {type(row).__name__}"
                )
                self.corrupt_journal_detected = True
                continue
            try:
                record = TradeCloseSaga.from_dict(row)
            except (TypeError, ValueError) as exc:
                self.load_errors += 1
                self.last_load_error = (
                    f"SAGA_ROW_UNDESERIALIZABLE: {type(exc).__name__}: {exc}"
                )[:400]
                self.corrupt_journal_detected = True
                continue
            if not record.saga_id:
                continue
            self._records[record.saga_id] = record
            self._order.append(record.saga_id)
        # A journal that grew past the retention policy (an older build, a manual
        # edit) is bounded on the way in as well as on every write.
        self._prune()
        # A saga that never reached COMPLETED is durably incomplete: mark it so a
        # restart reports the truth instead of silently forgetting it.
        for record in self._records.values():
            if record.state == "IN_PROGRESS":
                record.state = "RECOVERED_INCOMPLETE"
                record.reason = record.reason or "RESTART_BEFORE_TERMINAL_STAGE"

    def _prune(self) -> None:
        """Keep only the newest ``max_records`` sagas in RAM (insertion order).

        ``_order`` is the insertion log, so the tail is the newest.  Both maps
        are pruned together: pruning one would either leak memory or make
        :meth:`records` raise ``KeyError``.
        """
        cap = int(self.max_records)
        overflow = len(self._order) - cap
        if overflow <= 0:
            return
        for saga_id in self._order[:overflow]:
            self._records.pop(saga_id, None)
        del self._order[:overflow]

    def _persist(self, *, drop_foreign: bool = False) -> None:
        """Merge this instance's sagas into the journal section and write it back.

        ``V2.9``: the section is a shared document, so a write may not be derived
        from this instance's memory alone.  It used to be -- ``update(rows=...)``
        with ``rows`` built from ``self._records`` -- which meant a second
        coordinator (one built after ``reset_v21_state``, or the supervisor next
        to the request thread) rewrote the section down to the handful of ids it
        happened to hold.  Every id booked by the other instance vanished from
        ``GET /api/v2/trades/sagas`` and ``compensate`` answered 404 for a saga
        the client had just been handed.  :meth:`_merged_rows` carries foreign
        ids through and lets this instance win for the ids it owns.

        ``drop_foreign`` is the explicit clean-slate path used by :meth:`reset`,
        which is documented to persist an *empty* section.
        """
        self._prune()
        try:
            # The read and the write must be one critical section across every
            # coordinator in this process; see ``_JOURNAL_WRITE_LOCK``.
            with _JOURNAL_WRITE_LOCK:
                rows = self._merged_rows(drop_foreign=drop_foreign)
                self.journal.update(**{SAGA_JOURNAL_KEY: rows})
        except Exception as exc:  # noqa: BLE001 - counted, surfaced, never swallowed
            self.persist_errors += 1
            self.last_persist_error = f"{type(exc).__name__}: {exc}"
            self._raise_persist_alert(len(self._records))

    def _journal_rows(self) -> list[dict[str, Any]]:
        """The journal's current saga rows, exactly as written (includes foreign ids).

        A journal that cannot be read or that holds a non-sequence answers an
        empty list: the merge then reduces to this instance's own rows -- the
        pre-merge behaviour -- instead of raising on a path that may already be
        reporting a durability failure.
        """
        loader = getattr(self.journal, "load", None)
        if not callable(loader):
            return []
        try:
            state = loader()
        except Exception:  # pragma: no cover - an unreadable journal is a clean slate
            return []
        rows = state.get(SAGA_JOURNAL_KEY) if isinstance(state, Mapping) else None
        if not isinstance(rows, (list, tuple)):
            return []
        return [dict(row) for row in rows if isinstance(row, Mapping)]

    def _merged_rows(self, *, drop_foreign: bool = False) -> list[dict[str, Any]]:
        """This instance's rows overlaid on the journal's, bounded to ``max_records``.

        Order is journal order first, then this instance's newest last, so the
        retention cut below always drops the oldest *foreign* row before it drops
        a row this instance is still serving from memory.  An id this instance
        owns wins: that copy carries the newest checkpoint ladder.
        """
        merged: dict[str, Any] = {}
        if not drop_foreign:
            for row in self._journal_rows():
                saga_id = str(row.get("saga_id", "") or "")
                if not saga_id or saga_id in self._records:
                    continue
                merged[saga_id] = row
        for saga_id in self._order:
            record = self._records.get(saga_id)
            if record is None:  # pragma: no cover - ``_order`` never outlives ``_records``
                continue
            merged[saga_id] = record.to_dict()
        rows = list(merged.values())
        cap = int(self.max_records)
        return rows[-cap:] if len(rows) > cap else rows

    def _raise_persist_alert(self, row_count: int) -> None:
        """Raise ``PERSISTENCE_WRITE_FAILED`` without ever recursing.

        ``AlertCenter`` persists to the same journal, so this call is guarded in
        its own ``try``: a failing alert write may never take down the saga that
        was trying to report the failing saga write.
        """
        center = self.alert_center
        raise_alert = getattr(center, "raise_alert", None)
        if not callable(raise_alert):
            return
        try:
            raise_alert(
                code="PERSISTENCE_WRITE_FAILED",
                severity="CRITICAL",
                source="ring0.profit_split_saga",
                message="the trade-close saga could not be written to the journal",
                detail={
                    "persist_errors": int(self.persist_errors),
                    "last_persist_error": self.last_persist_error,
                    "pending_rows": int(row_count),
                    "journal_key": SAGA_JOURNAL_KEY,
                },
            )
        except Exception:  # noqa: BLE001 - an alert must never recurse into a failure
            return

    # -- reading ----------------------------------------------------------
    def records(self, *, limit: int | None = None) -> tuple[dict[str, Any], ...]:
        with self._lock:
            ids = self._order if limit is None else self._order[-max(1, int(limit)) :]
            return tuple(self._records[saga_id].to_dict() for saga_id in ids)

    def record(self, saga_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._records.get(str(saga_id))
            return found.to_dict() if found is not None else None

    def status(self) -> dict[str, Any]:
        with self._lock:
            counts: dict[str, int] = {}
            for record in self._records.values():
                counts[record.state] = counts.get(record.state, 0) + 1
            return {
                "saga_count": len(self._records),
                "state_counts": counts,
                "stages": list(SAGA_STAGES),
                "journal_key": SAGA_JOURNAL_KEY,
                "journal_backed": True,
                "persist_errors": int(self.persist_errors),
                "last_persist_error": self.last_persist_error,
                "load_errors": int(getattr(self, "load_errors", 0)),
                "last_load_error": getattr(self, "last_load_error", None),
                "corrupt_journal_detected": bool(
                    getattr(self, "corrupt_journal_detected", False)
                ),
                "max_records": int(self.max_records),
                "crypto_sweeper_attached": self.sweeper is not None,
                "quota_engine_attached": self.quota_engine is not None,
                "alert_center_attached": self.alert_center is not None,
                "cross_border_wire_bps": 0.0,
                "law": "sec_015 - capital compounds inside its own silo",
            }

    # -- the saga ---------------------------------------------------------
    def _replay_by_idempotency_key(self, dedupe: str) -> dict[str, Any] | None:
        """The already-booked close carrying ``dedupe``, or ``None``.

        Caller holds :attr:`_lock`, which is what makes this a decision and not a
        hint: the scan and the insert it guards run in the same critical section,
        so a concurrent duplicate can only see either no record (and book) or the
        sealed record (and replay).  A replay returns the *original* record with
        ``deduplicated: True`` and posts no leg -- the second caller receives the
        same ``saga_id`` and the same money already booked by the first.
        """
        for existing in self._records.values():
            if existing.idempotency_key == dedupe:
                replay = existing.to_dict()
                replay["deduplicated"] = True
                return replay
        return None

    def run_trade_close(
        self,
        *,
        silo: str,
        gross_pnl_micros: int,
        notional_micros: int,
        symbol: str = "",
        side: str = "SELL",
        mission_id: str = "",
        tranche_id: str = "",
        regime: str = "NEUTRAL",
        reserve_floor_pct: int = 15,
        tax_escrow_pct: int = 20,
        slippage_bps: float = 0.0,
        now_ns: int | None = None,
        apply_statutory: bool = True,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Run the full trade-close saga and return its sealed record.

        ``gross_pnl_micros`` is the pre-tax realized P&L of the closed position
        in integer micros.  The statutory drag for ``(silo, side, notional)`` is
        escrowed first, so ``realized_net_micros`` is what actually compounds.

        ``apply_statutory=False`` is for a caller that already holds a *net*
        figure (a filled paper order whose venue fee is inside the number).
        Escrowing the breakdown again would tax an already-taxed amount.

        ``idempotency_key`` makes the close replay-safe: a second call carrying a
        token that already produced a saga returns the *original* sealed record
        instead of booking the same P&L twice.
        """
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        token = str(silo).strip().upper()
        for name, value in (
            ("gross_pnl_micros", gross_pnl_micros),
            ("notional_micros", notional_micros),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                # ``sec_009``: money is an integer micro amount.  A float here is
                # a caller defect, and silently truncating it would book a real
                # P&L against a rounded one.
                raise TypeError(
                    f"{name} must be an int micro amount, got {type(value).__name__}"
                )
        gross = int(gross_pnl_micros)
        notional = max(0, int(notional_micros))
        # ``to_micros`` is the only float->micros door, and it floors.
        slippage = float(slippage_bps)
        if not (slippage == slippage):  # NaN guard
            slippage = 0.0

        # ``V2.9``: the split policy is validated *before* this close writes
        # anything.  ``SplitPolicy.__post_init__`` is the single owner of the
        # regime rule, so constructing the policy here is the validation: an
        # invalid ``regime`` used to raise at the split stage, i.e. AFTER the
        # record was inserted and AFTER the statutory escrow posted, leaving an
        # ``IN_PROGRESS`` saga holding real money and an unhandled 500 in front of
        # the operator.  Refused here, the persisted book is untouched and the
        # caller gets one clean ``ValueError`` with the schema's own message.
        floor_pct = max(0, min(90, int(reserve_floor_pct)))
        tax_pct = max(0, min(90 - floor_pct, int(tax_escrow_pct)))
        policy_gate = SplitPolicy(
            regime=str(regime or "NEUTRAL").upper(),
            reserve_floor_pct=floor_pct,
            tax_escrow_pct=tax_pct,
        )
        dedupe = str(idempotency_key or "").strip()
        # ``V2.9``: the idempotency decision, the record insert and the booking
        # are ONE critical section.  The dedupe scan and the insert used to be
        # two, so N concurrent closes carrying the same token all passed the scan
        # before any of them inserted and the same P&L was booked N times.  The
        # lock is held for the whole saga because the stages it guards (escrow,
        # split, custody, reserve lock) *are* the booking: a replay another caller
        # can see must never be a half-written record.
        with self._lock:
            if dedupe:
                replay = self._replay_by_idempotency_key(dedupe)
                if replay is not None:
                    return replay
            if apply_statutory:
                cost = self.cost_engine.breakdown(
                    token, notional, side=str(side or "SELL").upper() or "SELL"
                )
                statutory = int(cost.total_micros)
            else:
                cost = None
                statutory = 0
            realized = gross - statutory
            saga_id = hashlib.sha256(
                f"{token}:{str(symbol).upper()}:{gross}:{notional}:{stamp}:{dedupe}".encode("utf-8")
            ).hexdigest()[:24]
            record = TradeCloseSaga(
                saga_id=saga_id,
                silo=token,
                symbol=str(symbol).upper(),
                side=str(side or "SELL").upper(),
                mission_id=str(mission_id),
                tranche_id=str(tranche_id),
                regime=str(regime or "NEUTRAL").upper(),
                gross_pnl_micros=gross,
                notional_micros=notional,
                statutory_cost_micros=statutory,
                realized_net_micros=realized,
                state="IN_PROGRESS",
                stage="COST_ESCROW",
                created_at_utc_ns=stamp,
                updated_at_utc_ns=stamp,
                idempotency_key=dedupe,
                statutory_prepaid=not apply_statutory,
            )

            self._records[saga_id] = record
            if saga_id not in self._order:
                # Two closes can collide on a caller-supplied ``now_ns`` (or on
                # the same nanosecond) with no token; replacing the record is
                # fine, appending the id twice is not -- ``_prune`` would then pop
                # a record the surviving id still points at.
                self._order.append(saga_id)
            escrow = (
                {"posted": False, "reason": "CALLER_SUPPLIED_NET_PNL", "amount_micros": 0}
                if cost is None
                else self._post_statutory_escrow(record, statutory, stamp)
            )
            record.checkpoint(
                "COST_ESCROW",
                "PREPAID" if cost is None else ("BOOKED" if escrow.get("posted") else "FAILED"),
                now_ns=stamp,
                detail=(
                    {
                        "statutory_cost_micros": 0,
                        "statutory_prepaid": True,
                        "reason": "CALLER_SUPPLIED_NET_PNL",
                        "slippage_bps": round(slippage, 6),
                    }
                    if cost is None
                    else {
                        "floor_bps": float(cost.floor_bps),
                        "statutory_cost_micros": statutory,
                        "components": {item.key: int(item.micros) for item in cost.components},
                        "account": FEE_TAX_ACCRUAL_ACCOUNT,
                        "escrow_transfer_id": int(escrow.get("transfer_id", 0) or 0),
                        "escrow_debit": str(escrow.get("debit", "")),
                        "escrow_posted": bool(escrow.get("posted")),
                        "slippage_bps": round(slippage, 6),
                    }
                ),
            )
            self._persist()
            if cost is not None and not escrow.get("posted") and statutory > 0:
                # The drag could not be booked, so the "realized" figure this
                # saga would compound is a number the book does not carry.
                record.state = "COMPENSATION_REQUIRED"
                record.reason = "COST_ESCROW_FAILED"
                self._persist()
                return record.to_dict()

            # A loss books its cost and stops: there is nothing to split, sweep
            # or lock, and pretending otherwise would invent capital.
            if realized <= 0:
                record.state = "LOSS_RECORDED"
                record.reason = "NON_POSITIVE_REALIZED"
                record.checkpoint(
                    "COMPLETED",
                    "NO_PROFIT",
                    now_ns=stamp,
                    detail={"realized_net_micros": realized},
                )
                self._persist()
                return record.to_dict()

            progress = self._progress(record.mission_id, stamp)
            if not (0.0 <= progress <= 1.0):
                # A stub or exotic pacer can answer NaN/inf; a finite progress is
                # guaranteed here so this construction cannot raise after the
                # record exists and the escrow has posted.
                progress = 0.0
            policy = SplitPolicy(
                mission_progress=progress,
                regime=policy_gate.regime,
                reserve_floor_pct=policy_gate.reserve_floor_pct,
                tax_escrow_pct=policy_gate.tax_escrow_pct,
            )
            record.rollbacks.append(f"REVERSE_SPLIT:{saga_id}")
            self._persist()
            # ``B6``: the reserve slice the split is about to fund is only
            # sweepable through the ``CASH`` hub the sweeper inspects.  Read the
            # reserve cover *before* the split runs, so the custodian can tell a
            # pre-existing reserve (real custody liquidity) from the slice this
            # close just booked for itself.
            reserve_before = self._reserve_cover(token)

            split = self.split_engine.apply(token, realized, policy=policy, now_ns=stamp)
            record.split = split.to_dict()
            if split.splits_sum_micros != realized:  # pragma: no cover - invariant guard
                record.state = "COMPENSATION_REQUIRED"
                record.reason = "SPLIT_SUM_MISMATCH"
                record.checkpoint("PROFIT_SPLIT", "INVARIANT_VIOLATION", now_ns=stamp)
                self._persist()
                return record.to_dict()
            # ``A4``: the mission advances on the REAL net micros, and only after
            # the split actually posted.  Booking it before the split would let a
            # failed split still consume the mission's best-day cap.
            pacing = self._record_pacing(record, realized, stamp)
            record.checkpoint(
                "PROFIT_SPLIT",
                "APPLIED" if split.applied else "SKIPPED",
                now_ns=stamp,
                detail={
                    "long_term_micros": int(split.long_term_micros),
                    "reserve_micros": int(split.reserve_micros),
                    "tax_escrow_micros": int(split.tax_escrow_micros),
                    "scalper_micros": int(split.scalper_micros),
                    "reserve_pct": int(split.reserve_pct),
                    "pacing": pacing,
                },
            )
            self._persist()

            if token == CRYPTO_SILO:
                self._crypto_sweep(
                    record, int(split.reserve_micros), stamp, reserve_before=reserve_before
                )
            else:
                record.checkpoint(
                    "CUSTODY_SWEEP",
                    "NOT_APPLICABLE",
                    now_ns=stamp,
                    detail={"reason": "REGULATED_SILO_PROHIBITS_WALLET_SWEEP"},
                )
                self._persist()

            if token in self.regulated_silos:
                self._reserve_lock(record, int(split.reserve_micros), stamp)
            else:
                record.checkpoint(
                    "RESERVE_LOCK",
                    "NOT_APPLICABLE",
                    now_ns=stamp,
                    detail={"reason": "SILO_HAS_NO_VIRTUAL_MARGIN_SURFACE"},
                )

            if record.state in PARKED_STATES:
                # A stage parked the saga for out-of-band verification.  Sealing it
                # COMPLETED here would erase the evidence the resolver needs.
                self._persist()
                return record.to_dict()

            record.state = "COMPLETED"
            record.reason = "TRADE_CLOSE_SAGA_SEALED"
            record.checkpoint("COMPLETED", "SEALED", now_ns=stamp)
            self._persist()
            return record.to_dict()

    # -- stages -----------------------------------------------------------
    def _progress(self, mission_id: str, stamp: int) -> float:
        """Read-only mission progress (``A4``).

        Before this was a *write*: it called ``record_realized(mission_id, 0)``
        merely to read ``progress``.  A read on the order path must not touch
        the pacer, and the real booking happens in :meth:`_record_pacing` after
        the split posts.
        """
        if not mission_id:
            return 0.0
        try:
            state = self.pacing.state(mission_id)
        except Exception:  # pragma: no cover - defensive
            return 0.0
        if state is None:
            return 0.0
        try:
            return float(state.progress)
        except Exception:  # pragma: no cover - a stub pacer is advisory here
            return 0.0

    def _record_pacing(
        self, record: TradeCloseSaga, realized_micros: int, stamp: int
    ) -> dict[str, Any]:
        """Book the REAL net micros against the mission pacer (``A4``).

        A mission that never advances can never throttle and can never latch
        ``TARGET_LOCK``, which is the whole point of the pacer.  An unregistered
        mission (or a caller-supplied stub) is reported, never raised: the trade
        is already booked at this point and a missing pacer must not unwound it.
        """
        out: dict[str, Any] = {
            "mission_id": str(record.mission_id),
            "booked_micros": int(realized_micros),
            "recorded": False,
        }
        if not record.mission_id:
            out["reason"] = "NO_MISSION"
            record.pacing = out
            return dict(out)
        try:
            state = self.pacing.record_realized(
                record.mission_id, int(realized_micros), now_ns=stamp
            )
        except KeyError:
            out["reason"] = "MISSION_NOT_REGISTERED"
            record.pacing = out
            return dict(out)
        except Exception as exc:  # noqa: BLE001 - pacing is never a money path
            out["reason"] = f"PACING_ERROR:{type(exc).__name__}"
            record.pacing = out
            return dict(out)
        out.update(
            {
                "recorded": True,
                "progress": round(float(state.progress), 8),
                "realized_locked_micros": int(state.realized_locked_micros),
                "target_locked": bool(state.target_locked),
                "day_cap_reached": bool(state.day_cap_reached),
            }
        )
        record.pacing = out
        return dict(out)

    def _post_statutory_escrow(
        self, record: TradeCloseSaga, statutory_micros: int, stamp: int
    ) -> dict[str, Any]:
        """Post the statutory drag as a real two-leg integer transfer (``A5``).

        ``COST_ESCROW`` used to be a metadata claim: the checkpoint said
        ``BOOKED`` while the book had never seen the money.  The drag is now
        debited from the external ``REALIZED_PNL`` hub (falling back to ``CASH``
        when the P&L hub cannot cover it) and credited to ``FEE_TAX_ACCRUAL``, so
        ``sum(debits) == sum(credits)`` and the split's own ``TAX_ESCROW`` leg
        stays exactly ``SplitResult.tax_escrow_micros``.
        """
        amount = int(statutory_micros)
        if amount <= 0:
            return {"posted": False, "reason": "ZERO_STATUTORY", "amount_micros": 0}
        last_error = ""
        for debit in STATUTORY_SOURCE_ACCOUNTS:
            try:
                transfer = self.ledger.transfer_now(
                    record.silo,
                    debit=debit,
                    credit=FEE_TAX_ACCRUAL_ACCOUNT,
                    amount_micros=amount,
                    code=int(TransferCode.CHARGE_ACCRUAL),
                    now_ns=stamp,
                )
            except (OverdraftError, LedgerError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            transfer_id = int(transfer.transfer_id)
            record.rollbacks.append(
                f"REVERSE_COST_ESCROW:{debit}:{transfer_id}:{amount}"
            )
            return {
                "posted": True,
                "debit": debit,
                "credit": FEE_TAX_ACCRUAL_ACCOUNT,
                "amount_micros": amount,
                "transfer_id": transfer_id,
            }
        return {
            "posted": False,
            "reason": f"LEDGER_REFUSED:{last_error}",
            "amount_micros": amount,
        }

    def _reserve_cover(self, silo: str) -> int:
        """Reserve-vault liquidity already held before this close (read only)."""
        try:
            return max(0, int(self.ledger.available(silo, str(VaultName.RESERVE_YIELD))))
        except Exception:  # pragma: no cover - defensive
            return 0

    def _fund_sweep_cash(
        self, record: TradeCloseSaga, target_micros: int, cover_micros: int, stamp: int
    ) -> dict[str, Any]:
        """Move reserve cover into the ``CASH`` hub the sweeper actually reads.

        ``CryptoWalletSweeper.execute`` refuses anything above
        ``ledger.available(silo, CASH)`` (its ``INSUFFICIENT_CASH`` gate), and
        ``DynamicFundSplitEngine.apply`` parks the reserve slice in
        ``RESERVE_YIELD`` -- so the slice was never sweepable.  This moves the
        shortfall back out of the reserve vault as a balanced integer transfer.
        It is bounded by the reserve the silo **already** held before this
        close: a silo with an empty reserve has no spare cash and must report
        ``NO_SWEEPABLE_CASH`` rather than mint a sweep out of the slice it just
        booked for itself.
        """
        try:
            available = max(0, int(self.ledger.available(record.silo, CASH_ACCOUNT)))
        except Exception:  # pragma: no cover - defensive
            available = 0
        shortfall = int(target_micros) - available
        budget = min(
            max(0, int(shortfall)),
            max(0, int(cover_micros)),
        )
        if budget <= 0:
            return {"funded": False, "amount_micros": 0, "available_micros": available}
        try:
            transfer = self.ledger.transfer_now(
                record.silo,
                debit=str(VaultName.RESERVE_YIELD),
                credit=CASH_ACCOUNT,
                amount_micros=budget,
                code=int(TransferCode.PROFIT_RATCHET),
                now_ns=stamp,
            )
        except (OverdraftError, LedgerError) as exc:
            return {
                "funded": False,
                "amount_micros": 0,
                "available_micros": available,
                "reason": f"SWEEP_FUNDING_REFUSED:{type(exc).__name__}",
            }
        transfer_id = int(transfer.transfer_id)
        record.rollbacks.append(f"REVERSE_SWEEP_FUNDING:{transfer_id}:{budget}")
        return {
            "funded": True,
            "amount_micros": budget,
            "available_micros": available + budget,
            "transfer_id": transfer_id,
        }

    def _crypto_sweep(
        self,
        record: TradeCloseSaga,
        reserve_micros: int,
        stamp: int,
        *,
        reserve_before: int = 0,
    ) -> None:
        if self.sweeper is None:
            record.checkpoint(
                "CUSTODY_SWEEP",
                "SKIPPED",
                now_ns=stamp,
                detail={"reason": "NO_SWEEPER_ATTACHED"},
            )
            self._persist()
            return
        try:
            available = int(self.ledger.available(record.silo, CASH_ACCOUNT))
        except Exception:  # pragma: no cover - defensive
            available = 0
        funding = {"funded": False, "amount_micros": 0, "available_micros": available}
        if available < int(reserve_micros):
            funding = self._fund_sweep_cash(
                record, int(reserve_micros), reserve_before, stamp
            )
            available = int(funding.get("available_micros", available))
        amount = min(max(0, int(reserve_micros)), available)
        if amount <= 0:
            record.sweep = {
                "accepted": False,
                "state": "VOIDED",
                "reason": "NO_SWEEPABLE_CASH",
                "reserve_micros": int(reserve_micros),
                "available_micros": available,
                "funding": dict(funding),
            }
            record.checkpoint(
                "CUSTODY_SWEEP",
                "VOIDED",
                now_ns=stamp,
                detail={
                    "reason": "NO_SWEEPABLE_CASH",
                    "available_micros": available,
                    "funding": dict(funding),
                },
            )
            self._persist()
            return
        try:
            intent = self.sweeper.plan(
                record.silo,
                amount,
                direction=DIRECTION_FUTURE_TO_SPOT,
                mission_id=record.mission_id,
                tranche_id=record.tranche_id,
                now_ns=stamp,
            )
            receipt = self.sweeper.execute(intent, now_ns=stamp)
        except SweepRejected as exc:
            record.sweep = {"accepted": False, "reason": getattr(exc, "code", "SWEEP_REJECTED")}
            record.checkpoint(
                "CUSTODY_SWEEP",
                "REJECTED",
                now_ns=stamp,
                detail={"reason": getattr(exc, "code", "SWEEP_REJECTED")},
            )
            self._persist()
            return
        except Exception as exc:  # noqa: BLE001 - an unknown outcome is not a failure
            # A timeout, a dropped socket or a 5xx means the venue *may* have
            # accepted the transfer.  Compensating blind could strand or
            # double-book capital, and letting the exception escape would leave
            # the saga IN_PROGRESS with the caller holding a 500.  Park it for the
            # read-only TransactionStateChecker instead.
            record.state = "PENDING_SWEEP_VERIFICATION"
            record.reason = "SWEEP_OUTCOME_UNKNOWN"
            record.sweep = {
                "accepted": None,
                "state": "PENDING_SWEEP_VERIFICATION",
                "reason": f"{type(exc).__name__}: {exc}",
                "amount_micros": int(amount),
                "verification": "TransactionStateChecker",
            }
            record.checkpoint(
                "CUSTODY_SWEEP",
                "PENDING_SWEEP_VERIFICATION",
                now_ns=stamp,
                detail={
                    "reason": "SWEEP_OUTCOME_UNKNOWN",
                    "error": f"{type(exc).__name__}: {exc}",
                    "amount_micros": int(amount),
                },
            )
            self._persist()
            return
        record.sweep = {
            "accepted": bool(receipt.accepted),
            "state": str(receipt.state),
            "reason": str(receipt.reason),
            "sweep_id": str(intent.sweep_id),
            "amount_micros": int(amount),
            "from_wallet": str(intent.from_wallet),
            "to_wallet": str(intent.to_wallet),
            "transfer_type": int(intent.transfer_type()),
            "transfer_id": int(receipt.transfer_id),
            "signature_present": bool(receipt.signature),
            "intent_sha256": str(intent.compute_digest()),
            "funding": dict(funding),
        }
        record.liquidity_available_at_utc_ns = int(receipt.liquidity_available_at_utc)
        if receipt.accepted:
            record.rollbacks.append(f"VOID_SWEEP_TRANSFER:{intent.sweep_id}:{receipt.transfer_id}")
        record.checkpoint(
            "CUSTODY_SWEEP",
            "COMMITTED" if receipt.accepted else "VOIDED",
            now_ns=stamp,
            detail={
                "sweep_id": str(intent.sweep_id),
                "amount_micros": int(amount),
                "transfer_id": int(receipt.transfer_id),
                "reason": str(receipt.reason),
                "funding": dict(funding),
            },
        )
        self._persist()

    def _reserve_lock(self, record: TradeCloseSaga, reserve_micros: int, stamp: int) -> None:
        if self.quota_engine is None or reserve_micros <= 0:
            record.checkpoint(
                "RESERVE_LOCK",
                "SKIPPED",
                now_ns=stamp,
                detail={"reason": "NO_QUOTA_ENGINE" if self.quota_engine is None else "ZERO_RESERVE"},
            )
            self._persist()
            return
        try:
            quota = self.quota_engine.issue(
                record.silo,
                int(reserve_micros),
                now_ns=stamp,
                mission_id=record.mission_id,
                tranche_id=record.tranche_id,
            )
        except QuotaRejected as exc:
            record.reserve_lock = {
                "issued": False,
                "reason": str(getattr(exc, "code", "QUOTA_REJECTED")),
            }
            record.checkpoint(
                "RESERVE_LOCK",
                "REJECTED",
                now_ns=stamp,
                detail={"reason": str(getattr(exc, "code", "QUOTA_REJECTED"))},
            )
            self._persist()
            return
        except Exception as exc:  # noqa: BLE001 - a quota failure is recoverable
            # The reservation is an in-process ledger write, so an unexpected
            # exception here is a *deterministic* failure: nothing left the silo.
            # Record it and keep the saga terminal-but-flagged instead of raising
            # a 500 out of a money path.
            record.reserve_lock = {
                "issued": False,
                "reason": "QUOTA_ENGINE_ERROR",
                "detail": f"{type(exc).__name__}: {exc}",
            }
            record.state = "COMPENSATION_REQUIRED"
            record.reason = "RESERVE_LOCK_FAILED"
            record.checkpoint(
                "RESERVE_LOCK",
                "FAILED",
                now_ns=stamp,
                detail={"error": f"{type(exc).__name__}: {exc}"},
            )
            self._persist()
            return
        payload = quota.to_dict()
        record.reserve_lock = {
            "issued": True,
            "quota_id": str(payload.get("quota_id", "")),
            "amount_micros": int(reserve_micros),
            "expires_at_utc_ns": int(payload.get("expires_at_utc_ns", 0) or 0),
            "available_at_utc_ns": int(payload.get("available_at_utc_ns", 0) or 0),
            "no_funds_moved": bool(payload.get("no_funds_moved", True)),
        }
        record.rollbacks.append(f"REVOKE_QUOTA:{payload.get('quota_id', '')}")
        record.checkpoint(
            "RESERVE_LOCK",
            "ISSUED",
            now_ns=stamp,
            detail={
                "quota_id": str(payload.get("quota_id", "")),
                "amount_micros": int(reserve_micros),
            },
        )
        self._persist()

    # -- compensation -----------------------------------------------------
    def compensate(self, saga_id: str, *, reason: str = "OPERATOR", now_ns: int | None = None) -> dict[str, Any]:
        """Undo a saga in reverse checkpoint order and persist the outcome.

        Only the reversals that are actually reversible are attempted: a quoted
        virtual margin quota is revoked, a posted split is reversed leg by leg in
        the book, and a committed sweep's transfer is left to the venue
        reconciler (its rollback marker is recorded, never executed blind).  The
        ledger's double-entry conservation is never violated.

        A reversal that fails leaves the saga in ``COMPENSATION_PARTIAL`` rather
        than claiming ``COMPENSATED``: an operator who is told a saga is undone
        must be told the truth.
        """
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        with self._lock:
            record = self._records.get(str(saga_id))
            if record is None:
                raise KeyError(f"unknown saga {saga_id!r}")
            if record.state == "COMPENSATED":
                return record.to_dict()
            # V2.8 Pass 1: the venue may or may not have swept.  Reversing the
            # splits while a physical custody move is unverified books a
            # compensation the venue can still contradict; the operator must
            # resolve the sweep outcome first.
            if record.state == "PENDING_SWEEP_VERIFICATION":
                raise ValueError(
                    "SWEEP_VERIFICATION_PENDING: resolve venue sweep outcome "
                    "before compensating"
                )
            applied: list[str] = []
            failures: list[str] = []
            custody_pending: list[str] = []
            reversed_splits: set[str] = {
                marker.split(":", 1)[1]
                for marker in record.rollbacks
                if marker.startswith("REVERSED_SPLIT:") and ":" in marker
            }
            reversed_escrow: set[str] = {
                marker.split(":", 1)[1]
                for marker in record.rollbacks
                if marker.startswith("REVERSED_COST_ESCROW:") and ":" in marker
            }
            # ``V2.8``: the sweep-funding reversal needs the same idempotency
            # marker as the split and escrow arms.  ``compensate`` is retryable
            # after ``COMPENSATION_PARTIAL``, and without this set a retry
            # reversed ``CASH -> RESERVE_YIELD`` a second time: every leg stayed
            # individually balanced, but the silo was short the funding amount
            # on ``CASH`` and long it on the reserve.  Keyed by transfer id, so
            # two different fundings in one close are each reversed exactly once.
            reversed_funding: set[str] = {
                marker.split(":", 1)[1]
                for marker in record.rollbacks
                if marker.startswith("REVERSED_SWEEP_FUNDING:") and ":" in marker
            }
            # V2.8 Pass 1: a venue sweep that was genuinely reversed is marked so
            # a retried compensation never sends the inverse sweep twice.
            reversed_sweeps: set[str] = {
                marker.split(":", 1)[1]
                for marker in record.rollbacks
                if marker.startswith("REVERSED_SWEEP_TRANSFER:") and ":" in marker
            }
            for marker in reversed(list(record.rollbacks)):
                if marker.startswith("REVOKE_QUOTA:") and self.quota_engine is not None:
                    quota_id = marker.split(":", 1)[1]
                    try:
                        if self.quota_engine.revoke(quota_id, reason=str(reason)):
                            applied.append(marker)
                        else:
                            failures.append(f"REVOKE_NOOP:{marker}")
                    except Exception as exc:  # noqa: BLE001 - record, never swallow
                        failures.append(f"REVOKE_FAILED:{marker}:{type(exc).__name__}")
                elif marker.startswith("REVERSE_SPLIT:"):
                    # ``G1``: a saga that reverses only metadata has not reversed
                    # anything.  The four split legs are moved back to ``CASH``
                    # (and the P&L hub) as balanced integer transfers.
                    split_saga_id = marker.split(":", 1)[1]
                    if split_saga_id in reversed_splits:
                        applied.append(f"ALREADY_REVERSED:{marker}")
                        continue
                    ok, detail = self._reverse_split_legs(record, stamp)
                    if ok:
                        record.rollbacks.append(f"REVERSED_SPLIT:{split_saga_id}")
                        reversed_splits.add(split_saga_id)
                        applied.append(f"LEDGER_REVERSED:{marker}:{detail}")
                    else:
                        failures.append(f"LEDGER_REVERSAL_FAILED:{marker}:{detail}")
                elif marker.startswith("REVERSE_COST_ESCROW:"):
                    parts = marker.split(":")
                    transfer_token = parts[2] if len(parts) > 2 else marker
                    if transfer_token in reversed_escrow:
                        applied.append(f"ALREADY_REVERSED:{marker}")
                        continue
                    ok, detail = self._reverse_cost_escrow(record, parts, stamp)
                    if ok:
                        record.rollbacks.append(f"REVERSED_COST_ESCROW:{transfer_token}")
                        reversed_escrow.add(transfer_token)
                        applied.append(f"LEDGER_REVERSED:{marker}:{detail}")
                    else:
                        failures.append(f"LEDGER_REVERSAL_FAILED:{marker}:{detail}")
                elif marker.startswith("REVERSE_SWEEP_FUNDING:"):
                    parts = marker.split(":")
                    transfer_token = parts[1] if len(parts) > 1 else marker
                    if transfer_token in reversed_funding:
                        applied.append(f"ALREADY_REVERSED:{marker}")
                        continue
                    ok, detail = self._reverse_sweep_funding(record, parts, stamp)
                    if ok:
                        record.rollbacks.append(
                            f"REVERSED_SWEEP_FUNDING:{transfer_token}"
                        )
                        reversed_funding.add(transfer_token)
                        applied.append(f"LEDGER_REVERSED:{marker}:{detail}")
                    else:
                        failures.append(f"LEDGER_REVERSAL_FAILED:{marker}:{detail}")
                elif marker.startswith("VOID_SWEEP_TRANSFER:"):
                    # V2.8 Pass 1: "recorded, not executed" was a lie.  A committed
                    # venue sweep is custody that has left the silo; stamping
                    # COMPENSATED without an inverse sweep told the operator the
                    # money was back when it was still at the venue.
                    parts = marker.split(":")
                    sweep_token = ":".join(parts[1:3]) if len(parts) > 2 else marker
                    if sweep_token in reversed_sweeps:
                        applied.append(f"ALREADY_REVERSED:{marker}")
                        continue
                    ok, detail = self._reverse_venue_sweep(record, parts, stamp)
                    if ok:
                        record.rollbacks.append(
                            f"REVERSED_SWEEP_TRANSFER:{sweep_token}"
                        )
                        reversed_sweeps.add(sweep_token)
                        applied.append(f"CUSTODY_REVERSED:{marker}:{detail}")
                    else:
                        failures.append(f"CUSTODY_REVERSAL_PENDING:{sweep_token}")
                        custody_pending.append(f"{marker}:{detail}")
                elif marker.startswith("REVERSED_"):
                    applied.append(f"ALREADY_REVERSED:{marker}")
                else:
                    applied.append(f"RECORDED:{marker}")
            partial = bool(failures)
            if custody_pending:
                # Never claim COMPENSATED: the venue custody move is un-reversed.
                record.state = "PENDING_REVERSAL"
                record.reason = f"CUSTODY_REVERSAL_REQUIRED:{reason}"
                self._raise_custody_reversal_alert(record, custody_pending)
            else:
                record.state = "COMPENSATION_PARTIAL" if partial else "COMPENSATED"
                record.reason = (
                    f"COMPENSATION_PARTIAL:{reason}" if partial else f"COMPENSATED:{reason}"
                )
            record.checkpoint(
                "COMPLETED",
                record.state,
                now_ns=stamp,
                detail={
                    "applied": applied,
                    "failures": failures,
                    "custody_pending": custody_pending,
                    "reason": str(reason),
                },
            )
            self._persist()
            return record.to_dict()

    # -- honest custody reversal ------------------------------------------
    def _reverse_venue_sweep(
        self, record: TradeCloseSaga, parts: list[str], stamp: int
    ) -> tuple[bool, str]:
        """Attempt a venue-mediated inverse sweep, only on explicit confirmation.

        Ring 0 can reverse a *ledger* leg unilaterally; it cannot reverse a
        physical custody move without the venue saying so.  This therefore
        requires the injected sweeper to expose ``reverse_sweep(...)`` **and** to
        confirm execution.  Anything else is reported as pending.
        """
        sweeper = self.sweeper
        reverse = getattr(sweeper, "reverse_sweep", None)
        if not callable(reverse):
            return False, "NO_VENUE_REVERSAL_CAPABILITY"
        sweep_id = parts[1] if len(parts) > 1 else ""
        transfer_id = parts[2] if len(parts) > 2 else ""
        try:
            result = reverse(
                sweep_id=sweep_id,
                transfer_id=transfer_id,
                reason="COMPENSATION",
                now_ns=stamp,
            )
        except TypeError:
            try:
                result = reverse(sweep_id, transfer_id)
            except Exception as exc:  # noqa: BLE001 - reported, never raised
                return False, f"VENUE_REVERSAL_FAILED:{type(exc).__name__}:{exc}"[:300]
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            return False, f"VENUE_REVERSAL_FAILED:{type(exc).__name__}:{exc}"[:300]
        if isinstance(result, Mapping):
            confirmed = bool(
                result.get("executed")
                or result.get("confirmed")
                or result.get("reversed")
            )
        else:
            confirmed = result is True
        return (True, "VENUE_CONFIRMED") if confirmed else (False, "VENUE_NOT_CONFIRMED")

    def _raise_custody_reversal_alert(
        self, record: TradeCloseSaga, pending: list[str]
    ) -> None:
        """Raise ``CUSTODY_REVERSAL_REQUIRED`` (CRITICAL) without ever recursing."""
        center = self.alert_center
        raise_alert = getattr(center, "raise_alert", None)
        if not callable(raise_alert):
            return
        try:
            raise_alert(
                code="CUSTODY_REVERSAL_REQUIRED",
                severity="CRITICAL",
                source="ring0.profit_split_saga",
                message=(
                    "a committed venue sweep could not be reversed; the saga is "
                    "PENDING_REVERSAL and custody is still at the venue"
                ),
                detail={
                    "saga_id": str(record.saga_id),
                    "silo": str(record.silo),
                    "state": str(record.state),
                    "pending": list(pending),
                },
            )
        except Exception:  # noqa: BLE001 - an alert must never recurse into a failure
            return

    # -- ledger reversal primitives ---------------------------------------
    def _reverse_split_legs(
        self, record: TradeCloseSaga, stamp: int
    ) -> tuple[bool, str]:
        """Move every posted split leg back to ``CASH``/``PNL`` (``G1``)."""
        split = dict(record.split or {})
        if not split or not split.get("applied"):
            return True, "NO_SPLIT_POSTED"
        legs: tuple[tuple[str, int], ...] = (
            (str(VaultName.LONG_TERM_COMPOUNDER), int(split.get("long_term_micros", 0) or 0)),
            (str(VaultName.RESERVE_YIELD), int(split.get("reserve_micros", 0) or 0)),
            (str(VaultName.SPINAL_SCALPER), int(split.get("scalper_micros", 0) or 0)),
            (TAX_ESCROW_ACCOUNT, int(split.get("tax_escrow_micros", 0) or 0)),
        )
        reversed_micros = 0
        for account, amount in legs:
            if amount <= 0:
                continue
            try:
                self.ledger.transfer_now(
                    record.silo,
                    debit=account,
                    credit=CASH_ACCOUNT,
                    amount_micros=amount,
                    code=int(TransferCode.PROFIT_RATCHET),
                    now_ns=stamp,
                )
            except (OverdraftError, LedgerError) as exc:
                return False, f"{account}: {type(exc).__name__}: {exc}"
            except Exception as exc:  # noqa: BLE001 - a reversal must report, not 500
                return False, f"{account}: {type(exc).__name__}: {exc}"
            reversed_micros += amount
        if reversed_micros <= 0:
            return True, "ZERO_LEGS"
        # The split was funded from the P&L hub, so the cash it returned is
        # handed back: a reversal that leaves the silo's CASH inflated has not
        # restored the book, it has minted working capital.
        try:
            self.ledger.transfer_now(
                record.silo,
                debit=CASH_ACCOUNT,
                credit=str(AccountCode.PNL),
                amount_micros=reversed_micros,
                code=int(TransferCode.PROFIT_RATCHET),
                now_ns=stamp,
            )
        except (OverdraftError, LedgerError) as exc:
            return False, f"PNL_RETURN: {type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - a reversal must report, not 500
            return False, f"PNL_RETURN: {type(exc).__name__}: {exc}"
        return True, f"{reversed_micros} micros"

    def _reverse_cost_escrow(
        self, record: TradeCloseSaga, parts: list[str], stamp: int
    ) -> tuple[bool, str]:
        """Undo a statutory escrow posting (``debit -> credit`` becomes reversed)."""
        if len(parts) < 4:
            return False, "MARKER_MALFORMED"
        debit, _transfer_id, amount_token = parts[1], parts[2], parts[3]
        try:
            amount = int(amount_token)
        except (TypeError, ValueError):
            return False, "MARKER_MALFORMED"
        if amount <= 0 or not debit:
            return True, "NOTHING_TO_REVERSE"
        try:
            self.ledger.transfer_now(
                record.silo,
                debit=FEE_TAX_ACCRUAL_ACCOUNT,
                credit=debit,
                amount_micros=amount,
                code=int(TransferCode.CHARGE_ACCRUAL),
                now_ns=stamp,
            )
        except (OverdraftError, LedgerError) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - a reversal must report, not 500
            return False, f"{type(exc).__name__}: {exc}"
        return True, f"{amount} micros"

    def _reverse_sweep_funding(
        self, record: TradeCloseSaga, parts: list[str], stamp: int
    ) -> tuple[bool, str]:
        """Return reserve cover that was moved into ``CASH`` for a sweep."""
        if len(parts) < 3:
            return False, "MARKER_MALFORMED"
        try:
            amount = int(parts[2])
        except (TypeError, ValueError):
            return False, "MARKER_MALFORMED"
        if amount <= 0:
            return True, "NOTHING_TO_REVERSE"
        try:
            self.ledger.transfer_now(
                record.silo,
                debit=CASH_ACCOUNT,
                credit=str(VaultName.RESERVE_YIELD),
                amount_micros=amount,
                code=int(TransferCode.PROFIT_RATCHET),
                now_ns=stamp,
            )
        except (OverdraftError, LedgerError) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - a reversal must report, not 500
            return False, f"{type(exc).__name__}: {exc}"
        return True, f"{amount} micros"

    def resolve_pending_sweep(
        self,
        saga_id: str,
        *,
        resolved_state: str,
        transfer_id: int | None = None,
        reason: str = "TRANSACTION_STATE_CHECKER",
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        """Resolve a saga parked in ``PENDING_SWEEP_VERIFICATION``.

        ``resolved_state`` is the verdict of the read-only checker:

        ``COMMITTED``
            the venue did accept the transfer; the sweep is recorded and the saga
            runs its remaining stages.
        ``VOIDED``
            the venue never saw it; nothing moved, and the saga becomes
            ``COMPENSATED`` with a recorded void marker.

        Any other value is refused: a resolver must not invent an outcome.
        """
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        verdict = str(resolved_state or "").strip().upper()
        if verdict not in ("COMMITTED", "VOIDED"):
            raise ValueError(f"UNRESOLVABLE_STATE:{resolved_state!r}")
        with self._lock:
            record = self._records.get(str(saga_id))
            if record is None:
                raise KeyError(f"unknown saga {saga_id!r}")
            if record.state != "PENDING_SWEEP_VERIFICATION":
                return record.to_dict()
            sweep = dict(record.sweep or {})
            sweep["state"] = verdict
            sweep["resolved_by"] = str(reason)
            sweep["resolved_at_utc_ns"] = stamp
            if transfer_id is not None:
                sweep["transfer_id"] = int(transfer_id)
            sweep["accepted"] = verdict == "COMMITTED"
            record.sweep = sweep
            if verdict == "COMMITTED":
                record.state = "IN_PROGRESS"
                record.reason = "SWEEP_VERIFIED_COMMITTED"
                record.rollbacks.append(
                    f"VOID_SWEEP_TRANSFER:{sweep.get('sweep_id', '')}:{sweep.get('transfer_id', 0)}"
                )
                record.checkpoint(
                    "CUSTODY_SWEEP",
                    "COMMITTED_AFTER_VERIFICATION",
                    now_ns=stamp,
                    detail={
                        "transfer_id": int(sweep.get("transfer_id", 0) or 0),
                        "resolved_by": str(reason),
                    },
                )
                record.state = "COMPLETED"
                record.reason = "TRADE_CLOSE_SAGA_SEALED_AFTER_VERIFICATION"
                record.checkpoint("COMPLETED", "SEALED", now_ns=stamp)
            else:
                record.state = "COMPENSATED"
                record.reason = "SWEEP_VERIFIED_VOIDED"
                record.checkpoint(
                    "COMPLETED",
                    "COMPENSATED",
                    now_ns=stamp,
                    detail={"reason": "SWEEP_VERIFIED_VOIDED", "resolved_by": str(reason)},
                )
            self._persist()
            return record.to_dict()

    def recover(self) -> dict[str, Any]:
        """Report every saga that is not in a terminal state after a restart."""
        with self._lock:
            pending = [
                record.to_dict()
                for record in self._records.values()
                if record.state in PENDING_STATES
            ]
            awaits_verification = sum(
                1 for record in self._records.values() if record.state == "PENDING_SWEEP_VERIFICATION"
            )
            return {
                "pending_count": len(pending),
                "pending": pending,
                "awaiting_sweep_verification": awaits_verification,
                "policy": "INSPECT_THEN_COMPENSATE_OR_REPLAY",
                "as_of_utc_ns": time.time_ns(),
            }

    def reset(self) -> dict[str, Any]:
        """Clean-slate hook: drop every record and persist the empty section."""
        with self._lock:
            dropped = len(self._records)
            self._records = {}
            self._order = []
            self._persist(drop_foreign=True)
            return {"dropped": dropped, "saga_count": 0}

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def micros(units: float) -> int:
        """Expose the single legal float->micros conversion for callers."""
        return int(to_micros(float(units)))

    @staticmethod
    def vault_targets() -> dict[str, str]:
        return {
            "long_term": str(VaultName.LONG_TERM_COMPOUNDER),
            "reserve": str(VaultName.RESERVE_YIELD),
            "scalper": str(VaultName.SPINAL_SCALPER),
            "tax": TAX_ESCROW_ACCOUNT,
            "transfer_code": str(int(TransferCode.PROFIT_RATCHET)),
            "micros_per_unit": str(MICROS_PER_UNIT),
            "seconds_unit": str(_NS_PER_SECOND),
        }
