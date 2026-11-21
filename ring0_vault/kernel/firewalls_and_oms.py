"""NIOS Core v3.0 -- Ring 0 sovereign firewall, ADR-009 path and Smart OMS.

Governing architecture sections
-------------------------------
* ``sec_004`` -- Nautilus ``RiskEngine`` with ``HALTED`` / ``REDUCING`` fast
  paths, and the Smart OMS Maker-Peg / TWAP execution layer.
* ``sec_010`` -- 3-second maker-peg hard cancel, 2 re-peg ceiling, TWAP/Iceberg
  ``<=10%`` of top-of-book, ``<1.0 ms`` global kill.
* ``sec_011`` -- five-step Ring 0 gate: grounding digest, whitelist / daily loss
  / notional caps, conformal + copula, two-phase outbox, hardware/OS signing.
* ``sec_012`` -- ``NoOrphanedOrders``: every cancelled slice voids its
  reservation.
* ``sec_013`` -- ``0.290 ms p50`` / ``0.420 ms p99`` for conformal + firewall +
  sign.
* ``sec_016`` -- execution events to ``stream.ring0.execution-events`` and
  formatted proof cards to ``stream.ring3.cockpit-cards``.
* ``sec_018`` Law 2 -- nothing in this module calls an LLM.

Credential custody
------------------
Broker API keys never leave this module.  :class:`OrderSigner` holds an Ed25519
private key for provenance and a Fernet (AES-256-CBC + HMAC-SHA256) key that
seals the order payload at rest.  Both are generated in Ring 0 memory and are
never written to disk by this module; the production key material lives in
``ring0_vault/silos/key_vault/`` behind the OS keystore.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
import gc
import functools
from dataclasses import dataclass, field, replace
from enum import IntEnum, StrEnum
from typing import Any, Callable, Iterable, Mapping

from core.instrument_registry import (
    InstrumentCheck,
    InstrumentRegistry,
    registry as default_instrument_registry,
)
from core.nats_bus import STREAM_RING0_EXECUTION, STREAM_RING3_COCKPIT
from core.schemas import (
    CorrelatedTrancheHeatError,
    PlainEnglishCockpitCard,
    UnsignedProposal,
    VAULT_NOTIONAL_CAP_PCT,
    VaultName,
    canonical_pairs_digest,
    select_regulatory_rules,
)

from ring0_vault.ibor.ledger_outbox import (
    BrokerAck,
    CrashAtomicOutbox,
    IBORLedger,
    InSiloProfitRatchet,
    LedgerError,
    OverdraftError,
    Reservation,
    SiloGuard,
    to_micros,
)

from ring0_vault.conformal_copula_gate import (
    GATE_LATENCY_BUDGET_NS,
    CrossSiloCopulaShield,
    GateDecision,
    ShieldDecision,
    SplitConformal98Gate,
    silo_market,
)

__all__ = [
    "FIREWALL_LATENCY_P95_BUDGET_NS",
    "ADR009_LATENCY_BUDGET_NS",
    "MAKER_PEG_TIMEOUT_NS",
    "MAKER_PEG_MAX_REPEGS",
    "TWAP_MAX_BOOK_PCT",
    "TradingState",
    "OrderType",
    "FirewallStage",
    "SignedOrder",
    "OrderSigner",
    "FirewallVerdict",
    "SovereignPreTradeFirewall",
    "ADR009Verdict",
    "ADR009ReduceOnlyFastPath",
    "ExecutionEvent",
    "MakerPegChaser",
    "IcebergPlan",
    "TwapIcebergSlicer",
    "DrawdownCircuitBreaker",
    "SmartOMS",
    # V1.9 order lifecycle + tranche independence
    "OrderState",
    "ORDER_TRANSITIONS",
    "VOIDABLE_ORDER_STATES",
    "OrderLifecycle",
    "OrderLifecycleTracker",
    "OrderLifecycleViolation",
    "HedgeExitOrderingViolation",
    "TrancheExposure",
    "IndependenceVerdict",
    "TrancheIndependenceGate",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: ``sec_010`` / ``sec_013``: full five-step Ring 0 gate.
FIREWALL_LATENCY_P95_BUDGET_NS: int = GATE_LATENCY_BUDGET_NS

#: ``sec_004`` / ``sec_010``: ADR-009 reduce-only / flatten path.
ADR009_LATENCY_BUDGET_NS: int = 1_000_000  # 1.0 ms

#: ``sec_010``: maker-peg hard cancel after 3.0 seconds.
MAKER_PEG_TIMEOUT_NS: int = 3_000_000_000

#: ``sec_010``: at most 2 re-pegs before the hard cancel.
MAKER_PEG_MAX_REPEGS: int = 2

#: ``sec_010``: each TWAP/Iceberg child is at most 10% of top-of-book depth.
TWAP_MAX_BOOK_PCT: float = 0.10

_HEX = frozenset("0123456789abcdef")


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class TradingState(StrEnum):
    """Nautilus-style risk state (``sec_004``)."""

    ACTIVE = "ACTIVE"
    REDUCING = "REDUCING"
    HALTED = "HALTED"


class OrderType(StrEnum):
    MAKER_PEG = "MAKER_PEG"
    TWAP_ICEBERG = "TWAP_ICEBERG"
    MARKET_REDUCE_ONLY = "MARKET_REDUCE_ONLY"


class FirewallStage(IntEnum):
    """The ordered stages of the sovereign pre-trade gate.

    ``V1.9`` appends environment-truth stages *after* the five constitutional
    ones, so the numeric value of every pre-V1.9 stage is unchanged.
    """

    GROUNDING = 1
    RISK_LIMITS = 2
    PRECISION_GATES = 3
    OUTBOX = 4
    SIGNING = 5
    TIME_HEALTH = 6
    MARKET_HOURS = 7
    EGRESS_IP = 8
    ALGO_ID = 9
    OPS_LIMIT = 10
    STALENESS = 11
    TRANCHES = 12
    HEDGE_ORDERING = 13

    @property
    def label(self) -> str:
        return {
            FirewallStage.GROUNDING: "GROUNDING_DIGEST",
            FirewallStage.RISK_LIMITS: "RISK_LIMITS",
            FirewallStage.PRECISION_GATES: "CONFORMAL_AND_COPULA",
            FirewallStage.OUTBOX: "TWO_PHASE_OUTBOX",
            FirewallStage.SIGNING: "ED25519_SIGN",
            FirewallStage.TIME_HEALTH: "TIME_HEALTH",
            FirewallStage.MARKET_HOURS: "MARKET_HOURS",
            FirewallStage.EGRESS_IP: "EGRESS_IP_WHITELIST",
            FirewallStage.ALGO_ID: "EXCHANGE_ALGO_ID",
            FirewallStage.OPS_LIMIT: "GLOBAL_OPS_BUCKET",
            FirewallStage.STALENESS: "POSITION_STALENESS",
            FirewallStage.TRANCHES: "TRANCHE_ISOLATION",
            FirewallStage.HEDGE_ORDERING: "HEDGE_EXIT_ORDERING",
        }[self]


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class SignedOrder:
    """A cryptographically sealed, broker-ready order payload."""

    proposal_id: str
    silo: str
    symbol: str
    side: str
    vault: str
    order_type: OrderType
    qty: float
    limit_price: float
    payload_digest: str
    ed25519_signature: str
    fernet_token: str
    outbox_key: str
    signed_at_ns: int
    reduce_only: bool = False
    strategy_id: str = ""
    net_lb_bps: float = 0.0
    #: ``V1.9`` (``B1``/``C7``/``E8``): exchange algo tag, clock offset used to
    #: build the signed request and the consensus fencing epoch.  All three are
    #: inside the signed payload when set, so a tampered tag fails verification.
    exchange_algo_id: str = "NIOS_GENERIC_ALGO"
    algo_id_kind: str = "GENERIC"
    recv_window_offset_ms: int = 0
    fencing_epoch: int = 0

    def payload(self) -> dict[str, Any]:
        """Reconstruct the exact canonical payload that was signed."""
        body: dict[str, Any] = {
            "proposal_id": self.proposal_id,
            "strategy_id": self.strategy_id,
            "silo": self.silo,
            "vault": self.vault,
            "symbol": self.symbol,
            "side": self.side,
            "qty": self.qty,
            "limit_price": self.limit_price,
            "outbox_key": self.outbox_key,
            "net_lb_bps": round(float(self.net_lb_bps), 6),
            "order_type": str(self.order_type),
            "signed_at_ns": self.signed_at_ns,
        }
        if self.exchange_algo_id and self.exchange_algo_id != "NIOS_GENERIC_ALGO":
            body["exchange_algo_id"] = self.exchange_algo_id
        if self.algo_id_kind and self.algo_id_kind != "GENERIC":
            body["algo_id_kind"] = self.algo_id_kind
        if self.recv_window_offset_ms:
            body["recv_window_offset_ms"] = int(self.recv_window_offset_ms)
        if self.fencing_epoch:
            body["fencing_epoch"] = int(self.fencing_epoch)
        return body

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "strategy_id": self.strategy_id,
            "silo": self.silo,
            "symbol": self.symbol,
            "side": self.side,
            "vault": self.vault,
            "order_type": str(self.order_type),
            "qty": self.qty,
            "limit_price": self.limit_price,
            "payload_digest": self.payload_digest,
            "ed25519_signature": self.ed25519_signature,
            "fernet_token": self.fernet_token,
            "outbox_key": self.outbox_key,
            "signed_at_ns": self.signed_at_ns,
            "net_lb_bps": self.net_lb_bps,
            "reduce_only": self.reduce_only,
            "exchange_algo_id": self.exchange_algo_id,
            "algo_id_kind": self.algo_id_kind,
            "recv_window_offset_ms": self.recv_window_offset_ms,
            "fencing_epoch": self.fencing_epoch,
        }


class OrderSigner:
    """Ed25519 provenance signature + Fernet AES-256 payload seal.

    Two distinct jobs, two distinct primitives:

    * **Ed25519** proves *who* sealed the intent -- a 64-byte deterministic
      signature over the canonical payload digest, verifiable by the audit ring
      without ever seeing the private key.
    * **Fernet** (AES-256-CBC + HMAC-SHA256) seals the payload at rest so a
      crashed core dump or a stolen journal row does not leak the order, the
      symbol or the sizing.

    Neither key is ever exported by this class.  ``public_key_hex`` is the only
    material that may legitimately leave Ring 0.
    """

    __slots__ = ("_ed25519", "_fernet", "_public_hex", "_recv_tracker")

    def __init__(self, *, ed25519_seed: bytes | None = None, fernet_key: bytes | None = None) -> None:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        if ed25519_seed is None:
            self._ed25519 = Ed25519PrivateKey.generate()
        else:
            seed = bytes(ed25519_seed)
            if len(seed) != 32:
                raise ValueError("ed25519_seed must be exactly 32 bytes")
            self._ed25519 = Ed25519PrivateKey.from_private_bytes(seed)
        self._fernet = Fernet(fernet_key if fernet_key is not None else Fernet.generate_key())
        self._public_hex = self._ed25519.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()
        # Prime the OpenSSL provider and the Fernet cipher once, off the
        # measured Ring 0 path (the first primitive call costs ~10 ms cold).
        self._ed25519.sign(b"nios-signer-warmup")
        self._fernet.encrypt(b"nios-signer-warmup")
        # V1.9 (C7): the venue clock offset is tracked per signer so every
        # signed request carries the same recvWindow the offset implies.
        from ring0_vault.silos.binance_microstructure import RecvWindowTracker

        self._recv_tracker = RecvWindowTracker()

    # -- identity ---------------------------------------------------------
    @property
    def public_key_hex(self) -> str:
        return self._public_hex

    # -- V1.9 (C7): recvWindow clock offset ------------------------------
    def observe_server_time(self, server_time_ms: int, local_time_ms: int) -> int:
        """Record the venue-vs-local clock offset and return the clamped value."""
        return self._recv_tracker.observe_server_time(int(server_time_ms), int(local_time_ms))

    @property
    def recv_window_offset_ms(self) -> int:
        return self._recv_tracker.offset_ms

    @property
    def recv_window_ms(self) -> int:
        return self._recv_tracker.recv_window_ms

    # -- signing ----------------------------------------------------------
    @staticmethod
    def canonical_payload(payload: Mapping[str, Any]) -> bytes:
        return json.dumps(
            dict(payload), sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")

    def digest(self, payload: Mapping[str, Any]) -> str:
        return hashlib.sha256(self.canonical_payload(payload)).hexdigest()

    def sign_payload(self, payload: Mapping[str, Any]) -> tuple[str, str, str]:
        """Return ``(digest_hex, ed25519_signature_hex, fernet_token)``."""
        raw = self.canonical_payload(payload)
        digest = hashlib.sha256(raw).hexdigest()
        signature = self._ed25519.sign(raw).hex()
        token = self._fernet.encrypt(raw).decode("ascii")
        return digest, signature, token

    def verify(self, payload: Mapping[str, Any], signature_hex: str) -> bool:
        from cryptography.exceptions import InvalidSignature

        try:
            self._ed25519.public_key().verify(
                bytes.fromhex(str(signature_hex)), self.canonical_payload(payload)
            )
            return True
        except (InvalidSignature, ValueError):
            return False

    def open_sealed(self, token: str) -> bytes:
        return self._fernet.decrypt(str(token).encode("ascii"))

    def signed_order(
        self,
        proposal: UnsignedProposal,
        *,
        outbox_key: str,
        net_lb_bps: float,
        order_type: OrderType,
        now_ns: int,
        qty: float | None = None,
        reduce_only: bool | None = None,
        exchange_algo_id: str | None = None,
        algo_id_kind: str | None = None,
        fencing_epoch: int = 0,
    ) -> SignedOrder:
        qty_value = float(proposal.qty if qty is None else qty)
        algo_id = str(
            exchange_algo_id
            if exchange_algo_id is not None
            else getattr(proposal, "exchange_algo_id", "NIOS_GENERIC_ALGO")
        )
        kind = str(
            algo_id_kind
            if algo_id_kind is not None
            else getattr(proposal, "algo_id_kind", "GENERIC")
        ).upper()
        payload = {
            "proposal_id": str(proposal.proposal_id),
            "strategy_id": str(proposal.strategy_id),
            "silo": str(proposal.silo),
            "vault": str(proposal.vault),
            "symbol": str(proposal.symbol),
            "side": str(proposal.side),
            "qty": qty_value,
            "limit_price": float(proposal.limit_price),
            "outbox_key": str(outbox_key),
            "net_lb_bps": round(float(net_lb_bps), 6),
            "order_type": str(order_type),
            "signed_at_ns": int(now_ns),
        }
        if algo_id and algo_id != "NIOS_GENERIC_ALGO":
            payload["exchange_algo_id"] = algo_id
        if kind and kind != "GENERIC":
            payload["algo_id_kind"] = kind
        offset = int(getattr(self, "recv_window_offset_ms", 0))
        if offset:
            payload["recv_window_offset_ms"] = offset
        if int(fencing_epoch):
            payload["fencing_epoch"] = int(fencing_epoch)
        digest, signature, token = self.sign_payload(payload)
        return SignedOrder(
            proposal_id=str(proposal.proposal_id),
            silo=str(proposal.silo),
            symbol=str(proposal.symbol),
            side=str(proposal.side),
            vault=str(proposal.vault),
            order_type=order_type,
            qty=qty_value,
            limit_price=float(proposal.limit_price),
            payload_digest=digest,
            ed25519_signature=signature,
            fernet_token=token,
            outbox_key=str(outbox_key),
            signed_at_ns=int(now_ns),
            reduce_only=(
                bool(proposal.is_reduce_only) if reduce_only is None else bool(reduce_only)
            ),
            strategy_id=str(proposal.strategy_id),
            net_lb_bps=round(float(net_lb_bps), 6),
            exchange_algo_id=algo_id,
            algo_id_kind=kind,
            recv_window_offset_ms=offset,
            fencing_epoch=int(fencing_epoch),
        )

    def verify_order(self, signed: SignedOrder) -> bool:
        """Verify the Ed25519 signature over a :class:`SignedOrder` payload."""
        return self.verify(signed.payload(), signed.ed25519_signature)


# ---------------------------------------------------------------------------
# Firewall
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class FirewallVerdict:
    """Immutable record of one Ring 0 gate evaluation."""

    accepted: bool
    stage_reached: FirewallStage
    stage_name: str
    reason: str
    silo: str
    symbol: str
    proposal_id: str
    latency_ns: int
    net_lb_bps: float
    notional_micros: int
    gate: GateDecision | None = None
    shield: ShieldDecision | None = None
    reservation: Reservation | None = None
    signed: SignedOrder | None = None
    card: PlainEnglishCockpitCard | None = None
    trading_state: TradingState = TradingState.ACTIVE
    sized_down: bool = False

    @property
    def signed_order(self) -> SignedOrder | None:
        return self.signed

    @property
    def within_latency_budget(self) -> bool:
        return self.latency_ns <= FIREWALL_LATENCY_P95_BUDGET_NS

    @property
    def abstain_code(self) -> str:
        if self.accepted:
            return ""
        return str(self.gate.outcome) if self.gate is not None else self.reason.split(":")[0]

    @property
    def code(self) -> str:
        """``V1.9``: the stable error code prefix (``""`` when accepted).

        Every rejection reason is written as ``CODE: detail``, so the code is
        available without re-parsing the whole sentence at the caller.
        """
        if self.accepted:
            return ""
        head = str(self.reason).split(":", 1)[0].strip()
        return head or self.abstain_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "stage_reached": int(self.stage_reached),
            "stage_name": self.stage_name,
            "reason": self.reason,
            "code": self.code,
            "silo": self.silo,
            "symbol": self.symbol,
            "proposal_id": self.proposal_id,
            "latency_ns": self.latency_ns,
            "net_lb_bps": self.net_lb_bps,
            "notional_micros": self.notional_micros,
            "trading_state": str(self.trading_state),
            "sized_down": self.sized_down,
            "abstain_code": self.abstain_code,
            "gate": self.gate.to_dict() if self.gate else None,
            "shield": self.shield.to_dict() if self.shield else None,
            "reservation": self.reservation.to_dict() if self.reservation else None,
            "signed": self.signed.to_dict() if self.signed else None,
            "proof_line": self.card.format_proof_line() if self.card else "",
        }


def _zero_gc(func):
    """Run one hot-path call with cyclic GC paused (``sec_018`` Law 2)."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        was_enabled = gc.isenabled()
        if was_enabled:
            gc.disable()
        try:
            return func(*args, **kwargs)
        finally:
            if was_enabled:
                gc.enable()

    return wrapper


class SovereignPreTradeFirewall:
    """The five-step Ring 0 gate, in the mandated order (``sec_011``).

    ==========  ===========================================================
    Stage       Check
    ==========  ===========================================================
    1 GROUNDING 64-char SHA-256 ``grounding_hash`` (Ring 2 ledger digest or a
                Ring 1 132-byte claim-frame digest), optional registry lookup
    2 RISK      whitelist, per-silo daily loss stop, vault notional caps
    3 GATES     ``SplitConformal98Gate`` then ``CrossSiloCopulaShield``
    4 OUTBOX    two-phase pending reservation in ``CrashAtomicOutbox``
    5 SIGN      Ed25519 + Fernet seal
    ==========  ===========================================================

    A rejection at any stage aborts with that stage recorded; nothing is
    partially reserved and nothing is partially signed.
    """

    def __init__(
        self,
        *,
        ledger: IBORLedger,
        outbox: CrashAtomicOutbox,
        gate: SplitConformal98Gate,
        shield: CrossSiloCopulaShield,
        signer: OrderSigner | None = None,
        guard: SiloGuard | None = None,
        whitelists: Mapping[str, Iterable[str]] | None = None,
        daily_loss_stops_micros: Mapping[str, int] | None = None,
        grounding_store: Any = None,
        require_registered_grounding: bool = False,
        latency_budget_ns: int = FIREWALL_LATENCY_P95_BUDGET_NS,
        # ---- V1.9 environment-truth and regulatory inputs ----------------
        calendar: Any = None,
        egress_ip: str = "",
        egress_whitelist: Mapping[str, Iterable[str]] | None = None,
        ops_bucket: Any = None,
        bus: Any = None,
        applied_seq: int = 0,
        staleness_budget: int = 0,
        clock_health: Any = None,
        tranche_guard: Any = None,
        independence_gate: Any = None,
        require_registered_algo_id: bool = False,
        # ---- V2.8 Pass 2: live-only environment gates ---------------------
        live_silos_provider: Any = None,
        strict_environment_gates: bool = False,
        ssr_active: bool = False,
        last_sale_price: float = 0.0,
        prior_close_price: float = 0.0,
        extended_hours_spread_cap_bps: float = 0.0,
        adl_rank_quantile: float = 0.0,
        funding_bps: float = 0.0,
        locate_fee_bps: float = 0.0,
        borrow_confirmed: bool = True,
    ) -> None:
        self.ledger = ledger
        self.outbox = outbox
        self.gate = gate
        self.shield = shield
        self.signer = signer if signer is not None else OrderSigner()
        self.guard = guard if guard is not None else SiloGuard()
        self.grounding_store = grounding_store
        self.require_registered_grounding = bool(require_registered_grounding)
        self.latency_budget_ns = int(latency_budget_ns)

        # V1.9 (E5/E6/B3/B2/E1): every one of these is optional, so a caller
        # that does not opt in keeps the exact pre-V1.9 verdict path.
        self.calendar = calendar
        self.egress_ip = str(egress_ip or "")
        self.egress_whitelist: dict[str, frozenset[str]] = {
            str(silo): frozenset(str(ip) for ip in ips)
            for silo, ips in (egress_whitelist or {}).items()
        }
        self.ops_bucket = ops_bucket
        self.bus = bus
        self.applied_seq = int(applied_seq)
        self.staleness_budget = int(staleness_budget)
        self.clock_health = clock_health
        self.tranche_guard = tranche_guard
        self.independence_gate = independence_gate
        self.require_registered_algo_id = bool(require_registered_algo_id)
        #: ``P0-10``: which silos are *really* live right now.
        #:
        #: ``live_silos_provider`` is injected by :class:`NIOSCoreOrchestrator`
        #: from the ring 0 silo registry.  When it is present, the environment
        #: gates below (calendar, ops bucket, egress allowlist, clock health and
        #: the registered algo id) are enforced for a LIVE silo and skipped for a
        #: PAPER one, so an offline weekend replay still runs while a live order
        #: can never bypass a closed venue or a spent OPS budget.
        #:
        #: With no provider and ``strict_environment_gates=False`` -- the pre-V2.8
        #: construction used by every direct unit test -- a component the caller
        #: passed explicitly is enforced unconditionally, exactly as before.
        self.live_silos_provider = live_silos_provider
        self.strict_environment_gates = bool(strict_environment_gates)
        self.ssr_active = bool(ssr_active)
        self.last_sale_price = float(last_sale_price)
        self.prior_close_price = float(prior_close_price)
        self.extended_hours_spread_cap_bps = float(extended_hours_spread_cap_bps)
        self.adl_rank_quantile = float(adl_rank_quantile)
        self.funding_bps = float(funding_bps)
        self.locate_fee_bps = float(locate_fee_bps)
        self.borrow_confirmed = bool(borrow_confirmed)
        #: ``E8``: consensus fencing epoch stamped into every signed order.
        self.fencing_epoch = 0
        self._tranche_exposures: list[Any] = []

        self.whitelists: dict[str, frozenset[str]] = {
            str(silo): frozenset(str(s).upper() for s in symbols)
            for silo, symbols in (whitelists or {}).items()
        }
        self.daily_loss_stops: dict[str, int] = {
            str(silo): int(amount) for silo, amount in (daily_loss_stops_micros or {}).items()
        }
        self._realized_pnl: dict[str, int] = {}
        self._state: dict[str, TradingState] = {}
        self._evaluations = 0

    # -- limits -----------------------------------------------------------
    def set_whitelist(self, silo: str, symbols: Iterable[str]) -> None:
        self.whitelists[str(silo)] = frozenset(str(s).upper() for s in symbols)

    def set_daily_loss_stop(self, silo: str, max_daily_loss_micros: int) -> None:
        self.daily_loss_stops[str(silo)] = int(max_daily_loss_micros)

    def record_realized_pnl(self, silo: str, realized_net_micros: int) -> int:
        """Accumulate realised P&L and trip the Tier-3 daily loss stop.

        ``sec_011`` Tier 3: the moment cumulative realised losses reach
        ``max_daily_loss_micros`` the silo locks and becomes reduce-only.  The
        freeze happens *here*, on the settlement path, not on the next order
        attempt -- a stop that only reacts when the next proposal arrives is
        not a stop.  The caller (``SmartOMS`` fill -> ``IBORLedger`` settlement
        -> this method) therefore feeds every settled fill straight in.
        """
        silo = str(silo)
        value = int(realized_net_micros)
        total = self._realized_pnl.get(silo, 0) + value
        self._realized_pnl[silo] = total
        if self.daily_loss_exceeded(silo):
            stop = self.daily_loss_stops.get(silo)
            self._state[silo] = TradingState.HALTED
            self.guard.freeze(
                silo,
                (
                    f"DAILY_LOSS_LIMIT_BREACHED: {silo} realised {max(0, -total)} "
                    f"micros against a {stop} micro daily stop; silo locked and "
                    "reduce-only (ADR-009, sec_011 Tier 3)"
                ),
            )
        return total

    def realized_pnl(self, silo: str) -> int:
        return self._realized_pnl.get(str(silo), 0)

    def daily_loss_exceeded(self, silo: str) -> bool:
        stop = self.daily_loss_stops.get(str(silo))
        if stop is None:
            return False
        return -self.realized_pnl(silo) >= stop

    def trading_state(self, silo: str) -> TradingState:
        if self.guard.is_frozen(str(silo)):
            return TradingState.HALTED
        return self._state.get(str(silo), TradingState.ACTIVE)

    def set_trading_state(self, silo: str, state: TradingState) -> None:
        self._state[str(silo)] = state

    # -- grounding --------------------------------------------------------
    @staticmethod
    def is_valid_digest(digest: str) -> bool:
        token = str(digest or "").strip().lower()
        return len(token) == 64 and all(char in _HEX for char in token)

    # -- live-silo scoping (V2.8 Pass 2) ----------------------------------
    def live_silos(self) -> frozenset[str]:
        """The silos the injected provider reports as ``SiloMode.LIVE``."""

        provider = self.live_silos_provider
        if provider is None:
            return frozenset()
        try:
            raw = provider() if callable(provider) else provider
        except Exception:  # pragma: no cover - a broken provider fails closed
            # A provider that cannot answer must not be read as "nothing live":
            # that would silently disable every environment gate.
            return frozenset({str(silo).upper() for silo in self.whitelists} or {"*"})
        items = raw.items() if isinstance(raw, Mapping) else raw
        live: set[str] = set()
        for item in items or ():
            if isinstance(item, Mapping):
                token = item.get("silo") or item.get("silo_id") or ""
            else:
                token = getattr(item, "silo_id", item)
            text = str(token or "").strip().upper()
            if text:
                live.add(text)
        return frozenset(live)

    def silo_is_live(self, silo: str) -> bool:
        return str(silo or "").strip().upper() in self.live_silos()

    def _gate_active(self, silo: str) -> bool:
        """Whether the environment gates apply to this proposal's silo."""

        if self.live_silos_provider is None and not self.strict_environment_gates:
            # Legacy construction: every explicitly supplied component is live.
            return True
        if self.strict_environment_gates:
            return True
        return self.silo_is_live(silo)

    def verify_grounding(
        self,
        proposal: UnsignedProposal,
        *,
        claim_frame: bytes | bytearray | memoryview | None = None,
    ) -> tuple[bool, str]:
        """Stage 1: accept a Ring 2 ledger digest or a Ring 1 claim-frame digest."""
        digest = str(proposal.grounding_hash or "").strip().lower()
        if len(digest) != 64 or any(char not in _HEX for char in digest):
            return False, "GROUNDING_HASH_MALFORMED: expected a 64-char SHA-256 hex digest"

        if claim_frame is not None:
            frame = bytes(claim_frame)
            computed = hashlib.sha256(frame).hexdigest()
            if computed != digest:
                return (
                    False,
                    f"GROUNDING_HASH_MISMATCH: claim frame hashes to {computed[:12]}... "
                    f"but the proposal cites {digest[:12]}...",
                )
            return True, f"Ring 1 claim-frame SHA-256 verified ({len(frame)}-byte frame)"

        # ``P0-9``: on a LIVE silo a 64-hex digest is not evidence.  Any caller
        # can compute ``sha256(json.dumps(number))``; only a digest that the
        # Ring 2 grounding ledger actually registered proves the number came from
        # a resolvable source fact.  A live order therefore needs registration
        # even when the process-wide flag is off, unless a verified Ring 1 claim
        # frame was supplied (handled above).
        require_registered = bool(self.require_registered_grounding) or self.silo_is_live(
            proposal.silo
        )
        if require_registered:
            store = self.grounding_store
            found = False
            if store is not None:
                checker = getattr(store, "has_grounding_hash", None)
                if callable(checker):
                    found = bool(checker(digest))
                else:
                    contains = getattr(store, "__contains__", None)
                    found = bool(contains(digest)) if callable(contains) else False
            if not found:
                return (
                    False,
                    "UNGROUNDED-NUMERICAL-CLAIM: digest absent from the SHA-256 "
                    "grounding ledger",
                )
            return True, "Ring 2 grounding-ledger digest registered"

        return True, "64-char SHA-256 grounding digest well formed"

    # -- main gate --------------------------------------------------------
    @_zero_gc
    # -- V1.9 environment-truth / regulatory preflight --------------------
    def _in_regular_session(self, silo: str, now_ns: int) -> bool:
        if self.calendar is not None:
            session = self.calendar.session_for(silo, now_ns)
            if session is None:
                return False
            return not session.half_day
        # Deterministic fallback: US regular hours 13:30-20:00 UTC.
        seconds = (int(now_ns) // 1_000_000_000) % 86_400
        return 13 * 3600 + 1800 <= seconds < 20 * 3600

    def preflight_checks(
        self, proposal: UnsignedProposal, *, now_ns: int
    ) -> tuple[FirewallStage, str] | None:
        """Every V1.9 environment/regulatory gate, in one ordered function.

        Returns ``(stage, reason)`` for the first failing check, or ``None``.
        Keeping this separate from :meth:`evaluate` means each check is unit
        testable without a ledger, an outbox or a signer.
        """
        silo = str(proposal.silo).strip().upper()
        reduce_only = bool(getattr(proposal, "is_reduce_only", False))
        # ``P0-10``: the five environment gates below are live-only unless the
        # operator asked for a strict rehearsal.  A PAPER replay on a Sunday is a
        # legitimate offline exercise; a LIVE order on a Sunday is a venue
        # rejection and must never leave Ring 0.
        env_gates = self._gate_active(silo)

        # E5 -- real clock health (fail closed on a budget breach).
        if env_gates and self.clock_health is not None:
            health = self.clock_health() if callable(self.clock_health) else self.clock_health
            if isinstance(health, Mapping):
                healthy = bool(health.get("ok", True))
                offset_ms = int(health.get("offset_ms", 0) or 0)
                budget_ms = int(health.get("budget_ms", 0) or 0)
            else:
                healthy = bool(health)
                offset_ms, budget_ms = 0, 0
            if not healthy:
                return (
                    FirewallStage.TIME_HEALTH,
                    "TIME_HEALTH_BUDGET_BREACH: clock offset "
                    f"{offset_ms} ms exceeds the {budget_ms} ms budget",
                )

        # E6 -- DST-aware venue calendar.
        if env_gates and self.calendar is not None:
            session = self.calendar.session_for(silo, now_ns)
            if session is None:
                return (
                    FirewallStage.MARKET_HOURS,
                    f"VENUE_CLOSED: {silo} has no trading session at {now_ns}",
                )

        # B3 -- static egress IP allowlist.
        whitelist = self.egress_whitelist.get(silo) if env_gates else None
        if (
            silo == "INDIA_ZERODHA_DHAN"
            and whitelist is None
            and not reduce_only
            and (self.silo_is_live(silo) or self.strict_environment_gates)
        ):
            # ``P0-10``: SEBI requires the algo to egress from a registered static
            # IP.  "No allowlist configured" used to mean "no restriction"; for a
            # LIVE Indian order it now means "not approved", so an unset
            # ``NIOS_INDIA_EGRESS_WHITELIST`` blocks the order instead of silently
            # allowing any IP.  A directly constructed PAPER firewall keeps the
            # pre-V2.8 contract, which every unit test relies on.
            return (
                FirewallStage.EGRESS_IP,
                "EGRESS_IP_NOT_WHITELISTED: no static egress allowlist is "
                "configured for INDIA_ZERODHA_DHAN",
            )
        if whitelist is not None:
            ip = str(self.egress_ip or "").strip()
            if not ip or ip not in whitelist:
                return (
                    FirewallStage.EGRESS_IP,
                    f"EGRESS_IP_NOT_WHITELISTED: {ip or '<unset>'} is not approved for {silo}",
                )

        # B1 -- SEBI/NSE algo identification.
        if silo == "INDIA_ZERODHA_DHAN":
            algo_id = str(getattr(proposal, "exchange_algo_id", "") or "").strip()
            kind = str(getattr(proposal, "algo_id_kind", "GENERIC")).strip().upper()
            if not algo_id:
                return (
                    FirewallStage.ALGO_ID,
                    "ALGO-ID-MISSING: Indian orders require exchange_algo_id",
                )
            # A LIVE Indian order must carry a *registered* exchange algo id
            # (``P0-10``); the GENERIC escape hatch is a paper-mode affordance.
            # ``silo_is_live`` is the precise predicate: it is ``False`` for a
            # directly constructed firewall with no live provider (the pre-V2.8
            # contract) and ``True`` only for a silo the registry armed.
            if (self.require_registered_algo_id or self.silo_is_live(silo)) and kind != "REGISTERED":
                return (
                    FirewallStage.ALGO_ID,
                    f"ALGO-ID-MISSING: {algo_id} is GENERIC but this silo requires a REGISTERED id",
                )
            # ``P0-10``: NSE/MSD/67753 forbids a raw MARKET algo order, because a
            # market order cannot carry the mandated price protection.
            order_type = str(getattr(proposal, "order_type", "LIMIT") or "LIMIT").upper()
            if env_gates and order_type == "MARKET" and not reduce_only:
                return (
                    FirewallStage.RISK_LIMITS,
                    "MARKET_ORDER_PROHIBITED_NSE_67753: NSE/MSD/67753 prohibits raw "
                    "MARKET algo orders; use LIMIT/MARKETABLE_LIMIT with price protection",
                )

        # B2 -- global 10 OPS integer-micro token bucket.
        if env_gates and self.ops_bucket is not None:
            try:
                granted = bool(self.ops_bucket.acquire(now_ns=now_ns))
            except Exception:  # pragma: no cover - a limiter must fail closed
                granted = False
            if not granted:
                return (
                    FirewallStage.OPS_LIMIT,
                    "OPS-LIMIT: global 10 OPS token bucket exhausted for this UTC second",
                )

        # E1 -- position-state staleness against the published watermark.
        if self.bus is not None and self.staleness_budget > 0:
            try:
                trailing = int(self.bus.staleness(STREAM_RING0_EXECUTION, self.applied_seq))
            except Exception:  # pragma: no cover - a bus must never raise here
                trailing = 0
            if trailing > self.staleness_budget:
                return (
                    FirewallStage.STALENESS,
                    "STALE_POSITION_STATE: applied_seq "
                    f"{self.applied_seq} trails the published high-water by "
                    f"{trailing} > {self.staleness_budget}",
                )

        # A1 / A8 -- a halted tranche blocks only itself.
        tranche_id = str(getattr(proposal, "tranche_id", "") or "")
        if tranche_id and self.tranche_guard is not None:
            if self.tranche_guard.is_halted(tranche_id):
                return (
                    FirewallStage.TRANCHES,
                    f"TRANCHE_HALT: tranche {tranche_id} is halted; unrelated "
                    "tranches and silos are unaffected",
                )

        # A2 -- correlated-tranche heat and effective independent bets.
        #
        # The gate may answer with a frozen ``IndependenceVerdict`` dataclass
        # (the shipped :class:`TrancheIndependenceGate`) or with a plain
        # mapping (an injected/test double).  Reading it with ``.get()`` alone
        # crashed with ``AttributeError`` on the dataclass, which turned an
        # enabled risk gate into an unhandled 500 on the order path.  Read both
        # shapes, and fail open only when the verdict truly carries no answer.
        if self.independence_gate is not None and self._tranche_exposures:
            verdict = self.independence_gate.evaluate(self._tranche_exposures)
            allowed = getattr(verdict, "allowed", None)
            reason = getattr(verdict, "reason", None)
            if isinstance(verdict, Mapping):
                allowed = verdict.get("allowed", allowed)
                reason = verdict.get("reason", reason)
            if allowed is None:
                allowed = True
            if not allowed:
                return (
                    FirewallStage.TRANCHES,
                    f"CORRELATED_TRANCHE_HEAT_EXCEEDED: {reason or ''}",
                )

        # D2 -- a short sale needs a confirmed borrow and its locate fee.
        if str(proposal.side).upper() == "SELL" and not reduce_only:
            if self.locate_fee_bps > 0.0 and not self.borrow_confirmed:
                return (
                    FirewallStage.RISK_LIMITS,
                    "SHORT_BORROW_UNCONFIRMED: locate fee "
                    f"{self.locate_fee_bps:.2f} bps is priced but the borrow is not confirmed",
                )

        # D4 -- Reg SHO short-sale-restriction uptick rule.
        if silo == "US_IBKR" and self.ssr_active and str(proposal.side).upper() == "SELL":
            uptick_ok = (
                self.prior_close_price > 0.0
                and self.last_sale_price > self.prior_close_price
            )
            if not uptick_ok:
                return (
                    FirewallStage.RISK_LIMITS,
                    "SSR_UPTICK_VIOLATION: short sale is not on an uptick while SSR is active",
                )

        # D5 -- extended-hours spread guard.
        if (
            silo == "US_IBKR"
            and self.extended_hours_spread_cap_bps > 0.0
            and not self._in_regular_session(silo, now_ns)
            and float(proposal.spread_bps) > self.extended_hours_spread_cap_bps
        ):
            return (
                FirewallStage.RISK_LIMITS,
                "EXTENDED_HOURS_SPREAD_GUARD: "
                f"{float(proposal.spread_bps):.1f} bps > "
                f"{self.extended_hours_spread_cap_bps:.1f} bps cap outside regular hours",
            )

        # C2 -- Binance ADL risk budget.
        if silo == "CRYPTO_BINANCE" and self.adl_rank_quantile >= 0.90:
            return (
                FirewallStage.RISK_LIMITS,
                "ADL_RISK_BUDGET_EXCEEDED: adl_rank_quantile "
                f"{self.adl_rank_quantile:.2f} >= 0.90",
            )

        return None

    @staticmethod
    def proposal_digest(proposal: UnsignedProposal) -> str:
        """``F6``: the immutable input commitment checked either side of signing."""
        return canonical_pairs_digest(proposal.to_dict().items())

    def evaluate(
        self,
        proposal: UnsignedProposal,
        *,
        now_ns: int | None = None,
        cost_floor: Any = None,
        claim_frame: bytes | bytearray | memoryview | None = None,
        order_type: OrderType | None = None,
        mode_badge: str = "LIVE CAPITAL",
    ) -> FirewallVerdict:
        """Run the five-stage gate.  Never raises on a policy rejection."""
        started = time.perf_counter_ns()
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        silo = str(proposal.silo)
        symbol = str(proposal.symbol)
        self._evaluations += 1

        def _reject(
            stage: FirewallStage,
            reason: str,
            *,
            gate: GateDecision | None = None,
            shield: ShieldDecision | None = None,
            net_lb: float = 0.0,
            notional: int = 0,
            card: PlainEnglishCockpitCard | None = None,
            sized_down: bool = False,
        ) -> FirewallVerdict:
            return FirewallVerdict(
                accepted=False,
                stage_reached=stage,
                stage_name=stage.label,
                reason=reason,
                silo=silo,
                symbol=symbol,
                proposal_id=str(proposal.proposal_id),
                latency_ns=time.perf_counter_ns() - started,
                net_lb_bps=float(net_lb),
                notional_micros=int(notional),
                gate=gate,
                shield=shield,
                reservation=None,
                signed=None,
                card=card,
                trading_state=self.trading_state(silo),
                sized_down=sized_down,
            )

        # -- stage 0: silo halt / kill latch ------------------------------
        state = self.trading_state(silo)
        if state is TradingState.HALTED:
            return _reject(
                FirewallStage.RISK_LIMITS,
                f"SILO_HALTED: {self.guard.reason(silo) or 'global kill latch is hot'}",
            )

        # -- stage 0b: V1.9 environment truth + regulatory preflight ------
        # F6: commit to the exact proposal inputs *before* any stage can touch
        # the outbox, then prove they did not move before signing.
        frozen_digest = self.proposal_digest(proposal)
        preflight = self.preflight_checks(proposal, now_ns=stamp)
        if preflight is not None:
            return _reject(preflight[0], preflight[1])

        # -- stage 1: grounding digest ------------------------------------
        grounding_ok, grounding_detail = self.verify_grounding(
            proposal, claim_frame=claim_frame
        )
        if not grounding_ok:
            return _reject(FirewallStage.GROUNDING, grounding_detail)

        # -- stage 2: risk limits -----------------------------------------
        whitelist = self.whitelists.get(silo)
        if whitelist is not None and symbol.upper() not in whitelist:
            return _reject(
                FirewallStage.RISK_LIMITS,
                f"SYMBOL_NOT_WHITELISTED: {symbol} is not approved for silo {silo}",
            )

        if self.daily_loss_exceeded(silo):
            return _reject(
                FirewallStage.RISK_LIMITS,
                f"DAILY_LOSS_LIMIT_BREACHED: silo {silo} realised "
                f"{-self.realized_pnl(silo)} micros against a "
                f"{self.daily_loss_stops[silo]} micro stop",
            )

        qty_micros, price_micros, notional_micros, fee_micros, tax_micros = (
            self.outbox.lock_amounts(proposal, cost_floor=cost_floor)
        )
        nav_micros = self.ledger.silo_nav_micros(silo)
        cap_pct = float(VAULT_NOTIONAL_CAP_PCT.get(proposal.vault, 0.05))
        # ``sec_011``: SpinalScalper <= 5% of silo NAV, compounder/swing <= 12%.
        if nav_micros > 0 and notional_micros > int(nav_micros * cap_pct):
            return _reject(
                FirewallStage.RISK_LIMITS,
                f"NOTIONAL_CAP_BREACH: {notional_micros} micros exceeds "
                f"{cap_pct * 100:.0f}% of the {silo} silo NAV ({nav_micros} micros)",
                notional=notional_micros,
            )

        # -- stage 3a: 98% split-conformal precision gate -----------------
        gate_decision = self.gate.evaluate(
            proposal, cost_floor=cost_floor, now_ns=stamp, mode_badge=mode_badge
        )
        if not gate_decision.allowed:
            return _reject(
                FirewallStage.PRECISION_GATES,
                f"{gate_decision.outcome}: {gate_decision.reason}",
                gate=gate_decision,
                net_lb=gate_decision.net_lb_bps,
                notional=notional_micros,
                card=gate_decision.card,
            )

        # -- stage 3b: cross-silo tail-copula shield ----------------------
        market = silo_market(silo)
        shield_decision = self.shield.evaluate(market, notional_micros)
        if not shield_decision.allowed:
            return _reject(
                FirewallStage.PRECISION_GATES,
                f"CORRELATED_HEAT_BLOCK: {shield_decision.reason}",
                gate=gate_decision,
                shield=shield_decision,
                net_lb=gate_decision.net_lb_bps,
                notional=notional_micros,
                card=gate_decision.card,
            )

        effective_qty = proposal.qty
        sized_down = shield_decision.haircut < 1.0
        if sized_down:
            effective_qty = float(proposal.qty) * shield_decision.haircut
            if effective_qty <= 0.0:
                return _reject(
                    FirewallStage.PRECISION_GATES,
                    "CORRELATED_HEAT_BLOCK: sizing haircut collapsed the order to zero",
                    gate=gate_decision,
                    shield=shield_decision,
                    net_lb=gate_decision.net_lb_bps,
                    notional=notional_micros,
                )
            # Re-quantise the NOTIONAL after the haircut so the reservation
            # never locks more than the shield allows.
            qty_micros = int(math.floor(effective_qty * 1_000_000 + 1e-9))
            notional_micros = (qty_micros * price_micros) // 1_000_000

        # -- stage 4: two-phase crash-atomic outbox -----------------------
        # The copula haircut above shrinks the *signed* order to ``effective_qty``
        # (passed to ``signed_order`` below).  The reservation must lock the
        # same reduced notional: reserving the original, unhaircut proposal
        # would over-lock capital and, on fill, post a full-size entry to the
        # book for a half-size execution.  Use a qty-adjusted intent so the
        # deterministic outbox key, the lock amount and the signed order all
        # describe one order.
        reserve_proposal = (
            replace(proposal, qty=effective_qty) if sized_down else proposal
        )
        try:
            reservation = self.outbox.reserve(
                reserve_proposal, now_ns=stamp, cost_floor=cost_floor
            )
        except OverdraftError as exc:
            return _reject(
                FirewallStage.OUTBOX,
                str(exc),
                gate=gate_decision,
                shield=shield_decision,
                net_lb=gate_decision.net_lb_bps,
                notional=notional_micros,
            )
        except LedgerError as exc:  # pragma: no cover - defensive
            return _reject(
                FirewallStage.OUTBOX,
                f"OUTBOX_REJECTED: {exc}",
                gate=gate_decision,
                shield=shield_decision,
                net_lb=gate_decision.net_lb_bps,
                notional=notional_micros,
            )

        # -- stage 5: Ed25519 + Fernet signing ----------------------------
        kind = order_type or (
            OrderType.MAKER_PEG
            if proposal.vault is VaultName.SPINAL_SCALPER
            else OrderType.TWAP_ICEBERG
        )
        signed = self.signer.signed_order(
            proposal,
            outbox_key=reservation.outbox_idempotency_key,
            net_lb_bps=gate_decision.net_lb_bps,
            order_type=kind,
            now_ns=stamp,
            qty=effective_qty,
            exchange_algo_id=proposal.exchange_algo_id,
            algo_id_kind=proposal.algo_id_kind,
            fencing_epoch=self.fencing_epoch,
        )

        # ``F6``: the inputs are frozen, but a bug (or a hostile holder with
        # ``object.__setattr__``) could still move them between the gate and the
        # signature.  If the commitment changed, the reservation is voided and
        # nothing is signed into the book.
        if self.proposal_digest(proposal) != frozen_digest:
            try:
                self.outbox.void(
                    reservation.outbox_idempotency_key,
                    reason="INPUT_MUTATED_BEFORE_SIGNING",
                    now_ns=stamp,
                )
            except LedgerError:  # pragma: no cover - defensive
                pass
            return _reject(
                FirewallStage.SIGNING,
                "INPUT_MUTATED_BEFORE_SIGNING: proposal inputs changed between "
                "gate evaluation and signing",
                gate=gate_decision,
                shield=shield_decision,
                net_lb=gate_decision.net_lb_bps,
                notional=notional_micros,
            )

        latency = time.perf_counter_ns() - started
        return FirewallVerdict(
            accepted=True,
            stage_reached=FirewallStage.SIGNING,
            stage_name=FirewallStage.SIGNING.label,
            reason=(
                f"SIGNED: {grounding_detail}; Net_LB "
                f"{gate_decision.net_lb_bps:+.1f} bps; "
                f"{shield_decision.reason}; outbox "
                f"{reservation.outbox_idempotency_key[:12]}..."
            ),
            silo=silo,
            symbol=symbol,
            proposal_id=str(proposal.proposal_id),
            latency_ns=latency,
            net_lb_bps=float(gate_decision.net_lb_bps),
            notional_micros=notional_micros,
            gate=gate_decision,
            shield=shield_decision,
            reservation=reservation,
            signed=signed,
            card=gate_decision.card,
            trading_state=state,
            sized_down=sized_down,
        )

    # -- introspection ----------------------------------------------------
    @property
    def evaluations(self) -> int:
        return self._evaluations

    def snapshot(self) -> dict[str, Any]:
        return {
            "evaluations": self._evaluations,
            "public_key_hex": self.signer.public_key_hex,
            "whitelists": {silo: sorted(symbols) for silo, symbols in self.whitelists.items()},
            "daily_loss_stops": dict(self.daily_loss_stops),
            "realized_pnl": dict(self._realized_pnl),
            "trading_state": {silo: str(state) for silo, state in self._state.items()},
            "guard": self.guard.snapshot(),
            "latency_budget_ns": self.latency_budget_ns,
        }


# ---------------------------------------------------------------------------
# ADR-009 reduce-only / emergency flatten
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class ADR009Verdict:
    """Result of the ADR-009 bypass path."""

    dispatched: bool
    trigger: str
    silo: str
    symbol: str
    proposal_id: str
    trading_state: TradingState
    latency_ns: int
    cancelled_entries: int
    signed: SignedOrder | None
    reason: str

    @property
    def within_latency_budget(self) -> bool:
        return self.latency_ns <= ADR009_LATENCY_BUDGET_NS

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatched": self.dispatched,
            "trigger": self.trigger,
            "silo": self.silo,
            "symbol": self.symbol,
            "proposal_id": self.proposal_id,
            "trading_state": str(self.trading_state),
            "latency_ns": self.latency_ns,
            "cancelled_entries": self.cancelled_entries,
            "signed": self.signed.to_dict() if self.signed else None,
            "reason": self.reason,
        }


class ADR009ReduceOnlyFastPath:
    """Risk-reducing exits bypass every LLM and conformal queue (``sec_004``).

    ADR-009 exists because the moment you most need to exit is the moment you
    can least afford a gate that might abstain.  A reduce-only order or an
    emergency flatten therefore:

    1. flips the silo to ``REDUCING`` (or ``HALTED`` on a kill latch);
    2. cancels every open *entry* through :class:`SmartOMS`, which voids the
       matching outbox reservations (``NoOrphanedOrders``);
    3. signs and dispatches the exit in ``< 1.0 ms``.

    The path deliberately does **not** consult ``SplitConformal98Gate`` or
    ``CrossSiloCopulaShield``: demanding a positive worst-case edge before
    letting capital out of a burning position is the exact failure mode the ADR
    was written to kill.
    """

    __slots__ = ("signer", "guard", "oms", "ledger", "_latency_ns")

    def __init__(
        self,
        *,
        signer: OrderSigner,
        guard: SiloGuard | None = None,
        oms: "SmartOMS | None" = None,
        ledger: IBORLedger | None = None,
    ) -> None:
        self.signer = signer
        self.guard = guard
        self.oms = oms
        self.ledger = ledger
        self._latency_ns = 0

    def evaluate(
        self,
        proposal: UnsignedProposal,
        *,
        now_ns: int | None = None,
        triggered_by: str = "",
        emergency_flatten: bool = False,
        cancel_entries: bool = True,
        publish: bool = True,
    ) -> ADR009Verdict:
        started = time.perf_counter_ns()
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        silo = str(proposal.silo)

        trigger = str(triggered_by or "").upper()
        halted = bool(self.guard and self.guard.is_frozen(silo))
        is_reduce = bool(proposal.is_reduce_only) or emergency_flatten
        if not (is_reduce or halted or trigger in {"KILL_LATCH", "EMERGENCY_FLATTEN"}):
            self._latency_ns = time.perf_counter_ns() - started
            return ADR009Verdict(
                dispatched=False,
                trigger=trigger or "NONE",
                silo=silo,
                symbol=str(proposal.symbol),
                proposal_id=str(proposal.proposal_id),
                trading_state=TradingState.ACTIVE,
                latency_ns=self._latency_ns,
                cancelled_entries=0,
                signed=None,
                reason=(
                    "ADR-009 not engaged: the proposal is not reduce-only and no "
                    "kill latch or emergency flatten is active"
                ),
            )

        state = (
            TradingState.HALTED
            if (halted or trigger == "KILL_LATCH")
            else TradingState.REDUCING
        )

        cancelled = 0
        if cancel_entries and self.oms is not None:
            cancelled = self.oms.cancel_all_entries(
                silo=silo,
                now_ns=stamp,
                reason=f"ADR009:{trigger or 'REDUCE_ONLY'}",
                publish=publish,
            )

        signed = self.signer.signed_order(
            proposal,
            outbox_key=f"adr009:{proposal.proposal_id}",
            net_lb_bps=0.0,
            order_type=OrderType.MARKET_REDUCE_ONLY,
            now_ns=stamp,
            reduce_only=True,
        )
        event = ExecutionEvent(
            event_type="ADR009_EXIT_DISPATCHED",
            silo=silo,
            symbol=str(proposal.symbol),
            order_id=str(proposal.proposal_id),
            side=str(proposal.side),
            qty=float(proposal.qty),
            price=float(proposal.limit_price),
            state=str(state),
            reason=(
                f"ADR-009 {trigger or 'REDUCE_ONLY'}: bypassed conformal and "
                f"copula gates"
            ),
            timestamp_ns=stamp,
        )
        if self.oms is not None:
            self.oms.record_execution(event, publish=publish)

        self._latency_ns = time.perf_counter_ns() - started
        return ADR009Verdict(
            dispatched=True,
            trigger=trigger or ("REDUCE_ONLY" if is_reduce else "SILO_HALTED"),
            silo=silo,
            symbol=str(proposal.symbol),
            proposal_id=str(proposal.proposal_id),
            trading_state=state,
            latency_ns=self._latency_ns,
            cancelled_entries=cancelled,
            signed=signed,
            reason=(
                f"ADR-009 engaged: state={state}, {cancelled} entry order(s) "
                f"cancelled, risk-reducing exit signed without conformal gating"
            ),
        )

    @property
    def last_latency_ns(self) -> int:
        return self._latency_ns


# ---------------------------------------------------------------------------
# Smart OMS
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class ExecutionEvent:
    """One durable execution event on ``stream.ring0.execution-events``."""

    event_type: str
    silo: str
    symbol: str
    order_id: str
    side: str
    qty: float
    price: float
    state: str
    reason: str = ""
    timestamp_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "silo": self.silo,
            "symbol": self.symbol,
            "order_id": self.order_id,
            "side": self.side,
            "qty": self.qty,
            "price": self.price,
            "state": self.state,
            "reason": self.reason,
            "timestamp_ns": self.timestamp_ns,
        }


@dataclass(slots=True)
class MakerPegChaser:
    """3-second, 2-re-peg maker-only chaser for ``SpinalScalper`` orders.

    The order always rests on its own side of the book (buy at the bid, sell at
    the ask) so it can never cross and pay taker fees.  When top-of-book moves
    against the resting order the chaser re-pegs -- but only twice.  The third
    move, or the 3.0 s deadline, hard-cancels the remainder and **voids the
    outbox reservation**, which is what keeps ``NoOrphanedOrders`` true.
    """

    order_id: str
    silo: str
    symbol: str
    side: str
    qty: float
    outbox_key: str
    price: float
    created_ns: int
    timeout_ns: int = MAKER_PEG_TIMEOUT_NS
    max_repegs: int = MAKER_PEG_MAX_REPEGS
    repegs: int = 0
    state: str = "WORKING"
    peg_history: list[float] = field(default_factory=list)
    cancel_reason: str = ""

    @property
    def is_working(self) -> bool:
        return self.state == "WORKING"

    def target_price(self, bid: float, ask: float) -> float:
        return float(bid) if str(self.side).upper() == "BUY" else float(ask)

    def on_book(self, bid: float, ask: float, now_ns: int) -> str:
        """Advance the chaser one book update.  Returns the new state."""
        if not self.is_working:
            return self.state

        if int(now_ns) - int(self.created_ns) >= self.timeout_ns:
            self.state = "CANCELED"
            self.cancel_reason = "3.0s maker-peg hard cancel"
            return self.state

        target = self.target_price(bid, ask)
        if abs(target - self.price) < 1e-12:
            return self.state

        if self.repegs >= self.max_repegs:
            self.state = "CANCELED"
            self.cancel_reason = (
                f"re-peg ceiling reached ({self.repegs}/{self.max_repegs}); "
                f"hard-cancelling unfilled remainder"
            )
            return self.state

        self.repegs += 1
        self.price = target
        self.peg_history.append(target)
        return "REPEGGED"

    def mark_filled(self, price: float | None = None) -> str:
        if self.is_working:
            self.state = "FILLED"
            if price is not None:
                self.price = float(price)
        return self.state

    def mark_canceled(self, reason: str = "") -> str:
        if self.is_working:
            self.state = "CANCELED"
            self.cancel_reason = str(reason) or "operator cancel"
        return self.state

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "silo": self.silo,
            "symbol": self.symbol,
            "side": self.side,
            "qty": self.qty,
            "price": self.price,
            "outbox_key": self.outbox_key,
            "repegs": self.repegs,
            "max_repegs": self.max_repegs,
            "timeout_ns": self.timeout_ns,
            "state": self.state,
            "cancel_reason": self.cancel_reason,
            "peg_history": list(self.peg_history),
        }


@dataclass(slots=True, frozen=True)
class IcebergPlan:
    """Deterministic TWAP / Iceberg child-slice schedule."""

    parent_qty: float
    top_of_book_qty: float
    max_child_qty: float
    slices: tuple[float, ...]

    @property
    def slice_count(self) -> int:
        return len(self.slices)

    @property
    def max_slice(self) -> float:
        return max(self.slices) if self.slices else 0.0

    @property
    def book_pct(self) -> float:
        if self.top_of_book_qty <= 0:
            return 0.0
        return self.max_slice / self.top_of_book_qty

    @property
    def respects_book_cap(self) -> bool:
        return self.max_slice <= self.max_child_qty + 1e-9

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_qty": self.parent_qty,
            "top_of_book_qty": self.top_of_book_qty,
            "max_child_qty": self.max_child_qty,
            "slices": list(self.slices),
            "slice_count": self.slice_count,
            "max_slice": self.max_slice,
            "book_pct": self.book_pct,
            "respects_book_cap": self.respects_book_cap,
        }


class TwapIcebergSlicer:
    """Slice a parent order so no child exceeds 10% of top-of-book depth.

    ``sec_010`` is explicit: ``TWAP/Iceberg <= 10% of top book``.  Slicing above
    that is how a "passive" order becomes a market impact event.  The slicer
    therefore derives the child count from the cap rather than letting a caller
    pick a child size that violates it.
    """

    __slots__ = ("max_book_pct",)

    def __init__(self, max_book_pct: float = TWAP_MAX_BOOK_PCT) -> None:
        value = float(max_book_pct)
        if not 0.0 < value <= 1.0:
            raise ValueError("max_book_pct must be inside (0, 1]")
        self.max_book_pct = value

    def plan(
        self,
        parent_qty: float,
        top_of_book_qty: float,
        *,
        n_slices: int | None = None,
    ) -> IcebergPlan:
        parent = float(parent_qty)
        depth = float(top_of_book_qty)
        if parent <= 0.0:
            raise ValueError("parent_qty must be positive")
        if depth <= 0.0:
            raise ValueError("top_of_book_qty must be positive")

        max_child = depth * self.max_book_pct
        required = int(math.ceil(parent / max_child - 1e-12))
        count = required if n_slices is None else max(int(n_slices), required)
        child = parent / count
        slices = tuple(child for _ in range(count))
        return IcebergPlan(
            parent_qty=parent,
            top_of_book_qty=depth,
            max_child_qty=max_child,
            slices=slices,
        )


def _silo_key(silo: str) -> str:
    """Normalise a silo identifier for the drawdown watermark maps."""
    key = str(silo or "").strip().upper()
    if not key:
        raise ValueError("INVALID_SILO")
    return key


class DrawdownCircuitBreaker:
    """Per-silo and global equity drawdown trip for the Ring 0 gate.

    ``sec_010`` / ``sec_004``: a realised equity drawdown is a *hard* risk
    input, not a hint.  Once a silo (or the aggregate book) has given back
    ``max_drawdown_bps`` of its own peak equity -- ``500 bps`` by default --
    the breaker trips and :meth:`SmartOMS.validate_proposal` refuses every new
    order for that silo with ``DRAWDOWN_CIRCUIT_BREAKER_TRIPPED``.  This is the
    `sec_018` Law 4 abstention default applied to a losing book: the answer
    stays "no trade" until an operator resets it with a recorded reason.

    Peaks are per-silo watermarks in micro-units of equity.  ``drawdown_bps``
    is measured from that watermark, so a silo that recovers to a new high
    carries zero drawdown again.  A global trip covers the cross-silo case
    where no single silo has breached but the book as a whole has.

    ``reset`` re-bases every peak onto the current equity, so a reset can never
    re-trip on the same observation.  All mutation happens under one
    :class:`threading.RLock`; every public read is written by the same lock.
    """

    DEFAULT_MAX_DRAWDOWN_BPS: float = 500.0

    TRIP_REASON: str = "MAX_DRAWDOWN_BREACHED"

    __slots__ = (
        "_max_drawdown_bps",
        "_lock",
        "_peak",
        "_last",
        "_tripped_silos",
        "_tripped_at_ns",
        "_global_tripped",
        "_global_tripped_at_ns",
        "_reset_count",
    )

    def __init__(self, *, max_drawdown_bps: float = DEFAULT_MAX_DRAWDOWN_BPS) -> None:
        value = float(max_drawdown_bps)
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError("max_drawdown_bps must be a finite positive number")
        self._max_drawdown_bps = value
        self._lock = threading.RLock()
        self._peak: dict[str, int] = {}
        self._last: dict[str, int] = {}
        self._tripped_silos: set[str] = set()
        self._tripped_at_ns: dict[str, int] = {}
        self._global_tripped = False
        self._global_tripped_at_ns = 0
        self._reset_count = 0

    # -- reads ------------------------------------------------------------
    @property
    def max_drawdown_bps(self) -> float:
        return self._max_drawdown_bps

    @max_drawdown_bps.setter
    def max_drawdown_bps(self, value: float) -> None:
        """Live risk knob (``sec_016``): the limit is configuration, not a constant.

        A runtime settings change from the operator cockpit must reach the
        already-constructed breaker, otherwise ``POST /api/v2/settings`` would
        only move a number in the journal while the execution gate kept the
        value it was built with.
        """
        candidate = float(value)
        if not math.isfinite(candidate) or candidate <= 0.0:
            raise ValueError("max_drawdown_bps must be a finite positive number")
        with self._lock:
            self._max_drawdown_bps = candidate

    def drawdown_bps(self, silo: str) -> float:
        """Current drawdown of ``silo`` from its own peak equity watermark."""
        key = _silo_key(silo)
        with self._lock:
            return self._drawdown_locked(key)

    def global_drawdown_bps(self) -> float:
        """Drawdown of the summed peak equity versus the summed last equity."""
        with self._lock:
            return self._global_drawdown_locked()

    def tripped(self, silo: str | None = None) -> bool:
        """``True`` when ``silo`` -- or ``None``: any silo / the book -- is tripped.

        A global trip blocks every silo: a book-level breach must not be
        escapable by routing the next order through a silo whose own
        watermark is still intact.
        """
        key = None if silo is None else _silo_key(silo)
        with self._lock:
            return self._tripped_locked(key)

    def trip_reason(self, silo: str | None = None) -> str | None:
        """``MAX_DRAWDOWN_BREACHED`` while tripped, else ``None``."""
        key = None if silo is None else _silo_key(silo)
        with self._lock:
            return self.TRIP_REASON if self._tripped_locked(key) else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    # -- mutation ----------------------------------------------------------
    def record_equity(self, silo: str, equity_micros: int) -> dict[str, Any]:
        """Record one equity observation and evaluate the trip condition.

        ``equity_micros`` is an integer amount in micro-units.  Bools are
        rejected (``bool`` is an ``int`` subclass but never a valid balance),
        non-integers raise :class:`TypeError` and a negative balance raises
        :class:`ValueError` -- all with ``INVALID_EQUITY``.
        """
        key = _silo_key(silo)
        if isinstance(equity_micros, bool) or not isinstance(equity_micros, int):
            raise TypeError("INVALID_EQUITY")
        value = int(equity_micros)
        if value < 0:
            raise ValueError("INVALID_EQUITY")
        with self._lock:
            peak = self._peak.get(key, value)
            if value > peak:
                peak = value
            self._peak[key] = peak
            self._last[key] = value
            drawdown = self._drawdown_locked(key)
            if drawdown >= self._max_drawdown_bps:
                if key not in self._tripped_silos:
                    self._tripped_at_ns[key] = time.time_ns()
                self._tripped_silos.add(key)
            aggregate = self._global_drawdown_locked()
            if aggregate >= self._max_drawdown_bps:
                if not self._global_tripped:
                    self._global_tripped_at_ns = time.time_ns()
                self._global_tripped = True
            tripped = self._tripped_locked(key)
            return {
                "silo": key,
                "equity_micros": value,
                "peak_equity_micros": peak,
                "drawdown_bps": drawdown,
                "global_drawdown_bps": aggregate,
                "max_drawdown_bps": self._max_drawdown_bps,
                "tripped": tripped,
                "trip_reason": self.TRIP_REASON if tripped else None,
            }

    def reset(self, *, operator: str = "operator", reason: str = "") -> dict[str, Any]:
        """Clear every trip and re-base each peak onto the current equity."""
        label = str(operator or "").strip() or "operator"
        note = str(reason or "").strip()
        with self._lock:
            self._tripped_silos.clear()
            self._tripped_at_ns.clear()
            self._global_tripped = False
            self._global_tripped_at_ns = 0
            for key, last in self._last.items():
                self._peak[key] = last
            self._reset_count += 1
            return {
                "reset": True,
                "operator": label,
                "reason": note,
                "tripped_silos": [],
                "max_drawdown_bps": self._max_drawdown_bps,
                "snapshot": self._snapshot_locked(),
            }

    # -- internals (caller must hold the lock) -----------------------------
    def _drawdown_locked(self, key: str) -> float:
        peak = self._peak.get(key, 0)
        if peak <= 0:
            return 0.0
        last = self._last.get(key, peak)
        return max(0.0, round((peak - last) * 10_000 / peak, 6))

    def _global_drawdown_locked(self) -> float:
        peak = sum(self._peak.values())
        if peak <= 0:
            return 0.0
        last = sum(self._last.values())
        return max(0.0, round((peak - last) * 10_000 / peak, 6))

    def _tripped_locked(self, key: str | None) -> bool:
        if key is None:
            return bool(self._global_tripped or self._tripped_silos)
        return bool(self._global_tripped or key in self._tripped_silos)

    def _snapshot_locked(self) -> dict[str, Any]:
        silos: dict[str, dict[str, Any]] = {}
        for key in sorted(set(self._peak) | set(self._last)):
            silos[key] = {
                "peak_equity_micros": int(self._peak.get(key, 0)),
                "last_equity_micros": int(self._last.get(key, 0)),
                "drawdown_bps": self._drawdown_locked(key),
                "tripped": self._tripped_locked(key),
            }
        tripped = self._tripped_locked(None)
        return {
            "max_drawdown_bps": self._max_drawdown_bps,
            "global_drawdown_bps": self._global_drawdown_locked(),
            "tripped": tripped,
            "tripped_silos": sorted(self._tripped_silos),
            "trip_reason": self.TRIP_REASON if tripped else None,
            "reset_count": int(self._reset_count),
            "silos": silos,
        }


class SmartOMS:
    """Maker-peg + TWAP/Iceberg execution with outbox-backed cancellation.

    Every terminal transition resolves the matching outbox reservation:

    * ``FILLED``   -> ``outbox.commit`` (post the pending transfer)
    * ``CANCELED`` -> ``outbox.void``   (roll the pending transfer back)

    Because cancellation is the *only* way an order leaves the working set
    without a fill, ``NoOrphanedOrders`` holds by construction (``sec_012``).

    :meth:`validate_proposal` is the single pre-trade gate: instrument
    contract, exchange circuit band, initial-margin sufficiency and the
    per-silo/global :class:`DrawdownCircuitBreaker`.
    """

    def __init__(
        self,
        outbox: CrashAtomicOutbox,
        *,
        bus: Any = None,
        guard: SiloGuard | None = None,
        ledger: IBORLedger | None = None,
        ratchet: InSiloProfitRatchet | None = None,
        slicer: TwapIcebergSlicer | None = None,
        instruments: InstrumentRegistry | None = None,
        strict_instruments: bool = False,
        drawdown: DrawdownCircuitBreaker | None = None,
        margin_provider: Callable[[str], int | None] | None = None,
        kill_latch: Any = None,
        spot_provider: Callable[..., float | None] | None = None,
        live_silos_provider: Any = None,
    ) -> None:
        self.outbox = outbox
        self.bus = bus
        self.guard = guard if guard is not None else SiloGuard()
        self.ledger = ledger if ledger is not None else outbox.ledger
        self.ratchet = ratchet if ratchet is not None else InSiloProfitRatchet(self.ledger)
        self.slicer = slicer if slicer is not None else TwapIcebergSlicer()
        self.instruments = (
            instruments if instruments is not None else default_instrument_registry
        )
        self.strict_instruments = bool(strict_instruments)
        if margin_provider is not None and not callable(margin_provider):
            raise TypeError("margin_provider must be callable")
        self.drawdown = drawdown if drawdown is not None else DrawdownCircuitBreaker()
        self.margin_provider = margin_provider
        #: V2.8 Pass 1: the Tier-0 global kill latch.  Ring 0 accepted halted
        #: execution paths before this: ``submit_maker_peg``/``submit_twap``
        #: never consulted it, so a tripped kill switch only stopped the
        #: gateway while a direct Ring 0 caller could still stage an order.
        self.kill_latch = kill_latch
        #: ``P0-9``: the exchange circuit band must be anchored on the **live**
        #: spot, not on the modelled reference close.  ``spot_provider`` is
        #: wired by the composition root to ``LiveBarAggregator.spot``; a live
        #: silo whose aggregator has no tick fails closed instead of validating a
        #: price against a stale constant.
        if spot_provider is not None and not callable(spot_provider):
            raise TypeError("spot_provider must be callable")
        self.spot_provider = spot_provider
        self.live_silos_provider = live_silos_provider
        self._lock = threading.RLock()
        self._chasers: dict[str, MakerPegChaser] = {}
        self._events: list[ExecutionEvent] = []
        self._cards: list[PlainEnglishCockpitCard] = []
        # V1.9 (E4): the strict order lifecycle FSM, with ExecID de-duplication
        # and the venue-authoritative LeavesQty.
        self.lifecycle = OrderLifecycleTracker()

    # -- interlocks -------------------------------------------------------
    def _check_interlocks(self, silo: str) -> None:
        """Fail closed on the global halt latch and the per-silo freeze.

        Both raise ``ValueError("<CODE>")`` so the Ring 3 gateway can render the
        exact code (``409``) instead of a generic 422.
        """
        latch = self.kill_latch
        if latch is not None:
            halted = latch.is_halted
            if callable(halted):
                halted = halted()
            if bool(halted):
                raise ValueError("GLOBAL_HALTED")
        if self.guard.is_frozen(str(silo)):
            raise ValueError("SILO_FROZEN")

    # -- contract enforcement ---------------------------------------------
    def validate_proposal(self, proposal: Any) -> InstrumentCheck:
        """Enforce the Ring 0 pre-trade contract, band, margin and drawdown.

        The original lot size / tick grid / exchange freeze quantity contract
        is unchanged: a known instrument is validated strictly, an off-lot
        quantity, a quantity above the freeze limit or (with
        ``strict_instruments``) an off-tick price raises :class:`ValueError`,
        which the gateway maps to ``422``.  An instrument outside the
        canonical registry is reported as ``SPEC_MISSING`` and, unless
        ``strict_instruments`` is set, allowed through so the paper tape can
        still exercise the ratchet sweep assets (``VOO``, ``RELIANCE.NS``)
        that are not order-entry instruments.

        After that contract resolves, three risk gates run in this order and
        each raises ``ValueError("<CODE>")`` so the gateway can render the
        exact code:

        1. ``CIRCUIT_LIMIT_BREACHED`` -- the limit price sits outside the
           exchange circuit band ``reference_price(spec) +/-
           circuit_limit_pct%``.  Skipped when the venue publishes no band
           (``circuit_limit_pct == 0``, i.e. perpetuals / FX).  A price
           exactly *on* the band is accepted.
        2. ``INSUFFICIENT_MARGIN`` -- the initial margin implied by the
           validated notional exceeds the margin the silo reports as free.
           Skipped when no ``margin_provider`` was supplied or it answers
           ``None`` (unknown, not zero).
        3. ``DRAWDOWN_CIRCUIT_BREAKER_TRIPPED`` -- the silo, or the book as a
           whole, has breached its peak-equity drawdown limit.

        The circuit band and the margin gate need a resolved contract spec;
        the drawdown breaker does not, so it is also enforced on the
        ``SPEC_MISSING`` pass-through path -- an unlisted symbol must not be a
        way around a tripped breaker.
        """
        try:
            spec = self.instruments.get(str(proposal.silo), str(proposal.symbol))
        except KeyError:
            if self.strict_instruments:
                raise ValueError(
                    f"unknown instrument {proposal.silo}/{proposal.symbol}"
                ) from None
            self._enforce_drawdown(proposal)
            return InstrumentCheck(
                ok=True,
                reason="SPEC_MISSING",
                symbol=str(proposal.symbol).upper(),
                silo=str(proposal.silo).upper(),
                quantity=float(proposal.qty),
                price=float(proposal.limit_price),
                adjusted_price=float(proposal.limit_price),
                price_changed=False,
                lot_multiple=0.0,
                ticks=0,
                notional_micros=0,
            )
        check = self.instruments.validate_order(
            str(proposal.silo),
            str(proposal.symbol),
            float(proposal.qty),
            float(proposal.limit_price),
            round_price=not self.strict_instruments,
        )
        if not check.ok:
            raise ValueError(check.reason)
        effective_price = (
            float(check.adjusted_price)
            if check.price_changed
            else float(proposal.limit_price)
        )
        self._enforce_circuit_band(spec, effective_price)
        self._enforce_margin(proposal, spec, check)
        self._enforce_drawdown(proposal)
        # ``F6``: ``UnsignedProposal`` is a frozen input commitment.  Snapping
        # the tick grid must never be written back through ``object.__setattr__``
        # -- ``SovereignPreTradeFirewall.evaluate`` hashes the proposal before
        # the gates and refuses to sign if that digest moved, so a mutation here
        # turned every off-tick order into ``INPUT_MUTATED_BEFORE_SIGNING``.
        # The snapped price travels in ``InstrumentCheck.adjusted_price`` and
        # every caller that wants it (the paper gateway, the reservation) reads
        # it from there.
        return check

    def _silo_is_live(self, silo: str) -> bool:
        provider = self.live_silos_provider
        if provider is None:
            return False
        try:
            raw = provider() if callable(provider) else provider
        except Exception:  # pragma: no cover - fail closed
            return True
        items = raw.items() if isinstance(raw, Mapping) else raw
        token = str(silo or "").strip().upper()
        for item in items or ():
            if isinstance(item, Mapping):
                name = item.get("silo") or item.get("silo_id") or ""
            else:
                name = getattr(item, "silo_id", item)
            if str(name or "").strip().upper() == token:
                return True
        return False

    def _live_spot(self, silo: str, symbol: str) -> float | None:
        """Real spot from the injected provider, or ``None`` when unavailable."""

        provider = self.spot_provider
        if provider is None:
            return None
        try:
            answer = provider(silo, symbol)
        except TypeError:
            try:
                answer = provider(silo=silo, symbol=symbol)  # type: ignore[call-arg]
            except Exception:  # pragma: no cover - provider is advisory
                return None
        except Exception:  # pragma: no cover - provider is advisory
            return None
        value: Any = answer
        if isinstance(answer, Mapping):
            micros = answer.get("price_micros")
            if micros is not None:
                try:
                    candidate = float(micros) / 1_000_000.0
                except (TypeError, ValueError):  # pragma: no cover - defensive
                    return None
            else:
                value = answer.get("price")
                candidate = None
                try:
                    candidate = float(value) if value is not None else None
                except (TypeError, ValueError):  # pragma: no cover - defensive
                    return None
            if candidate is None:
                return None
            return candidate if math.isfinite(candidate) and candidate > 0.0 else None
        if isinstance(answer, (int, float)) and not isinstance(answer, bool):
            candidate = float(answer)
            return candidate if math.isfinite(candidate) and candidate > 0.0 else None
        return None

    def _enforce_circuit_band(self, spec: Any, price: float) -> None:
        """Reject a limit price outside the exchange circuit band.

        The anchor is the live spot when the provider has one.  On a LIVE silo a
        missing spot is a hard failure (``LIVE_REFERENCE_PRICE_UNAVAILABLE``): a
        band computed from ``_REFERENCE_PRICES`` would happily approve an order at
        yesterday's price and hand the venue a rejected -- or worse, a filled at a
        shock price -- order.
        """
        band_pct = float(getattr(spec, "circuit_limit_pct", 0.0) or 0.0)
        if band_pct <= 0.0:
            return
        silo = str(getattr(spec, "silo", "") or "")
        symbol = str(getattr(spec, "symbol", "") or "")
        live_spot = self._live_spot(silo, symbol) if self.spot_provider is not None else None
        if live_spot is None and self._silo_is_live(silo):
            raise ValueError("LIVE_REFERENCE_PRICE_UNAVAILABLE")
        # Lazy import: ``core.market_features_store`` imports the registry and
        # must not be pulled in at module import time (cycle + cold-start cost).
        from core.market_features_store import reference_price

        spot = float(live_spot) if live_spot is not None else float(reference_price(spec))
        if not math.isfinite(spot) or spot <= 0.0:
            return
        if not math.isfinite(price):
            raise ValueError("CIRCUIT_LIMIT_BREACHED")
        band = spot * band_pct / 100.0
        tolerance = max(abs(spot), 1.0) * 1e-12
        if price > spot + band + tolerance or price < spot - band - tolerance:
            raise ValueError("CIRCUIT_LIMIT_BREACHED")

    def _enforce_margin(
        self, proposal: Any, spec: Any, check: InstrumentCheck
    ) -> None:
        """Reject an order whose initial margin exceeds the free margin."""
        provider = self.margin_provider
        if provider is None:
            return
        free = provider(str(proposal.silo))
        if free is None:
            return
        required_micros = (
            int(check.notional_micros)
            * int(round(float(spec.margin_initial_pct) * 100))
        ) // 10_000
        if required_micros > int(free):
            raise ValueError("INSUFFICIENT_MARGIN")

    def _enforce_drawdown(self, proposal: Any) -> None:
        """Reject every order for a tripped silo (or tripped book)."""
        if self.drawdown.tripped(str(proposal.silo)):
            raise ValueError("DRAWDOWN_CIRCUIT_BREAKER_TRIPPED")

    # -- submission -------------------------------------------------------
    def _accept_lifecycle(self, order_id: str, *, reason: str) -> None:
        """Advance a freshly tracked order ``NEW -> PENDING_NEW -> ACCEPTED``.

        Every terminal edge in ``ORDER_TRANSITIONS`` that matters to execution
        (``FILLED``, ``PENDING_CANCEL``) hangs off ``ACCEPTED``.  Each hop is
        guarded because a caller may already have moved the order on (a venue
        ack can race the post), and an idempotent accept is not an error.
        """
        for state in (OrderState.PENDING_NEW, OrderState.ACCEPTED):
            try:
                self.lifecycle.transition(order_id, state, reason=reason)
            except (KeyError, OrderLifecycleViolation):  # pragma: no cover - defensive
                continue

    def submit_maker_peg(
        self,
        proposal: UnsignedProposal,
        reservation: Reservation,
        book: tuple[float, float],
        *,
        now_ns: int | None = None,
    ) -> MakerPegChaser:
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        bid, ask = float(book[0]), float(book[1])
        with self._lock:
            self._check_interlocks(str(proposal.silo))
            self.validate_proposal(proposal)
            chaser = MakerPegChaser(
                order_id=str(proposal.proposal_id),
                silo=str(proposal.silo),
                symbol=str(proposal.symbol),
                side=str(proposal.side),
                qty=float(proposal.qty),
                outbox_key=reservation.outbox_idempotency_key,
                price=(bid if str(proposal.side).upper() == "BUY" else ask),
                created_ns=stamp,
            )
            self._chasers[chaser.order_id] = chaser
            self.lifecycle.track(chaser.order_id, float(chaser.qty))
            # ``E4``: a tracked order starts at ``NEW``, and ``NEW`` has no edge
            # to ``FILLED`` or ``CANCELED``.  Accept the peg here so the FSM can
            # actually terminate: without this the order was stranded at ``NEW``
            # and ``on_fill``/``cancel`` silently failed every transition.
            self._accept_lifecycle(chaser.order_id, reason="maker peg posted")
            self.publish_execution(
                ExecutionEvent(
                    event_type="MAKER_PEG_POSTED",
                    silo=chaser.silo,
                    symbol=chaser.symbol,
                    order_id=chaser.order_id,
                    side=chaser.side,
                    qty=chaser.qty,
                    price=chaser.price,
                    state="WORKING",
                    reason="post-only maker peg at best bid/ask",
                    timestamp_ns=stamp,
                )
            )
            return chaser

    def submit_twap(
        self,
        proposal: UnsignedProposal,
        top_of_book_qty: float,
        *,
        now_ns: int | None = None,
    ) -> IcebergPlan:
        plan = self.slicer.plan(float(proposal.qty), top_of_book_qty)
        with self._lock:
            self._check_interlocks(str(proposal.silo))
            self.validate_proposal(proposal)
            self.publish_execution(
                ExecutionEvent(
                    event_type="TWAP_PLANNED",
                    silo=str(proposal.silo),
                    symbol=str(proposal.symbol),
                    order_id=str(proposal.proposal_id),
                    side=str(proposal.side),
                    qty=plan.parent_qty,
                    price=float(proposal.limit_price),
                    state="PLANNED",
                    reason=(
                        f"{plan.slice_count} child slice(s), max {plan.book_pct * 100:.1f}% "
                        f"of top-of-book depth"
                    ),
                    timestamp_ns=int(now_ns if now_ns is not None else time.time_ns()),
                )
            )
        return plan

    # -- book updates -----------------------------------------------------
    def on_book(
        self,
        order_id: str,
        bid: float,
        ask: float,
        *,
        now_ns: int | None = None,
    ) -> str:
        chaser = self._chasers.get(str(order_id))
        if chaser is None:
            return "UNKNOWN"
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        with self._lock:
            previous = chaser.state
            state = chaser.on_book(bid, ask, now_ns=stamp)
            if state == "REPEGGED":
                self.publish_execution(
                    ExecutionEvent(
                        event_type="MAKER_PEG_REPEG",
                        silo=chaser.silo,
                        symbol=chaser.symbol,
                        order_id=chaser.order_id,
                        side=chaser.side,
                        qty=chaser.qty,
                        price=chaser.price,
                        state="WORKING",
                        reason=f"re-peg {chaser.repegs}/{chaser.max_repegs}",
                        timestamp_ns=stamp,
                    )
                )
            elif state == "CANCELED" and previous != "CANCELED":
                self._resolve_cancel(chaser, reason=chaser.cancel_reason, now_ns=stamp)
            return state

    def sweep_deadlines(self, *, now_ns: int | None = None) -> list[str]:
        """Hard-cancel every chaser whose 3.0 s deadline has elapsed."""
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        cancelled: list[str] = []
        with self._lock:
            for chaser in list(self._chasers.values()):
                if not chaser.is_working:
                    continue
                if stamp - chaser.created_ns >= chaser.timeout_ns:
                    chaser.mark_canceled("3.0s maker-peg hard cancel")
                    self._resolve_cancel(chaser, reason=chaser.cancel_reason, now_ns=stamp)
                    cancelled.append(chaser.order_id)
        return cancelled

    # -- resolution -------------------------------------------------------
    def on_fill(
        self,
        order_id: str,
        *,
        price: float | None = None,
        realized_net_micros: int | None = None,
        now_ns: int | None = None,
    ) -> Reservation:
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        with self._lock:
            chaser = self._chasers.get(str(order_id))
            if chaser is None:
                raise KeyError(f"unknown order {order_id!r}")
            chaser.mark_filled(price)
            # E4: ExecID de-duplication and the venue-authoritative LeavesQty.
            try:
                self.lifecycle.apply_exec(
                    str(order_id),
                    exec_id=f"fill:{chaser.order_id}:{chaser.qty}",
                    last_qty=float(chaser.qty),
                    leaves_qty=0.0,
                )
            except KeyError:  # pragma: no cover - defensive
                pass
            reservation = self.outbox.commit(
                chaser.outbox_key,
                broker_order_id=chaser.order_id,
                now_ns=stamp,
                realized_net_micros=realized_net_micros,
                ratchet=self.ratchet,
            )
            # V2.8 Pass 1: a fill must move the durable position, otherwise the
            # book shows cash leaving the silo with nothing arriving, and the
            # cockpit's ``positions`` block stays empty forever.
            fill_price = chaser.price if price is None else float(price)
            self.ledger.accumulate_position(
                chaser.silo,
                chaser.symbol,
                side=chaser.side,
                filled_qty_micros=to_micros(chaser.qty),
                fill_price_micros=to_micros(fill_price),
                now_ns=stamp,
            )
            self.publish_execution(
                ExecutionEvent(
                    event_type="ORDER_FILLED",
                    silo=chaser.silo,
                    symbol=chaser.symbol,
                    order_id=chaser.order_id,
                    side=chaser.side,
                    qty=chaser.qty,
                    price=chaser.price,
                    state="FILLED",
                    reason=(
                        "outbox reservation posted"
                        + (
                            f"; in-silo ratchet swept {realized_net_micros} micros"
                            if realized_net_micros
                            else ""
                        )
                    ),
                    timestamp_ns=stamp,
                )
            )
            return reservation

    def on_ack(self, ack: BrokerAck) -> Reservation | None:
        """Route a broker ack through the idempotent outbox inbox."""
        result = self.outbox.handle_ack(ack)
        state = str(getattr(ack, "state", "")).upper()
        for chaser in list(self._chasers.values()):
            if chaser.outbox_key == str(ack.outbox_idempotency_key):
                try:
                    if state == "FILLED":
                        self.lifecycle.apply_exec(
                            chaser.order_id,
                            exec_id=f"ack:{ack.broker_order_id}",
                            last_qty=float(chaser.qty),
                            leaves_qty=0.0,
                        )
                    elif state == "PARTIALLY_FILLED":
                        self.lifecycle.apply_exec(
                            chaser.order_id,
                            exec_id=f"ack:{ack.broker_order_id}:{ack.filled_qty_micros}",
                            last_qty=float(ack.filled_qty_micros) / 1_000_000.0,
                            leaves_qty=max(
                                0.0,
                                float(chaser.qty)
                                - float(ack.filled_qty_micros) / 1_000_000.0,
                            ),
                        )
                    elif state == "CANCELED":
                        self.lifecycle.transition(chaser.order_id, OrderState.CANCELED, reason="venue canceled")
                    elif state == "REJECTED":
                        self.lifecycle.transition(chaser.order_id, OrderState.REJECTED, reason="venue rejected")
                    elif state == "WORKING":
                        self.lifecycle.transition(chaser.order_id, OrderState.ACCEPTED, reason="venue working")
                except (KeyError, OrderLifecycleViolation):
                    pass
                break
        return result.reservation

    def cancel(
        self, order_id: str, *, reason: str = "operator cancel", now_ns: int | None = None
    ) -> Reservation:
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        chaser = self._chasers.get(str(order_id))
        if chaser is None:
            raise KeyError(f"unknown order {order_id!r}")
        try:
            self.lifecycle.transition(str(order_id), OrderState.PENDING_CANCEL, reason=reason)
        except (KeyError, OrderLifecycleViolation):
            pass
        chaser.mark_canceled(reason)
        reservation = self._resolve_cancel(chaser, reason=reason, now_ns=stamp)
        try:
            self.lifecycle.transition(str(order_id), OrderState.CANCELED, reason=reason)
        except (KeyError, OrderLifecycleViolation):
            pass
        return reservation

    def cancel_all_entries(
        self,
        *,
        silo: str | None = None,
        now_ns: int | None = None,
        reason: str = "cancel all",
        publish: bool = True,
        extra_outbox_keys: Iterable[str] = (),
        persist: bool = True,
    ) -> int:
        """Cancel every working *entry* order, voiding each reservation.

        ``publish=False`` keeps the in-memory ``ExecutionEvent`` but defers the
        Tier-1 bus write.  ``extra_outbox_keys`` lets the kill switch fold
        unrelated pending reservations into the same atomic void batch.
        """
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        targets = [
            chaser
            for chaser in list(self._chasers.values())
            if chaser.is_working
            and (silo is None or chaser.silo == str(silo))
        ]
        keys: list[str] = [chaser.outbox_key for chaser in targets]
        seen = set(keys)
        for key in extra_outbox_keys:
            token = str(key)
            if token not in seen:
                seen.add(token)
                keys.append(token)
        if not keys:
            return 0
        self.outbox.void_many(keys, reason=reason, now_ns=stamp, persist=persist)
        event_reason = f"{reason}; pending outbox reservation voided"
        for chaser in targets:
            chaser.mark_canceled(reason)
            event = ExecutionEvent(
                event_type="ORDER_CANCELED",
                silo=chaser.silo,
                symbol=chaser.symbol,
                order_id=chaser.order_id,
                side=chaser.side,
                qty=chaser.qty,
                price=chaser.price,
                state="CANCELED",
                reason=event_reason,
                timestamp_ns=stamp,
            )
            self._events.append(event)
            if publish:
                self._publish_event(event)
        return len(targets)

    def _resolve_cancel(
        self,
        chaser: MakerPegChaser,
        *,
        reason: str,
        now_ns: int,
        publish: bool = True,
    ) -> Reservation:
        reservation = self.outbox.void(
            chaser.outbox_key, reason=reason, now_ns=now_ns
        )
        event = ExecutionEvent(
            event_type="ORDER_CANCELED",
            silo=chaser.silo,
            symbol=chaser.symbol,
            order_id=chaser.order_id,
            side=chaser.side,
            qty=chaser.qty,
            price=chaser.price,
            state="CANCELED",
            reason=f"{reason}; pending outbox reservation voided",
            timestamp_ns=now_ns,
        )
        self._events.append(event)
        if publish:
            self._publish_event(event)
        return reservation

    # -- publication ------------------------------------------------------
    def publish_execution(self, event: ExecutionEvent) -> None:
        self.record_execution(event, publish=True)

    def record_execution(self, event: ExecutionEvent, *, publish: bool = True) -> None:
        """Append the audit event; optionally defer the Tier-1 bus write."""
        self._events.append(event)
        if publish:
            self._publish_event(event)

    def _publish_event(self, event: ExecutionEvent) -> None:
        if self.bus is None:
            return
        self.bus.publish_idempotent(
            STREAM_RING0_EXECUTION,
            event.to_dict(),
            idempotency_key=(
                f"exec:{event.event_type}:{event.order_id}:{event.timestamp_ns}"
            ),
        )

    def publish_card(self, card: PlainEnglishCockpitCard) -> None:
        self._cards.append(card)
        if self.bus is None:
            return
        self.bus.publish_idempotent(
            STREAM_RING3_COCKPIT,
            card.to_dict(),
            idempotency_key=(
                f"card:{card.silo}:{card.symbol}:{card.timestamp_ns}"
            ),
        )

    # -- reads ------------------------------------------------------------
    def order(self, order_id: str) -> MakerPegChaser | None:
        return self._chasers.get(str(order_id))

    def open_orders(self, silo: str | None = None) -> list[MakerPegChaser]:
        return [
            chaser
            for chaser in self._chasers.values()
            if chaser.is_working and (silo is None or chaser.silo == str(silo))
        ]

    @property
    def events(self) -> tuple[ExecutionEvent, ...]:
        return tuple(self._events)

    @property
    def cards(self) -> tuple[PlainEnglishCockpitCard, ...]:
        return tuple(self._cards)

    # -- V1.9 (B5/B6/E4): freeze slicing and hedge-leg exit ordering -------
    def _instrument_spec(self, symbol: str) -> Any:
        """Resolve a bare ``symbol`` through the registry's 1-argument surface.

        ``freeze_slices`` only ever names a symbol (there is no silo in the
        signature), so the registry's ``(silo, symbol)`` ``get`` can never
        answer.  ``resolve``/``find`` are the single-symbol lookups, and the
        two-argument ``get`` is kept as a last resort for stubs that only
        implement it.  An unknown symbol returns ``None`` -- never raises --
        because ``freeze_slices`` documents an unsliced fallback for it.
        """
        registry = self.instruments
        token = str(symbol or "").strip().upper()
        if not token:
            return None
        for name in ("resolve", "find"):
            getter = getattr(registry, name, None)
            if not callable(getter):
                continue
            try:
                spec = getter(token)
            except Exception:  # noqa: BLE001 - an unresolved symbol is not fatal
                spec = None
            if spec is not None:
                return spec
        getter = getattr(registry, "get", None)
        if callable(getter):
            # A registry that only exposes the two-argument lookup: an empty
            # silo token still hits the unique cross-silo symbol fallback.
            for silo in ("", None):
                try:
                    spec = getter(silo, token)
                except Exception:  # noqa: BLE001 - KeyError / TypeError / stub
                    continue
                if spec is not None:
                    return spec
        return None

    def freeze_slices(self, symbol: str, qty: float) -> tuple[float, ...]:
        """Split an F&O order above ``instrument.freeze_quantity`` (``B5``).

        Every child is at or below the exchange freeze quantity and snapped to
        the lot grid, so a single parent intent becomes a compliant child set
        under one parent idempotency key.
        """
        total = float(qty)
        if total <= 0.0:
            raise ValueError("qty must be positive")
        spec = self._instrument_spec(symbol)
        if spec is None:
            return (total,)
        freeze = int(getattr(spec, "freeze_quantity", 0) or 0)
        lot = max(1, int(getattr(spec, "lot_size", 1) or 1))
        if freeze <= 0 or total <= freeze:
            return (total,)
        child_cap = max(lot, (freeze // lot) * lot)
        children: list[float] = []
        remaining = total
        while remaining > 0.0:
            take = min(float(child_cap), remaining)
            if remaining - take < lot and remaining - take > 0.0:
                take = remaining
            children.append(round(take, 8))
            remaining = round(remaining - take, 8)
        return tuple(children)

    def submit_frozen_order(
        self,
        proposal: UnsignedProposal,
        *,
        book: tuple[float, float],
        now_ns: int | None = None,
        cost_floor: Any = None,
    ) -> dict[str, Any]:
        """Submit a freeze-compliant child set under one parent key."""
        stamp = int(now_ns if now_ns is not None else time.time_ns())
        # A frozen silo or a tripped global latch must be rejected *before* the
        # first child reserves capital: the slices are separate outbox holds and
        # a half-submitted child set is exactly what the freeze exists to stop.
        self._check_interlocks(str(proposal.silo))
        slices = self.freeze_slices(str(proposal.symbol), float(proposal.qty))
        parent_key = hashlib.sha256(
            f"{proposal.proposal_id}:{proposal.symbol}:{proposal.qty}:{stamp}".encode("utf-8")
        ).hexdigest()
        children: list[dict[str, Any]] = []
        for index, child_qty in enumerate(slices):
            child = replace(
                proposal,
                proposal_id=f"{proposal.proposal_id}-c{index}",
                qty=float(child_qty),
            )
            reservation = self.outbox.reserve(child, now_ns=stamp, cost_floor=cost_floor)
            # ``submit_maker_peg`` tracks and accepts the child; re-tracking it
            # here would be a no-op but the PENDING_NEW edge would be illegal.
            chaser = self.submit_maker_peg(child, reservation, book, now_ns=stamp)
            children.append(
                {
                    "child_id": chaser.order_id,
                    "qty": float(chaser.qty),
                    "outbox_key": reservation.outbox_idempotency_key,
                }
            )
        return {
            "parent_idempotency_key": parent_key,
            "parent_proposal_id": str(proposal.proposal_id),
            "freeze_quantity": int(
                getattr(self._instrument_spec(str(proposal.symbol)), "freeze_quantity", 0) or 0
            ),
            "slices": list(slices),
            "children": children,
        }

    @staticmethod
    def _leg_field(leg: Any, name: str, default: Any = None) -> Any:
        if isinstance(leg, Mapping):
            return leg.get(name, default)
        return getattr(leg, name, default)

    def exit_leg_group(
        self,
        legs: Any,
        *,
        requested_order: Any = None,
    ) -> tuple[dict[str, Any], ...]:
        """``B6``: close the high-margin/short leg first, the hedge leg last.

        Reversing the exit (hedge first, naked short last) is exactly how a
        defined-risk structure becomes undefined-risk mid-exit, so it raises
        ``HEDGE_EXIT_ORDERING_VIOLATION`` instead of being "fixed" silently.
        """
        normalized: list[dict[str, Any]] = []
        for leg in legs:
            normalized.append(
                {
                    "leg_id": str(self._leg_field(leg, "leg_id", self._leg_field(leg, "id", ""))),
                    "side": str(self._leg_field(leg, "side", "BUY")).upper(),
                    "margin_pct": float(self._leg_field(leg, "margin_pct", 0.0) or 0.0),
                    "is_hedge": bool(self._leg_field(leg, "is_hedge", False)),
                }
            )
        if not normalized:
            raise ValueError("legs must contain at least one leg")
        desired = sorted(
            normalized,
            key=lambda leg: (1 if leg["is_hedge"] else 0, -leg["margin_pct"], leg["leg_id"]),
        )
        if requested_order is not None:
            requested = [str(item) for item in requested_order]
            hedge_positions = [
                index
                for index, leg_id in enumerate(requested)
                if any(leg["leg_id"] == leg_id and leg["is_hedge"] for leg in normalized)
            ]
            non_hedge_positions = [
                index
                for index, leg_id in enumerate(requested)
                if any(leg["leg_id"] == leg_id and not leg["is_hedge"] for leg in normalized)
            ]
            if hedge_positions and non_hedge_positions and min(hedge_positions) < max(
                non_hedge_positions
            ):
                raise HedgeExitOrderingViolation(
                    "HEDGE_EXIT_ORDERING_VIOLATION: the protective hedge leg must "
                    "be closed last, after the high-margin/short legs"
                )
        return tuple(desired)

    def drawdown_snapshot(self) -> dict[str, Any]:
        """Read-only drawdown / circuit-breaker state for the cockpit."""
        return self.drawdown.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return {
            "orders": len(self._chasers),
            "working": len(self.open_orders()),
            "events": len(self._events),
            "cards": len(self._cards),
            "drawdown": self.drawdown.snapshot(),
            "repegs": {
                order_id: chaser.repegs
                for order_id, chaser in self._chasers.items()
                if chaser.repegs
            },
        }

    def reset_to_clean_slate(self) -> dict[str, Any]:
        """Cancel every working peg, forget all order history (V1.1) and re-arm
        the drawdown breaker so a factory reset cannot re-trip immediately.

        The ``E4`` lifecycle tracker is cleared too: a reset that left every
        prior order sitting at ``ACCEPTED`` in memory would keep reporting
        working orders the chaser map no longer holds, and the next workspace
        would inherit the previous one's order ids.
        """
        cleared = len(self._chasers)
        events = len(self._events)
        lifecycles = self.lifecycle.clear()
        self._chasers.clear()
        self._events.clear()
        self._cards.clear()
        drawdown = self.drawdown.reset(
            operator="reset_to_clean_slate", reason="workspace factory reset"
        )
        return {
            "orders_cleared": cleared,
            "events_cleared": events,
            "lifecycles_cleared": lifecycles,
            "drawdown": drawdown,
        }

# ---------------------------------------------------------------------------
# V1.9 -- strict order lifecycle FSM (E4)
# ---------------------------------------------------------------------------

class OrderLifecycleViolation(Exception):
    """``ORDER_FSM_VIOLATION`` -- an illegal lifecycle edge was requested."""

    code = "ORDER_FSM_VIOLATION"


class HedgeExitOrderingViolation(Exception):
    """``422 HEDGE_EXIT_ORDERING_VIOLATION`` -- hedge leg closed too early."""

    code = "HEDGE_EXIT_ORDERING_VIOLATION"


class OrderState(StrEnum):
    NEW = "NEW"
    PENDING_NEW = "PENDING_NEW"
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    PENDING_CANCEL = "PENDING_CANCEL"
    PENDING_REPLACE = "PENDING_REPLACE"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"


#: Strict allowlist.  Anything not listed is refused rather than "coerced".
ORDER_TRANSITIONS: Mapping[OrderState, frozenset[OrderState]] = {
    OrderState.NEW: frozenset({OrderState.PENDING_NEW, OrderState.REJECTED}),
    OrderState.PENDING_NEW: frozenset(
        {OrderState.ACCEPTED, OrderState.REJECTED, OrderState.PENDING_CANCEL}
    ),
    OrderState.ACCEPTED: frozenset(
        {
            OrderState.PARTIALLY_FILLED,
            OrderState.PENDING_CANCEL,
            OrderState.PENDING_REPLACE,
            OrderState.FILLED,
            OrderState.REJECTED,
        }
    ),
    OrderState.PARTIALLY_FILLED: frozenset(
        {
            OrderState.PARTIALLY_FILLED,
            OrderState.PENDING_CANCEL,
            OrderState.PENDING_REPLACE,
            OrderState.FILLED,
        }
    ),
    OrderState.PENDING_CANCEL: frozenset({OrderState.CANCELED, OrderState.REJECTED}),
    OrderState.PENDING_REPLACE: frozenset(
        {OrderState.ACCEPTED, OrderState.PENDING_CANCEL, OrderState.REJECTED}
    ),
    OrderState.FILLED: frozenset(),
    OrderState.CANCELED: frozenset(),
    OrderState.REJECTED: frozenset(),
}

#: ``E4``: only a confirmed terminal cancel/reject may void a reservation.
VOIDABLE_ORDER_STATES: frozenset[OrderState] = frozenset(
    {OrderState.CANCELED, OrderState.REJECTED}
)


@dataclass(slots=True)
class OrderLifecycle:
    """One order's state, ExecID set, fill quantities and audit history."""

    order_id: str
    qty: float
    state: OrderState = OrderState.NEW
    leaves_qty: float = 0.0
    filled_qty: float = 0.0
    exec_ids: set[str] = field(default_factory=set)
    history: list[dict[str, Any]] = field(default_factory=list)
    created_ns: int = field(default_factory=time.time_ns)

    def __post_init__(self) -> None:
        self.qty = float(self.qty)
        if self.qty <= 0.0:
            raise ValueError("qty must be positive")
        self.leaves_qty = float(self.qty)
        self.history.append({"state": str(self.state), "reason": "created", "at_ns": self.created_ns})

    def transition(
        self, new_state: OrderState | str, *, reason: str = "", now_ns: int | None = None
    ) -> OrderState:
        target = new_state if isinstance(new_state, OrderState) else OrderState(str(new_state).upper())
        allowed = ORDER_TRANSITIONS.get(self.state, frozenset())
        if target not in allowed:
            raise OrderLifecycleViolation(
                f"ORDER_FSM_VIOLATION: {self.order_id} cannot move "
                f"{self.state} -> {target}"
            )
        self.state = target
        self.history.append(
            {
                "state": str(target),
                "reason": str(reason),
                "at_ns": int(now_ns if now_ns is not None else time.time_ns()),
            }
        )
        return self.state

    def apply_exec(
        self,
        *,
        exec_id: str,
        last_qty: float,
        leaves_qty: float,
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        """Apply one execution report, de-duplicating by ``ExecID``.

        The venue's ``LeavesQty`` is authoritative: a local subtraction can
        drift when a partial fill races a cancel, and the venue is the only
        party that actually knows what is still working.
        """
        token = str(exec_id or "").strip()
        if not token:
            raise ValueError("exec_id must be non-empty")
        if token in self.exec_ids:
            return {
                "applied": False,
                "duplicate": True,
                "exec_id": token,
                "state": str(self.state),
                "leaves_qty": float(self.leaves_qty),
                "filled_qty": float(self.filled_qty),
            }
        self.exec_ids.add(token)
        qty = max(0.0, float(last_qty))
        projected = round(self.filled_qty + qty, 8)
        # V2.8 Pass 1: an execution that would fill more than the order quantity
        # is a venue/local-state disagreement, not a rounding artifact.  The old
        # ``min(self.qty, ...)`` silently clamped it, which booked a loss the
        # ledger had already settled and hid the over-fill from every audit.
        if projected > float(self.qty) + 1e-9:
            raise OrderLifecycleViolation("OVERFILL_EXCEEDS_ORDER_QTY")
        self.filled_qty = projected
        authoritative = max(0.0, float(leaves_qty))
        self.leaves_qty = min(self.qty, authoritative)
        if self.leaves_qty <= 0.0 and self.state in (
            OrderState.ACCEPTED,
            OrderState.PARTIALLY_FILLED,
            OrderState.PENDING_NEW,
        ):
            self.state = OrderState.FILLED
            self.history.append(
                {
                    "state": str(OrderState.FILLED),
                    "reason": f"exec {token}",
                    "at_ns": int(now_ns if now_ns is not None else time.time_ns()),
                }
            )
        elif self.state is OrderState.ACCEPTED and self.filled_qty > 0.0:
            self.state = OrderState.PARTIALLY_FILLED
            self.history.append(
                {
                    "state": str(OrderState.PARTIALLY_FILLED),
                    "reason": f"exec {token}",
                    "at_ns": int(now_ns if now_ns is not None else time.time_ns()),
                }
            )
        return {
            "applied": True,
            "duplicate": False,
            "exec_id": token,
            "state": str(self.state),
            "leaves_qty": float(self.leaves_qty),
            "filled_qty": float(self.filled_qty),
        }

    @property
    def void_allowed(self) -> bool:
        return self.state in VOIDABLE_ORDER_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "qty": self.qty,
            "state": str(self.state),
            "leaves_qty": self.leaves_qty,
            "filled_qty": self.filled_qty,
            "exec_ids": sorted(self.exec_ids),
            "void_allowed": self.void_allowed,
            "history": list(self.history),
        }


class OrderLifecycleTracker:
    """Registry of :class:`OrderLifecycle` objects, one per order id."""

    def __init__(self) -> None:
        self._orders: dict[str, OrderLifecycle] = {}
        self._lock = threading.RLock()

    def track(self, order_id: str, qty: float) -> OrderLifecycle:
        with self._lock:
            key = str(order_id)
            lifecycle = self._orders.get(key)
            if lifecycle is None:
                lifecycle = OrderLifecycle(order_id=key, qty=float(qty))
                self._orders[key] = lifecycle
            return lifecycle

    def lifecycle(self, order_id: str) -> OrderLifecycle | None:
        with self._lock:
            return self._orders.get(str(order_id))

    def clear(self) -> int:
        """Forget every tracked order; return how many were dropped.

        The workspace factory reset (``SmartOMS.reset_to_clean_slate``) must
        drop the FSM registry with the chaser map: an order left at
        ``ACCEPTED`` after a reset is a phantom working order.
        """
        with self._lock:
            dropped = len(self._orders)
            self._orders.clear()
            return dropped

    def transition(
        self, order_id: str, state: OrderState | str, *, reason: str = ""
    ) -> OrderState:
        with self._lock:
            lifecycle = self._orders.get(str(order_id))
            if lifecycle is None:
                raise KeyError(f"unknown order {order_id!r}")
            return lifecycle.transition(state, reason=reason)

    def apply_exec(
        self, order_id: str, *, exec_id: str, last_qty: float, leaves_qty: float
    ) -> dict[str, Any]:
        with self._lock:
            lifecycle = self._orders.get(str(order_id))
            if lifecycle is None:
                raise KeyError(f"unknown order {order_id!r}")
            return lifecycle.apply_exec(
                exec_id=exec_id, last_qty=last_qty, leaves_qty=leaves_qty
            )

    def void_allowed(self, order_id: str) -> bool:
        with self._lock:
            lifecycle = self._orders.get(str(order_id))
            return bool(lifecycle is not None and lifecycle.void_allowed)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "orders": [lifecycle.to_dict() for lifecycle in self._orders.values()],
                "count": len(self._orders),
            }


# ---------------------------------------------------------------------------
# V1.9 -- tranche correlation independence gate (A2)
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class TrancheExposure:
    """One tranche's portfolio weight and its pairwise correlations."""

    tranche_id: str
    silo: str
    side: str
    weight: float
    correlations: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        weight = float(self.weight)
        if not math.isfinite(weight) or weight < 0.0:
            raise ValueError("weight must be finite and non-negative")
        object.__setattr__(self, "weight", weight)
        side = str(self.side or "LONG").strip().upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError("side must be LONG or SHORT")
        object.__setattr__(self, "side", side)
        object.__setattr__(
            self,
            "correlations",
            {str(key): float(value) for key, value in dict(self.correlations).items()},
        )

    def correlation(self, other_id: str) -> float:
        return float(self.correlations.get(str(other_id), 0.0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "tranche_id": self.tranche_id,
            "silo": self.silo,
            "side": self.side,
            "weight": self.weight,
            "correlations": dict(self.correlations),
        }


@dataclass(slots=True, frozen=True)
class IndependenceVerdict:
    allowed: bool
    code: str
    n_eff: float
    total_heat_pct: float
    buckets: tuple[dict[str, Any], ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "n_eff": self.n_eff,
            "total_heat_pct": self.total_heat_pct,
            "buckets": list(self.buckets),
            "reason": self.reason,
        }


class TrancheIndependenceGate:
    """``N_eff`` and the 2% correlated bucket / 6% total heat caps (``A2``).

    ``N_eff = (sum w)^2 / sum(w_i * w_j * rho_ij)`` counts how many genuinely
    independent bets the book is holding.  Same-side tranches with
    ``|rho| > 0.7`` are one bet, so they share a single 2% bucket; the whole
    portfolio may not carry more than 6% heat.
    """

    def __init__(
        self,
        *,
        bucket_cap_pct: float = 0.02,
        heat_cap_pct: float = 0.06,
        correlation_threshold: float = 0.7,
    ) -> None:
        self.bucket_cap_pct = float(bucket_cap_pct)
        self.heat_cap_pct = float(heat_cap_pct)
        self.correlation_threshold = float(correlation_threshold)

    def evaluate(self, tranches: Iterable[TrancheExposure]) -> IndependenceVerdict:
        items = list(tranches)
        if not items:
            return IndependenceVerdict(True, "OK", 0.0, 0.0, (), "no tranche exposure")
        total = sum(item.weight for item in items)
        denominator = 0.0
        for left in items:
            for right in items:
                rho = 1.0 if left.tranche_id == right.tranche_id else left.correlation(
                    right.tranche_id
                )
                denominator += left.weight * right.weight * rho
        n_eff = (total * total / denominator) if denominator > 0.0 else 0.0

        parent = {item.tranche_id: item.tranche_id for item in items}

        def find(node: str) -> str:
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def union(a: str, b: str) -> None:
            root_a, root_b = find(a), find(b)
            if root_a != root_b:
                parent[root_b] = root_a

        for index, left in enumerate(items):
            for right in items[index + 1 :]:
                if left.side != right.side:
                    continue
                rho = max(abs(left.correlation(right.tranche_id)), abs(right.correlation(left.tranche_id)))
                if rho > self.correlation_threshold:
                    union(left.tranche_id, right.tranche_id)

        buckets: dict[str, list[TrancheExposure]] = {}
        for item in items:
            buckets.setdefault(find(item.tranche_id), []).append(item)

        bucket_rows: list[dict[str, Any]] = []
        breached_bucket = ""
        for members in buckets.values():
            weight = sum(member.weight for member in members)
            row = {
                "bucket_id": "+".join(sorted(member.tranche_id for member in members)),
                "side": members[0].side,
                "weight": round(weight, 8),
                "cap": self.bucket_cap_pct,
                "within_cap": weight <= self.bucket_cap_pct + 1e-12,
            }
            bucket_rows.append(row)
            if not row["within_cap"] and not breached_bucket:
                breached_bucket = row["bucket_id"]

        if breached_bucket:
            return IndependenceVerdict(
                False,
                "CORRELATED_TRANCHE_HEAT_EXCEEDED",
                round(n_eff, 6),
                round(total, 8),
                tuple(bucket_rows),
                f"bucket {breached_bucket} exceeds the "
                f"{self.bucket_cap_pct * 100:.0f}% correlated-risk cap",
            )
        if total > self.heat_cap_pct + 1e-12:
            return IndependenceVerdict(
                False,
                "CORRELATED_TRANCHE_HEAT_EXCEEDED",
                round(n_eff, 6),
                round(total, 8),
                tuple(bucket_rows),
                f"total heat {total * 100:.2f}% exceeds the "
                f"{self.heat_cap_pct * 100:.0f}% portfolio cap",
            )
        return IndependenceVerdict(
            True,
            "OK",
            round(n_eff, 6),
            round(total, 8),
            tuple(bucket_rows),
            f"N_eff={n_eff:.2f}, heat={total * 100:.2f}%",
        )
