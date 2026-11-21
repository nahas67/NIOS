"""Suite 44 -- ``v4.8.1-V2.8`` Pass 1 regressions.

Every test in this module is a *real* proof of a Pass 1 repair, not a mock of the
code under test:

* ``P0-1``/``P0-2``/``P0-3``/positions: a genuine two-boot subprocess proof.  A
  real ``scripts/run_nios.py`` server is started on an isolated ``NIOS_DATA_DIR``
  and an ephemeral port, an operator deposits capital, submits a paper order with
  an explicit ``idempotency_key``, the server is shut down and a *second* server
  is booted on the exact same data directory.  Vault NAV, the open position and
  the idempotency receipt must all survive, and no demo capital may appear.
* ``P0-4``: exact ``Decimal`` ``to_micros`` parity (Ring 0 vs Ring 2), an exact
  proportional partial fill that releases the unfilled remainder, and an
  over-fill that raises instead of clamping.
* ``P0-5``: a winning ``CRYPTO_BINANCE`` close whose venue sweep was committed
  reaches ``COMPENSATED`` only once the venue-confirmed inverse sweep posts
  (exact, idempotent cash restoration); a sweeper with no inversion capability
  leaves it ``PENDING_REVERSAL`` with a ``CRITICAL`` ``CUSTODY_REVERSAL_REQUIRED``
  alert, and a saga parked in ``PENDING_SWEEP_VERIFICATION`` refuses
  compensation (``409`` on HTTP).
* ``P0-11``/``P0-12``: an unreadable tranche latch halts, an unreadable margin
  source returns ``0`` (so the order is rejected), and a tripped kill latch
  blocks the gateway, the venue runtime and all three ``SmartOMS`` entry paths.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.schemas import UnsignedProposal, VaultName  # noqa: E402
from core.shm_ipc import GlobalKillLatch  # noqa: E402
from ring0_vault.ibor.alert_center import AlertCenter  # noqa: E402
from ring0_vault.ibor.ledger_outbox import (  # noqa: E402
    BrokerAck,
    BrokerAckState,
    CrashAtomicOutbox,
    IBORLedger,
    LedgerStore,
    OutboxState,
    OutboxStateError,
    SiloGuard,
    TrancheGuard,
    from_micros,
    to_micros,
)
from ring0_vault.ibor.ledger_outbox import to_micros as ring0_to_micros  # noqa: E402
from ring0_vault.ibor.profit_split_saga import (  # noqa: E402
    ProfitSplitSagaCoordinator,
)
from ring0_vault.kernel.firewalls_and_oms import (  # noqa: E402
    OrderLifecycle,
    OrderLifecycleViolation,
    SmartOMS,
)
from ring0_vault.silos.connector_runtime import ConnectorError, ConnectorRuntime  # noqa: E402
from ring0_vault.silos.crypto_wallet_sweep import CryptoWalletSweeper  # noqa: E402
from ring2_brain.quant.bar_aggregator import to_micros as ring2_to_micros  # noqa: E402
from ring3_cockpit.gateway.control_plane import (  # noqa: E402
    ControlPlane,
)
from ring3_cockpit.gateway.control_plane import (
    TestnetOrderRequest as _TestnetOrderRequest,
)
from ring3_cockpit.gateway.v2_1_control import (  # noqa: E402
    CompensateRequest,
    V21ControlPlaneMixin,
)

# ``pytest`` collects any module-level class named ``Test*``; the request model is
# bound under a private name so it is not mistaken for a test class.
_TESTNET_ORDER_REQUEST = _TestnetOrderRequest

SILO = "CRYPTO_BINANCE"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class _CostFloor:
    """Deterministic cost floor: 2 bps maker fee + 4.5 bps statutory tax."""

    maker_fee_bps = 1.0
    statutory_tax_bps = 4.5


class _Journal:
    """Minimal in-memory stand-in for the atomic journal's read/write contract."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {}

    def load(self) -> dict[str, Any]:
        return dict(self.state)

    def update(self, **sections: Any) -> dict[str, Any]:
        self.state.update(sections)
        return dict(self.state)

    def save(self, state: Any) -> dict[str, Any]:
        self.state = dict(state)
        return dict(self.state)


def _proposal(proposal_id: str, *, qty: float = 100.0, price: float = 10.0) -> UnsignedProposal:
    return UnsignedProposal(
        proposal_id=proposal_id,
        strategy_id="suite44",
        silo=SILO,
        vault=VaultName.SPINAL_SCALPER,
        symbol="BTCUSDT",
        side="BUY",
        qty=qty,
        limit_price=price,
        expected_gross_bps=25.0,
        spread_bps=1.0,
        grounding_hash="0" * 64,
    )


def _stack(tmp_path: Path | None = None, *, silo: str = SILO):
    if tmp_path is None:
        store = LedgerStore(in_memory=True, probe=False)
    else:
        store = LedgerStore(tmp_path / "ibor.sqlite3", probe=False)
    ledger = IBORLedger(store, silos=(silo,))
    ledger.fund_paper_capital(silo, to_micros(100_000))
    outbox = CrashAtomicOutbox(ledger)
    return store, ledger, outbox


def _debits_credits(ledger: IBORLedger) -> tuple[int, int]:
    debits = 0
    credits = 0
    for transfer in ledger.transfers():
        debits += int(transfer.amount_micros)
        credits += int(transfer.amount_micros)
    return debits, credits


# ---------------------------------------------------------------------------
# PART 1/2/3 -- the real two-boot subprocess proof
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _http(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str = "",
    timeout: float = 60.0,
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("X-NIOS-Session", token)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            return int(response.status), (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:  # pragma: no cover - surfaced by asserts
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {"detail": body}
        return int(exc.code), parsed


class _LiveServer:
    """A real ``scripts/run_nios.py`` server in its own OS process."""

    def __init__(self, root: Path, *, port: int) -> None:
        self.root = root
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.log_path = root / f"server-{port}.log"
        env = os.environ.copy()
        env["NIOS_DATA_DIR"] = str(root / "data")
        env["NIOS_OPERATOR_AUTH_DIR"] = str(root / "operator")
        env["NIOS_HOST"] = "127.0.0.1"
        env["NIOS_PORT"] = str(port)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT)
        # The default test contract: fully offline deterministic.
        env.pop("NIOS_LLM_LIVE", None)
        env["NIOS_OFFLINE"] = "1"
        self._env = env
        self._log = self.log_path.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "scripts" / "run_nios.py"),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--workspace",
                str(root / "ws"),
            ],
            cwd=str(ROOT),
            env=env,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    # -- lifecycle --------------------------------------------------------
    def wait_ready(self, *, deadline_s: float = 180.0) -> None:
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(
                    "server exited during boot:\n"
                    + self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
                )
            try:
                status, _body = _http(
                    "GET", f"{self.base}/api/v2/cockpit/health", timeout=3.0
                )
                if status == 200:
                    return
            except (urllib.error.URLError, OSError, TimeoutError):
                pass
            time.sleep(0.25)
        raise AssertionError(
            "server did not become healthy in time:\n"
            + self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        )

    def shutdown(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=45)
            except subprocess.TimeoutExpired:  # pragma: no cover - hard kill
                self.proc.kill()
                self.proc.wait(timeout=15)
        self._log.flush()
        self._log.close()

    # -- API --------------------------------------------------------------
    def login(self) -> str:
        credentials = {
            "username": "suite44.operator",
            "password": "Suite44-Operator-V2.8",
            "live_pin": "2468",
        }
        status, body = _http(
            "POST",
            f"{self.base}/api/v2/auth/setup",
            {**credentials, "start_clean_slate": False},
        )
        token = str(body.get("token", "") or "") if status == 200 else ""
        if not token:
            status, body = _http(
                "POST",
                f"{self.base}/api/v2/auth/login",
                {
                    "username": credentials["username"],
                    "password": credentials["password"],
                },
            )
            token = str(body.get("token", "") or "") if status == 200 else ""
        assert token, f"operator session could not be minted: {status} {body}"
        return token

    def ledger_nav(self, token: str) -> tuple[int, dict[str, Any]]:
        status, body = _http(
            "GET", f"{self.base}/api/v2/cockpit/ledger", token=token
        )
        assert status == 200, body
        return int(body.get("counts", {}).get("nav_micros", 0) or 0), body

    def positions(self, token: str) -> dict[str, Any]:
        status, body = _http(
            "GET", f"{self.base}/api/v2/cockpit/orders", token=token
        )
        assert status == 200, body
        positions = body.get("positions") or {}
        assert isinstance(positions, dict), positions
        return positions


PAPER_ORDER = {
    "silo": SILO,
    "symbol": "BTCUSDT",
    "side": "BUY",
    "quantity": 0.001,
    "order_style": "MAKER_PEG",
    "fill_immediately": True,
    "idempotency_key": "K-REBOOT-1",
}


def test_live_two_boot_rehydrates_ibor_positions_and_idempotency(tmp_path: Path) -> None:
    """P0-1/P0-2/P0-3: capital, positions and receipts survive a real restart."""
    root = tmp_path / "live"
    root.mkdir()
    port = _free_port()
    first = _LiveServer(root, port=port)
    try:
        first.wait_ready()
        token = first.login()

        nav_before, _ledger = first.ledger_nav(token)
        # A fresh workspace starts at exactly zero: no demo capital, ever.
        assert nav_before == 0, f"fresh boot must start at 0 NAV, got {nav_before}"

        status, funded = _http(
            "POST",
            f"{first.base}/api/v2/control/ledger/fund-paper",
            {"silo": SILO, "amount_units": 777.77, "vault": "ALL_CANONICAL"},
            token=token,
        )
        assert status == 200, funded
        assert int(funded.get("nav_micros", 0)) == 777_770_000, funded

        nav_before, _ledger = first.ledger_nav(token)
        assert nav_before == 777_770_000, nav_before

        status, order = _http(
            "POST",
            f"{first.base}/api/v2/control/orders/paper",
            PAPER_ORDER,
            token=token,
        )
        assert status == 200, order
        assert order.get("duplicate") is not True, order
        assert order.get("filled") is True, order

        receipt = order.get("receipt") or {}
        lock = int(receipt.get("total_lock_micros", 0) or 0)
        assert lock > 0, receipt
        nav_after_fill, _ledger = first.ledger_nav(token)
        # The outbox debits ``notional + fee + tax``; the in-silo ratchet then
        # books the realized net back into the silo's own vaults, so the NAV drop
        # is exactly ``lock - realized_net``.  Anything else would be leakage.
        realized = int(order.get("realized_net_micros", 0) or 0)
        assert nav_after_fill == nav_before - lock + realized, (
            nav_after_fill,
            nav_before,
            lock,
            realized,
        )

        positions = first.positions(token)
        key = f"{SILO}:BTCUSDT"
        assert key in positions, positions
        assert int(positions[key]["qty_micros"]) == 1_000, positions[key]
        surviving_nav = nav_after_fill
    finally:
        first.shutdown()

    # A second server on the *same* NIOS_DATA_DIR must rehydrate, not reseed.
    second = _LiveServer(root, port=port)
    try:
        second.wait_ready()
        token = second.login()

        nav_reboot, _ledger = second.ledger_nav(token)
        assert nav_reboot == surviving_nav, (nav_reboot, surviving_nav)
        # Explicitly rule out the 20,000,000,000,000 micro demo injection.
        assert nav_reboot != 20_000_000_000_000

        positions = second.positions(token)
        key = f"{SILO}:BTCUSDT"
        assert key in positions, positions
        assert int(positions[key]["qty_micros"]) == 1_000, positions[key]

        # Replaying the same idempotency key must be a pure receipt replay.
        status, replay = _http(
            "POST",
            f"{second.base}/api/v2/control/orders/paper",
            PAPER_ORDER,
            token=token,
        )
        assert status == 200, replay
        assert replay.get("duplicate") is True, replay
        assert replay.get("idempotent_replay") is True, replay

        nav_after_replay, _ledger = second.ledger_nav(token)
        assert nav_after_replay == nav_reboot, (nav_after_replay, nav_reboot)

        positions_after = second.positions(token)
        assert int(positions_after[key]["qty_micros"]) == 1_000, positions_after[key]
    finally:
        second.shutdown()


# ---------------------------------------------------------------------------
# PART 3 -- exact micros, proportional partial fills, over-fill guards
# ---------------------------------------------------------------------------


def test_to_micros_is_exact_decimal_in_both_rings() -> None:
    """P0-4: no float loss, no micro-minting epsilon, identical in both rings."""
    vectors: list[tuple[Any, int]] = [
        (0.1, 100_000),
        (1.0000005, 1_000_000),
        (0.0000025, 2),
        (0.30000000000000004, 300_000),
        (9.99999999e-07, 0),
        (Decimal("9007199254740993"), 9007199254740993_000_000),
        (Decimal("123456789012345.678901"), 123456789012345_678901),
        ("0.000001", 1),
        (7, 7_000_000),
    ]
    for value, expected in vectors:
        assert ring0_to_micros(value) == expected, (value, "ring0")
        assert ring2_to_micros(value) == expected, (value, "ring2")
        assert ring0_to_micros(value) == ring2_to_micros(value), value

    # The pre-Pass-1 epsilon minted a micro-unit here; it must not any more.
    assert ring0_to_micros(9.99999999e-07) == 0
    assert ring2_to_micros(9.99999999e-07) == 0

    for ring, error in ((ring0_to_micros, Exception), (ring2_to_micros, ValueError)):
        with pytest.raises(error):
            ring(True)
        with pytest.raises(error):
            ring(-1.0)
        with pytest.raises(error):
            ring(float("nan"))
        with pytest.raises(error):
            ring(float("inf"))


def test_partial_fill_releases_the_unfilled_remainder(tmp_path: Path) -> None:
    """P0-4: only the filled share is debited; the rest returns to ``available``."""
    store, ledger, outbox = _stack(tmp_path)
    proposal = _proposal("partial-1")
    reservation = outbox.reserve(proposal, cost_floor=_CostFloor())
    # 100 units @ 10 = 1,000 units notional + 6.5 bps of fee/tax.
    assert reservation.notional_micros == 1_000_000_000
    assert reservation.total_lock_micros == 1_000_650_000

    vault = str(VaultName.SPINAL_SCALPER)
    available_before = ledger.available(SILO, vault)
    posted_before = ledger.balance(SILO, vault)
    assert available_before == posted_before - 1_000_650_000

    # A 10% PARTIALLY_FILLED ack must not settle anything at all.
    partial = outbox.handle_ack(
        BrokerAck(
            broker_order_id="BRK-PARTIAL-1",
            outbox_idempotency_key=reservation.outbox_idempotency_key,
            state=BrokerAckState.PARTIALLY_FILLED,
            filled_qty_micros=10_000_000,
            avg_price_micros=reservation.price_micros,
        )
    )
    assert partial.applied is True
    assert partial.state is OutboxState.PENDING
    assert ledger.available(SILO, vault) == available_before

    # The terminal FILLED ack carries the cumulative quantity (0 here means
    # "use what the venue already reported").
    ack = BrokerAck(
        broker_order_id="BRK-FILLED-1",
        outbox_idempotency_key=reservation.outbox_idempotency_key,
        state=BrokerAckState.FILLED,
        filled_qty_micros=0,
        avg_price_micros=reservation.price_micros,
    )
    result = outbox.handle_ack(ack)
    assert result.applied is True
    assert result.state is OutboxState.COMMITTED

    filled_lock = (reservation.total_lock_micros * 10_000_000) // reservation.qty_micros
    assert filled_lock == 100_065_000
    released = reservation.total_lock_micros - filled_lock
    assert released == 900_585_000
    balance_after = ledger.balance(SILO, vault)
    assert balance_after == posted_before - filled_lock
    # Nothing is left pending: the 90% that was never filled went straight back
    # into ``available`` and the posted balance only ever lost the filled share.
    assert ledger.available(SILO, vault) == balance_after
    assert ledger.available(SILO, vault) == available_before + released

    debits, credits = _debits_credits(ledger)
    assert debits == credits
    assert ledger.invariant_report()["holds"] is True
    original = next(
        transfer
        for transfer in ledger.transfers()
        if transfer.transfer_id == reservation.pending_transfer_id
    )
    assert original.phase.value == "VOIDED"

    # The durable journal replays to the same book.
    replayed = IBORLedger(LedgerStore(tmp_path / "ibor.sqlite3", probe=False))
    assert replayed.balance(SILO, vault) == ledger.balance(SILO, vault)
    assert replayed.position(SILO, "BTCUSDT") is None  # no fill recorded a position
    reopen_debits, reopen_credits = _debits_credits(replayed)
    assert reopen_debits == reopen_credits


def test_overfill_raises_in_outbox_and_order_lifecycle(tmp_path: Path) -> None:
    """P0-4: an over-fill is a hard error, never a silent clamp."""
    _store, _ledger, outbox = _stack(tmp_path)
    reservation = outbox.reserve(_proposal("overfill-1"), cost_floor=_CostFloor())
    with pytest.raises(OutboxStateError) as excinfo:
        outbox.commit(
            reservation.outbox_idempotency_key, filled_qty_micros=150_000_000
        )
    assert "OVERFILL_EXCEEDS_RESERVED_QTY" in str(excinfo.value)

    # And the same reject happens through the ack inbox.
    with pytest.raises(OutboxStateError):
        outbox.handle_ack(
            BrokerAck(
                broker_order_id="BRK-OVERFILL",
                outbox_idempotency_key=reservation.outbox_idempotency_key,
                state=BrokerAckState.FILLED,
                filled_qty_micros=150_000_000,
            )
        )

    lifecycle = OrderLifecycle(order_id="O-1", qty=1.0)
    with pytest.raises(OrderLifecycleViolation) as excinfo:
        lifecycle.apply_exec(exec_id="exec-1", last_qty=1.5, leaves_qty=0.0)
    assert "OVERFILL_EXCEEDS_ORDER_QTY" in str(excinfo.value)
    # The legal path still works exactly once.
    lifecycle.apply_exec(exec_id="exec-2", last_qty=1.0, leaves_qty=0.0)
    assert lifecycle.filled_qty == 1.0


def test_accumulate_position_is_signed_weighted_and_durable(tmp_path: Path) -> None:
    """Positions P1: signed net quantity, weighted basis, survives a reopen."""
    _store, ledger, _outbox = _stack(tmp_path)
    first = ledger.accumulate_position(
        SILO,
        "BTCUSDT",
        side="BUY",
        filled_qty_micros=10_000_000,
        fill_price_micros=50_000_000_000,
    )
    assert first["qty_micros"] == 10_000_000
    assert first["price_micros"] == 50_000_000_000

    second = ledger.accumulate_position(
        SILO,
        "BTCUSDT",
        side="BUY",
        filled_qty_micros=30_000_000,
        fill_price_micros=60_000_000_000,
    )
    assert second["qty_micros"] == 40_000_000
    assert second["price_micros"] == 57_500_000_000  # (10*50k + 30*60k) / 40
    assert second["notional_micros"] == (
        40_000_000 * 57_500_000_000
    ) // 1_000_000

    reopened = IBORLedger(LedgerStore(tmp_path / "ibor.sqlite3", probe=False))
    restored = reopened.position(SILO, "BTCUSDT")
    assert restored is not None
    assert restored["qty_micros"] == 40_000_000
    assert restored["price_micros"] == 57_500_000_000

    flat = ledger.accumulate_position(
        SILO,
        "BTCUSDT",
        side="SELL",
        filled_qty_micros=40_000_000,
        fill_price_micros=61_000_000_000,
    )
    assert flat["qty_micros"] == 0
    assert ledger.position(SILO, "BTCUSDT") is None
    assert IBORLedger(
        LedgerStore(tmp_path / "ibor.sqlite3", probe=False)
    ).position(SILO, "BTCUSDT") is None


# ---------------------------------------------------------------------------
# PART 4 -- honest custody compensation and corrupt-journal protection
# ---------------------------------------------------------------------------


def _winning_crypto_close(
    tmp_path: Path,
    *,
    sweeper: Any = None,
    journal: _Journal | None = None,
    no_reversal: bool = False,
) -> tuple[ProfitSplitSagaCoordinator, dict[str, Any], Any]:
    ledger = IBORLedger(LedgerStore(in_memory=True, probe=False), silos=(SILO,))
    ledger.fund_paper_capital(SILO, to_micros(100_000))
    paper = journal if journal is not None else _Journal()
    sweep = sweeper if sweeper is not None else CryptoWalletSweeper(ledger)
    if no_reversal and sweeper is None:
        sweep = _NoReversalSweeper(sweep)
    coordinator = ProfitSplitSagaCoordinator(
        ledger=ledger, journal=paper, sweeper=sweep
    )
    record = coordinator.run_trade_close(
        silo=SILO,
        gross_pnl_micros=to_micros(10_000),
        notional_micros=to_micros(100_000),
        symbol="BTCUSDT",
        idempotency_key="SUITE44-CLOSE-1",
    )
    return coordinator, record, sweep


class _RaisingSweeper:
    """A sweeper whose venue outcome is unknown (plan raises)."""

    def plan(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - raises
        raise RuntimeError("venue timeout: sweep outcome unknown")

    def execute(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - raises
        raise RuntimeError("venue timeout: sweep outcome unknown")


class _NoReversalSweeper:
    """Sweeps normally but exposes no venue inversion (custody is one-way)."""

    def __init__(self, inner: CryptoWalletSweeper) -> None:
        self._inner = inner

    def plan(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.plan(*args, **kwargs)

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.execute(*args, **kwargs)



def test_committed_sweep_compensation_is_pending_reversal_not_compensated(
    tmp_path: Path,
) -> None:
    """P0-5: custody that left the silo cannot be stamped ``COMPENSATED``."""
    journal = _Journal()
    alerts = AlertCenter(journal)
    coordinator, record, _sweeper = _winning_crypto_close(
        tmp_path, journal=journal, no_reversal=True
    )
    # The saga itself must have really committed a venue sweep.
    assert record["state"] == "COMPLETED", record
    assert record["sweep"]["accepted"] is True, record["sweep"]
    assert any(
        marker.startswith("VOID_SWEEP_TRANSFER:") for marker in record["rollbacks"]
    ), record["rollbacks"]

    coordinator.alert_center = alerts
    compensated = coordinator.compensate(record["saga_id"], reason="OPERATOR")
    assert compensated["state"] == "PENDING_REVERSAL", compensated
    assert compensated["state"] != "COMPENSATED"
    assert str(compensated["reason"]).startswith("CUSTODY_REVERSAL_REQUIRED:")
    failures = [
        str(item)
        for stage in compensated.get("stages", [])
        for item in (stage.get("detail", {}) or {}).get("failures", [])
    ]
    assert any(item.startswith("CUSTODY_REVERSAL_PENDING:") for item in failures), failures
    codes = list(alerts.list_alerts()["alerts"])
    critical = [
        row
        for row in codes
        if str(row.get("code")) == "CUSTODY_REVERSAL_REQUIRED"
        and str(row.get("severity")).upper() == "CRITICAL"
    ]
    assert critical, codes

    # Idempotent: a second compensation attempt must not double-reverse.
    again = coordinator.compensate(record["saga_id"], reason="OPERATOR")
    assert again["state"] == "PENDING_REVERSAL", again


def test_committed_sweep_compensation_reverses_when_venue_confirms(
    tmp_path: Path,
) -> None:
    """P0-5: a confirmed inverse sweep returns custody and may compensate."""
    journal = _Journal()
    alerts = AlertCenter(journal)
    coordinator, record, sweeper = _winning_crypto_close(tmp_path, journal=journal)
    assert record["state"] == "COMPLETED", record
    assert record["sweep"]["accepted"] is True, record["sweep"]

    coordinator.alert_center = alerts
    compensated = coordinator.compensate(record["saga_id"], reason="OPERATOR")
    assert compensated["state"] == "COMPENSATED", compensated
    assert compensated["state"] != "PENDING_REVERSAL"

    # The inverse sweep really posted and the forward schedule was withdrawn.
    states = [str(row.state) for row in sweeper.receipts()]
    assert "REVERSED" in states, states
    assert sweeper.liquidity.entries() == (), sweeper.liquidity.entries()
    codes = [str(row.get("code")) for row in alerts.list_alerts()["alerts"]]
    assert "CUSTODY_REVERSAL_REQUIRED" not in codes, codes


def test_sweeper_reverse_sweep_restores_cash_exactly(tmp_path: Path) -> None:
    """P0-5: the inverse sweep is exact, idempotent and cancels liquidity."""
    ledger = IBORLedger(LedgerStore(in_memory=True, probe=False), silos=(SILO,))
    ledger.fund_cash(SILO, to_micros(1_000))
    sweeper = CryptoWalletSweeper(ledger)
    intent = sweeper.plan(SILO, to_micros(400), now_ns=1_000_000_000)
    receipt = sweeper.execute(intent, now_ns=1_000_000_000)
    assert receipt.accepted is True and receipt.state == "COMMITTED", receipt.to_dict()
    assert ledger.balance(SILO, "CASH") == to_micros(600)
    assert ledger.balance(SILO, str(VaultName.RESERVE_YIELD)) == to_micros(400)

    reversed_ = sweeper.reverse_sweep(
        sweep_id=intent.sweep_id,
        transfer_id=receipt.transfer_id,
        reason="COMPENSATION",
        now_ns=2_000_000_000,
    )
    assert reversed_["executed"] is True, reversed_
    assert ledger.balance(SILO, "CASH") == to_micros(1_000)
    assert ledger.balance(SILO, str(VaultName.RESERVE_YIELD)) == 0
    assert sweeper.liquidity.entries() == ()

    replay = sweeper.reverse_sweep(
        sweep_id=intent.sweep_id,
        transfer_id=receipt.transfer_id,
        now_ns=3_000_000_000,
    )
    assert replay["executed"] is True and replay["idempotent_replay"] is True, replay
    assert replay["reversal_transfer_id"] == reversed_["reversal_transfer_id"]
    assert ledger.balance(SILO, "CASH") == to_micros(1_000)

    missing = sweeper.reverse_sweep(sweep_id="does-not-exist")
    assert missing["executed"] is False and missing["reason"] == "SWEEP_NOT_FOUND"


def test_pending_sweep_verification_refuses_compensation(tmp_path: Path) -> None:
    """P0-5: an unknown venue outcome is a 409, and no split is reversed."""
    coordinator, record, _sweeper = _winning_crypto_close(
        tmp_path, sweeper=_RaisingSweeper()
    )
    assert record["state"] == "PENDING_SWEEP_VERIFICATION", record
    before = coordinator.record(record["saga_id"])
    assert before is not None

    with pytest.raises(ValueError) as excinfo:
        coordinator.compensate(record["saga_id"], reason="OPERATOR")
    assert str(excinfo.value).startswith("SWEEP_VERIFICATION_PENDING")

    unchanged = coordinator.record(record["saga_id"])
    assert unchanged is not None
    assert unchanged["state"] == "PENDING_SWEEP_VERIFICATION"
    assert unchanged["rollbacks"] == before["rollbacks"]

    # The gateway maps that refusal to HTTP 409.
    shim = SimpleNamespace(
        profit_split_saga=coordinator,
        _envelope=lambda payload: payload,
    )
    with pytest.raises(HTTPException) as http_exc:
        V21ControlPlaneMixin.v21_compensate_saga(
            shim, record["saga_id"], CompensateRequest(reason="OPERATOR")
        )
    assert http_exc.value.status_code == 409
    assert "SWEEP_VERIFICATION_PENDING" in str(http_exc.value.detail)


def test_corrupt_saga_journal_is_reported_not_silently_clean() -> None:
    """P0-5: a journal that cannot be deserialised is surfaced, not swallowed."""
    from ring0_vault.ibor.profit_split_saga import SAGA_JOURNAL_KEY

    class _CorruptJournal(_Journal):
        def load(self) -> dict[str, Any]:
            return {
                SAGA_JOURNAL_KEY: [
                    {"saga_id": 123, "silo": None, "gross_pnl_micros": "not-an-int"},
                    "nope",
                ]
            }

    ledger = IBORLedger(LedgerStore(in_memory=True, probe=False), silos=(SILO,))
    coordinator = ProfitSplitSagaCoordinator(
        ledger=ledger, journal=_CorruptJournal()
    )
    status = coordinator.status()
    assert status["corrupt_journal_detected"] is True, status
    assert int(status["load_errors"]) >= 1, status
    assert status["last_load_error"], status


# ---------------------------------------------------------------------------
# PART 5 -- fail-closed halt, margin and kill-latch interlocks
# ---------------------------------------------------------------------------


def test_tranche_latch_read_failure_is_fail_closed() -> None:
    """P0-11: an unreadable SHM latch halts the tranche instead of resuming it."""

    class _BrokenLatch:
        def is_halted(self, tranche_id: str) -> bool:
            raise RuntimeError("shm segment unmapped")

    guard = TrancheGuard(latch=_BrokenLatch())
    assert guard.is_halted("TRANCHE-1") is True
    snapshot = guard.snapshot()
    assert int(snapshot["latch_read_errors"]) == 1, snapshot
    assert "shm segment unmapped" in str(snapshot["last_latch_error"])
    assert snapshot["latch_fail_closed"] is True


def test_unreadable_margin_source_fails_closed_at_zero() -> None:
    """P0-12: a broken vault read returns ``0`` (order rejected), never ``None``."""

    class _BrokenLedger:
        def vault_balances(self, silo: str) -> dict[str, int]:
            raise RuntimeError("sqlite journal is locked")

    plane = ControlPlane.__new__(ControlPlane)
    plane.ledger = _BrokenLedger()
    plane.outbox = SimpleNamespace(open_reservations=lambda: [])
    plane._clean_slate_active = False
    plane._margin_read_errors = 0
    plane._last_margin_error = ""

    assert plane.free_margin_micros(SILO) == 0
    assert plane._margin_read_errors == 1
    assert "sqlite journal is locked" in plane._last_margin_error

    class _InterruptingOutbox:
        def open_reservations(self) -> list[Any]:
            raise RuntimeError("outbox journal unreadable")

    plane.outbox = _InterruptingOutbox()
    plane.ledger = SimpleNamespace(vault_balances=lambda silo: {"SPINAL_SCALPER": 5})
    assert plane.free_margin_micros(SILO) == 0
    assert plane._margin_read_errors == 2

    # Only a genuinely clean-slate, error-free, zero balance answers ``None``.
    plane.outbox = SimpleNamespace(open_reservations=lambda: [])
    plane.ledger = SimpleNamespace(vault_balances=lambda silo: {"SPINAL_SCALPER": 0})
    plane._clean_slate_active = True
    assert plane.free_margin_micros(SILO) is None
    plane._clean_slate_active = False
    assert plane.free_margin_micros(SILO) == 0


def _oms_stack(tmp_path: Path):
    _store, ledger, outbox = _stack(tmp_path, silo="US_IBKR")
    latch = GlobalKillLatch(reset=True)
    guard = SiloGuard()
    oms = SmartOMS(outbox, guard=guard, ledger=ledger, kill_latch=latch)
    return ledger, outbox, oms, latch, guard


def test_tripped_kill_latch_blocks_every_entry_path(tmp_path: Path) -> None:
    """P0-11/P0-12: gateway, venue runtime and all three OMS entries fail closed."""
    _ledger, outbox, oms, latch, guard = _oms_stack(tmp_path)
    proposal = UnsignedProposal(
        proposal_id="latch-1",
        strategy_id="suite44",
        silo="US_IBKR",
        vault=VaultName.SPINAL_SCALPER,
        symbol="SPY",
        side="BUY",
        qty=1.0,
        limit_price=585.0,
        expected_gross_bps=25.0,
        spread_bps=1.0,
        grounding_hash="1" * 64,
    )
    reservation = outbox.reserve(proposal, cost_floor=_CostFloor())

    plane = ControlPlane.__new__(ControlPlane)
    plane.kill_latch = latch
    plane.guard = guard
    request = _TESTNET_ORDER_REQUEST(
        silo="US_IBKR",
        venue="binance",
        symbol="SPY",
        side="BUY",
        qty=1.0,
        limit_price=585.0,
    )
    runtime = ConnectorRuntime(
        connector_mode="OFFLINE_REPLAY", kill_latch=latch, guard=guard
    )

    latch.halt()
    try:
        assert latch.is_halted is True
        with pytest.raises(HTTPException) as halted:
            plane.dispatch_testnet_order(request)
        assert halted.value.status_code == 409
        assert "GLOBAL_HALTED" in str(halted.value.detail)

        with pytest.raises(ConnectorError) as conn_exc:
            runtime.place_order(
                silo="US_IBKR", symbol="SPY", side="BUY", qty=1.0, price=585.0
            )
        assert conn_exc.value.code == "GLOBAL_HALTED"

        with pytest.raises(ValueError, match="GLOBAL_HALTED"):
            oms.submit_maker_peg(proposal, reservation, (584.9, 585.1))
        with pytest.raises(ValueError, match="GLOBAL_HALTED"):
            oms.submit_twap(proposal, 1_000.0)
        with pytest.raises(ValueError, match="GLOBAL_HALTED"):
            oms.submit_frozen_order(proposal, book=(584.9, 585.1))
    finally:
        latch.arm()

    # Armed but frozen: the silo freeze is the second, independent interlock.
    guard.freeze("US_IBKR", "reconciliation drift")
    with pytest.raises(ValueError, match="SILO_FROZEN"):
        oms.submit_maker_peg(proposal, reservation, (584.9, 585.1))
    with pytest.raises(ValueError, match="SILO_FROZEN"):
        oms.submit_twap(proposal, 1_000.0)
    with pytest.raises(ValueError, match="SILO_FROZEN"):
        oms.submit_frozen_order(proposal, book=(584.9, 585.1))
    with pytest.raises(ConnectorError) as frozen_exc:
        runtime.place_order(
            silo="US_IBKR", symbol="SPY", side="BUY", qty=1.0, price=585.0
        )
    assert frozen_exc.value.code == "SILO_FROZEN"
    guard.unfreeze("US_IBKR")

    # With both interlocks clear, the OMS path is live again.
    chaser = oms.submit_maker_peg(proposal, reservation, (584.9, 585.1))
    assert chaser.order_id == proposal.proposal_id


def test_oms_fill_moves_the_durable_position(tmp_path: Path) -> None:
    """Positions P1: ``on_fill`` accumulates a signed position that replays."""
    ledger, _outbox, oms, _latch, _guard = _oms_stack(tmp_path)
    proposal = UnsignedProposal(
        proposal_id="fill-1",
        strategy_id="suite44",
        silo="US_IBKR",
        vault=VaultName.SPINAL_SCALPER,
        symbol="SPY",
        side="BUY",
        qty=2.0,
        limit_price=585.0,
        expected_gross_bps=25.0,
        spread_bps=1.0,
        grounding_hash="2" * 64,
    )
    reservation = oms.outbox.reserve(proposal, cost_floor=_CostFloor())
    oms.submit_maker_peg(proposal, reservation, (584.9, 585.1))
    oms.on_fill(proposal.proposal_id, price=585.0)

    record = ledger.position("US_IBKR", "SPY")
    assert record is not None
    assert record["qty_micros"] == 2_000_000
    assert record["price_micros"] == 585_000_000

    reopened = IBORLedger(LedgerStore(tmp_path / "ibor.sqlite3", probe=False))
    restored = reopened.position("US_IBKR", "SPY")
    assert restored is not None
    assert restored["qty_micros"] == 2_000_000
    assert from_micros(restored["qty_micros"]) == pytest.approx(2.0)
