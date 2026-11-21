"""NIOS V2.8 -- Suite 43: temp-dir reclamation, CSRF/MCP seam hardening, saga double-entry
conservation, LLM base-URL normalization, and multi-thread WAL/ControlPlane restart safety.

Fully offline: connector_mode="OFFLINE_REPLAY", allow_network=False, probe=False and
NIOS_LLM_LIVE unset.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RELEASE = "v4.8.2-V2.8"
UNITS = 1_000_000
OPERATOR = {"username": "sovereign", "password": "correct-horse-battery", "live_pin": "7314"}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def offline_llm_environment(monkeypatch: pytest.MonkeyPatch):
    """A live LLM flag would open a socket; the suite must never carry one."""

    monkeypatch.delenv("NIOS_LLM_LIVE", raising=False)
    yield
    assert "NIOS_LLM_LIVE" not in os.environ


@pytest.fixture()
def runtime(tmp_path):
    from core.orchestrator import NIOSCoreOrchestrator

    workspace = tmp_path / "workspace"
    vault = tmp_path / "vault"
    workspace.mkdir(parents=True, exist_ok=True)
    vault.mkdir(parents=True, exist_ok=True)
    instance = NIOSCoreOrchestrator(
        workspace=workspace, key_vault_root=vault, clean_slate=True
    )
    try:
        yield instance
    finally:
        try:
            instance.control.reset_workspace()
        except Exception:
            pass
        closer = getattr(instance, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass


@pytest.fixture()
def ledger():
    """The canonical four-silo integer-micro book (no database, no probe)."""

    from core.schemas import VaultName
    from ring0_vault.ibor.ledger_outbox import IBORLedger, LedgerStore
    from ring0_vault.silos.crypto_wallet_sweep import CRYPTO_SILO

    store = LedgerStore(in_memory=True, probe=False)
    book = IBORLedger(store, silos=[CRYPTO_SILO, "US_IBKR", "INDIA_ZERODHA_DHAN", "FX_MT5"])
    book.open_silo(CRYPTO_SILO, funding_micros=1_000_000_000)
    book.fund_vault(CRYPTO_SILO, VaultName.SPINAL_SCALPER, 100_000_000)
    book.open_silo("US_IBKR", funding_micros=1_000_000_000)
    book.fund_vault("US_IBKR", VaultName.RESERVE_YIELD, 400_000_000)
    book.open_silo("INDIA_ZERODHA_DHAN", funding_micros=500_000_000)
    book.fund_vault("INDIA_ZERODHA_DHAN", VaultName.RESERVE_YIELD, 200_000_000)
    book.open_silo("FX_MT5", funding_micros=200_000_000)
    try:
        yield book
    finally:
        book.close()


@pytest.fixture()
def journal(tmp_path):
    from ring0_vault.ibor.state_journal import AtomicStateJournal

    return AtomicStateJournal(tmp_path / "suite43_state.json")


@pytest.fixture()
def coordinator(ledger, journal):
    from ring0_vault.ibor.ledger_outbox import CrashAtomicOutbox, DynamicFundSplitEngine
    from ring0_vault.ibor.profit_split_saga import ProfitSplitSagaCoordinator
    from ring0_vault.kernel.firewalls_and_oms import OrderSigner
    from ring0_vault.silos.crypto_wallet_sweep import CryptoWalletSweeper
    from ring0_vault.silos.virtual_margin_quota import VirtualMarginQuotaEngine

    sweeper = CryptoWalletSweeper(
        ledger,
        outbox=CrashAtomicOutbox(ledger),
        signer=OrderSigner(),
        allow_network=False,
    )
    return ProfitSplitSagaCoordinator(
        ledger=ledger,
        journal=journal,
        split_engine=DynamicFundSplitEngine(ledger),
        sweeper=sweeper,
        quota_engine=VirtualMarginQuotaEngine(ledger),
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def balances(ledger, silo: str) -> dict[str, int]:
    """Every addressable account of one silo, frozen as integer micros."""

    return {code: int(row["balance"]) for code, row in ledger.book(silo).items()}


def nonzero(snapshot: dict[str, int]) -> dict[str, int]:
    """Drop zero balances: an account opened at 0 equals one never opened."""

    return {code: amount for code, amount in snapshot.items() if amount}


class StubASGIApp:
    """Minimal downstream app that records exactly what the guard forwarded."""

    def __init__(self, *, read_body: bool = True) -> None:
        self.calls = 0
        self.bodies: list[bytes] = []
        self.scopes: list[dict] = []
        self._read_body = bool(read_body)

    async def __call__(self, scope, receive, send) -> None:
        self.calls += 1
        self.scopes.append(scope)
        if self._read_body:
            body = b""
            while True:
                message = await receive()
                body += message.get("body", b"") or b""
                if not message.get("more_body", False):
                    break
            self.bodies.append(body)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok":true}'})


def drive(
    middleware,
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    chunks: list[dict],
) -> tuple[list[dict], int, dict]:
    """Run one request through a pure-ASGI middleware and collect the result."""

    sent: list[dict] = []
    pending = list(chunks)
    calls = {"receive": 0}

    async def receive():
        calls["receive"] += 1
        if pending:
            return pending.pop(0)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (key.encode("latin-1"), value.encode("latin-1"))
            for key, value in headers.items()
        ],
        "client": ("127.0.0.1", 51_000),
        "server": ("testserver", 80),
    }
    asyncio.run(middleware(scope, receive, send))
    return sent, calls["receive"], scope


def response_status(sent: list[dict]) -> int | None:
    for message in sent:
        if message["type"] == "http.response.start":
            return int(message["status"])
    return None


def response_json(sent: list[dict]) -> dict:
    for message in sent:
        if message["type"] == "http.response.body":
            payload = message.get("body", b"") or b""
            return json.loads(payload.decode("utf-8")) if payload else {}
    return {}


# ---------------------------------------------------------------------------
# PART 1 -- temp-dir reclamation
# ---------------------------------------------------------------------------


def test_remove_tree_reclaims_missing_read_only_and_file_targets(tmp_path) -> None:
    """A scratch delete must never raise and must report the truth: is it gone?

    Windows is the reason this module exists: a read-only entry aborts a plain
    ``shutil.rmtree`` walk, and a locked one fails with ``WinError 32``.  The
    bounded retry ladder has to absorb both without turning a best-effort cleanup
    into an exception on the way out of a request handler or interpreter shutdown.
    """

    from core.temp_cleanup import remove_tree

    assert remove_tree(tmp_path / "never-existed") is True

    tree = tmp_path / "read-only-tree"
    (tree / "nested").mkdir(parents=True)
    locked = tree / "nested" / "locked.bin"
    locked.write_bytes(b"read-only")
    os.chmod(locked, stat.S_IREAD)
    try:
        assert remove_tree(tree) is True
        assert not tree.exists()
    finally:
        if tree.exists():  # pragma: no cover - only on a genuinely failed unlink
            os.chmod(locked, stat.S_IWRITE)
            remove_tree(tree)

    single = tmp_path / "single.bin"
    single.write_bytes(b"payload")
    assert remove_tree(single) is True
    assert not single.exists()
    # Idempotent by contract: an already-reclaimed path is still ``True``.
    assert remove_tree(single) is True


def test_mint_and_spawn_temp_dirs_are_reclaimed_and_unregistered() -> None:
    """``spawn_temp_dir`` owns its directory; ``mint_temp_dir`` hands ownership on.

    The registry is the atexit safety net, so its semantics have to be exact:
    ``unregister`` means "the caller keeps this", and ``cleanup_registered``
    drains everything still owned and reports how many paths it actually removed.
    """

    from core import temp_cleanup

    assert set(temp_cleanup.__all__) == {
        "cleanup_registered",
        "mint_temp_dir",
        "register",
        "remove_tree",
        "spawn_temp_dir",
        "unregister",
    }
    assert temp_cleanup.MAX_BACKOFF_S == 0.5

    # -- a context-manager exit on the exception path still reclaims the tree --
    scratch = None
    with pytest.raises(RuntimeError, match="suite-43"):
        with temp_cleanup.spawn_temp_dir("nios-suite43-spawn-") as scratch:
            (scratch / "payload.bin").write_bytes(b"x")
            raise RuntimeError("suite-43 boom")
    assert scratch is not None
    assert not scratch.exists()
    # Recreating the same path proves the spawn left the registry: a still
    # registered path would be deleted by the drain below.
    scratch.mkdir()
    try:
        temp_cleanup.cleanup_registered()
        assert scratch.is_dir()
    finally:
        temp_cleanup.remove_tree(scratch)

    # -- minted under the platform temp root, and unregister means "keep" ------
    temp_root = Path(tempfile.gettempdir())
    kept = temp_cleanup.mint_temp_dir("nios-suite43-kept-")
    assert kept.is_dir()
    assert kept.parent == temp_root
    temp_cleanup.unregister(kept)
    try:
        temp_cleanup.cleanup_registered()
        assert kept.is_dir()
    finally:
        temp_cleanup.remove_tree(kept)
    assert not kept.exists()

    # -- a still-registered mint is drained and counted ------------------------
    minted = temp_cleanup.mint_temp_dir("nios-suite43-minted-")
    try:
        assert minted.is_dir()
        assert temp_cleanup.cleanup_registered() >= 1
        assert not minted.exists()
    finally:
        temp_cleanup.remove_tree(minted)


def test_orchestrator_reclaims_only_a_workspace_it_minted(tmp_path) -> None:
    """A self-minted ``nios-e2e-*`` workspace dies with the runtime; yours does not.

    The delete belongs in ``close()`` (every SQLite / DuckDB / NATS handle inside
    has just been released) and never in ``__init__``, and an operator-supplied
    directory is never ours to remove.
    """

    from core.orchestrator import NIOSCoreOrchestrator

    owned = NIOSCoreOrchestrator()
    minted = Path(owned.workspace)
    try:
        assert owned._owns_workspace is True
        assert minted.is_dir()
        assert minted.name.startswith("nios-e2e-")
    finally:
        owned.close()
        owned.close()  # idempotent by contract
    assert not minted.exists()

    workspace = tmp_path / "workspace"
    vault = tmp_path / "vault"
    workspace.mkdir(parents=True)
    vault.mkdir(parents=True)
    explicit = NIOSCoreOrchestrator(workspace=workspace, key_vault_root=vault, clean_slate=True)
    try:
        assert explicit._owns_workspace is False
        assert Path(explicit.workspace) == workspace
    finally:
        try:
            explicit.control.reset_workspace()
        except Exception:
            pass
        explicit.close()
    assert workspace.is_dir()


def test_format_temporary_replica_never_deletes_a_caller_directory(tmp_path) -> None:
    """Ownership is per-caller: a supplied directory outlives the formatting call.

    ``directory=None`` is the provisioner's own scratch space (minted through
    ``core.temp_cleanup``, because a leaked TigerBeetle data file is gigabytes);
    an explicit ``directory`` belongs to the caller and its replica file must
    still exist when the call returns.
    """

    from core.temp_cleanup import remove_tree, unregister
    from ring0_vault.ibor.tb_pg_provisioner import (
        TigerBeetlePG16Provisioner,
        TigerBeetleReplicaManager,
    )

    # A file that exists but cannot be executed keeps a host-installed TigerBeetle
    # binary out of the test: the provisioner then falls back to its deterministic
    # 64 KiB emulated artifact instead of formatting a ~1 GiB live replica.
    stub_binary = tmp_path / "tigerbeetle-stub.exe"
    stub_binary.write_bytes(b"nios-suite43-not-a-real-binary")
    manager = TigerBeetleReplicaManager(binary_path=stub_binary)
    assert manager.probe.executable is False
    provisioner = TigerBeetlePG16Provisioner(replica_manager=manager)

    caller_dir = tmp_path / "caller-owned"
    caller_dir.mkdir()
    keeper = caller_dir / "keep.txt"
    keeper.write_text("caller data", encoding="utf-8")

    result = provisioner.format_temporary_replica(caller_dir)
    assert result.formatted is True
    assert result.emulated is True
    assert Path(result.path).parent == caller_dir
    assert Path(result.path).exists()
    assert Path(result.path).stat().st_size == 64 * 1024
    assert caller_dir.is_dir()
    assert keeper.read_text(encoding="utf-8") == "caller data"

    owned = provisioner.format_temporary_replica()
    owned_dir = Path(owned.path).parent
    try:
        assert owned_dir.name.startswith("nios-tb-")
        assert owned_dir.parent == Path(tempfile.gettempdir())
        assert Path(owned.path).exists()
    finally:
        remove_tree(owned_dir)
        unregister(owned_dir)
    assert not owned_dir.exists()


# ---------------------------------------------------------------------------
# PART 2 -- the CSRF / MCP seam
# ---------------------------------------------------------------------------


def test_mcp_killswitch_body_forwards_intact_only_with_a_valid_csrf_token() -> None:
    """The guard buffers a chunked kill-switch body, then either forwards or stops.

    ``/mcp/call`` is CSRF-exempt for *read-only* traffic, so the body has to be
    inspected before the exemption is granted.  A multi-frame body must reach the
    route byte-identical (it is replayed once, in full), and the same request
    without the double-submit header must never reach the route at all.
    """

    from ring3_cockpit.gateway.v2_1_control import (
        CSRF_HEADER,
        MCP_CALL_PATH,
        MCP_KILLSWITCH_TOOL,
        NiosCsrfASGIMiddleware,
        csrf_token_for,
    )

    session = "suite43-session-token"
    token = csrf_token_for(session)
    assert token == csrf_token_for(session)
    assert len(token) == 32
    assert token != csrf_token_for("another-session")

    payload = json.dumps(
        {"tool": MCP_KILLSWITCH_TOOL, "arguments": {"reason": "suite-43 drill"}}
    ).encode("utf-8")
    chunks = [
        {"type": "http.request", "body": payload[:9], "more_body": True},
        {"type": "http.request", "body": payload[9:23], "more_body": True},
        {"type": "http.request", "body": payload[23:], "more_body": False},
    ]
    cookie = {"cookie": f"nios_session={session}"}

    # (a) valid token -> the app sees the whole body, once, unchanged.
    forwarded = StubASGIApp()
    sent, receives, _scope = drive(
        NiosCsrfASGIMiddleware(forwarded),
        method="POST",
        path=MCP_CALL_PATH,
        headers={**cookie, CSRF_HEADER.lower(): token},
        chunks=chunks,
    )
    assert response_status(sent) == 200
    assert forwarded.calls == 1
    assert forwarded.bodies == [payload]
    assert receives == 3
    assert response_json(sent) == {"ok": True}

    # (b) the identical request without the header is refused before the app.
    blocked_app = StubASGIApp()
    blocked, _receives, _scope = drive(
        NiosCsrfASGIMiddleware(blocked_app),
        method="POST",
        path=MCP_CALL_PATH,
        headers=dict(cookie),
        chunks=chunks,
    )
    assert response_status(blocked) == 403
    detail = response_json(blocked)
    assert detail["detail"] == "CSRF_TOKEN_MISSING_OR_INVALID"
    assert detail["csrf_header"] == CSRF_HEADER
    assert blocked_app.calls == 0

    # A wrong token is treated exactly like a missing one.
    wrong_app = StubASGIApp()
    wrong, _receives, _scope = drive(
        NiosCsrfASGIMiddleware(wrong_app),
        method="POST",
        path=MCP_CALL_PATH,
        headers={**cookie, CSRF_HEADER.lower(): "0" * 32},
        chunks=chunks,
    )
    assert response_status(wrong) == 403
    assert wrong_app.calls == 0


def test_mcp_call_fails_closed_on_a_malformed_body_and_a_body_over_the_limit() -> None:
    """Only a parseable, non-kill-switch object may ride the read-only exemption.

    A body the guard cannot read is a body it cannot clear, so a malformed or
    non-object payload keeps the CSRF requirement (fail closed, never passthrough).
    A body past the 64 KiB ceiling is refused with ``413`` *before* the offending
    frame is retained: the guard is a CSRF gate, not a body sink.
    """

    from ring3_cockpit.gateway.v2_1_control import (
        MCP_CALL_BODY_LIMIT,
        MCP_CALL_PATH,
        NiosCsrfASGIMiddleware,
    )

    cookie = {"cookie": "nios_session=suite43-session-token"}

    for malformed in (b"{not json", b"[1,2,3]", b"", b'"just-a-string"'):
        app = StubASGIApp()
        sent, _receives, _scope = drive(
            NiosCsrfASGIMiddleware(app),
            method="POST",
            path=MCP_CALL_PATH,
            headers=dict(cookie),
            chunks=[{"type": "http.request", "body": malformed, "more_body": False}],
        )
        assert response_status(sent) == 403, malformed
        assert response_json(sent)["detail"] == "CSRF_TOKEN_MISSING_OR_INVALID"
        assert app.calls == 0, malformed

    oversized = b"x" * (MCP_CALL_BODY_LIMIT + 1)
    over_app = StubASGIApp()
    over, receives, _scope = drive(
        NiosCsrfASGIMiddleware(over_app),
        method="POST",
        path=MCP_CALL_PATH,
        headers=dict(cookie),
        chunks=[{"type": "http.request", "body": oversized, "more_body": True}],
    )
    assert response_status(over) == 413
    assert response_json(over) == {
        "detail": "PAYLOAD_TOO_LARGE",
        "limit": MCP_CALL_BODY_LIMIT,
    }
    assert over_app.calls == 0
    # The guard abandons the read at the ceiling instead of draining the stream.
    assert receives == 1

    # A read-only tool on the exempt path still crosses the cookie transport.
    readonly_app = StubASGIApp()
    readonly_body = json.dumps({"tool": "cockpit_status", "arguments": {}}).encode("utf-8")
    readonly, _receives, _scope = drive(
        NiosCsrfASGIMiddleware(readonly_app),
        method="POST",
        path=MCP_CALL_PATH,
        headers=dict(cookie),
        chunks=[{"type": "http.request", "body": readonly_body, "more_body": False}],
    )
    assert response_status(readonly) == 200
    assert readonly_app.bodies == [readonly_body]


def test_sse_get_crosses_the_guard_without_touching_the_receive_channel() -> None:
    """A safe verb must return before the first ``receive()`` call.

    ``@app.middleware("http")`` compiles to ``BaseHTTPMiddleware``, which pumps a
    response through a task group and stalls an event stream.  The pure-ASGI guard
    exists to forward the channels untouched, so a ``GET`` on the SSE route has to
    reach the app with the *identical* scope and a receive that was never called.
    """

    from ring3_cockpit.gateway.v2_1_control import NiosCsrfASGIMiddleware

    stream = StubASGIApp(read_body=False)
    sent, receives, scope = drive(
        NiosCsrfASGIMiddleware(stream),
        method="GET",
        path="/api/v2/stream",
        headers={
            "cookie": "nios_session=suite43-session-token",
            "accept": "text/event-stream",
        },
        chunks=[],
    )
    assert receives == 0
    assert stream.calls == 1
    assert stream.scopes[0] is scope
    # Exactly the stub's two frames: the guard emitted nothing of its own.
    assert response_status(sent) == 200
    assert len(sent) == 2


def test_the_csrf_guard_is_installed_on_the_app_and_blocks_a_cookie_killswitch(runtime) -> None:
    """``register_v2_1_routes`` must attach the pure-ASGI guard to the real app.

    Driving the class in isolation proves the logic; this proves the wiring -- a
    cookie-authenticated kill switch is refused before Ring 0 sees it, while a
    read-only tool on the same exempt path still answers.
    """

    from fastapi.testclient import TestClient

    from ring3_cockpit.gateway.control_plane import create_app
    from ring3_cockpit.gateway.v2_1_control import (
        CSRF_HEADER,
        MCP_CALL_PATH,
        MCP_KILLSWITCH_TOOL,
    )

    with TestClient(create_app(runtime.control)) as client:
        created = client.post("/api/v2/auth/setup", json=OPERATOR)
        assert created.status_code == 200, created.text
        token = created.json()["token"]
        assert token

        # ``setup`` and the paper portal both set the ``HttpOnly`` cookie; the
        # portal login re-mints the token this client keeps echoing.
        login = client.post(
            "/api/v2/auth/login/paper",
            json={"username": OPERATOR["username"], "password": OPERATOR["password"]},
        )
        assert login.status_code == 200, login.text
        token = login.json()["token"]
        assert client.cookies.get("nios_session") == token

        blocked = client.post(
            MCP_CALL_PATH, json={"tool": MCP_KILLSWITCH_TOOL, "arguments": {}}
        )
        assert blocked.status_code == 403, blocked.text
        assert blocked.json()["detail"] == "CSRF_TOKEN_MISSING_OR_INVALID"
        assert blocked.json()["csrf_header"] == CSRF_HEADER

        readonly = client.post(
            MCP_CALL_PATH, json={"tool": "cockpit_status", "arguments": {}}
        )
        assert readonly.status_code != 403, readonly.text


# ---------------------------------------------------------------------------
# PART 3 -- trade-close saga double-entry conservation
# ---------------------------------------------------------------------------


def test_winning_crypto_close_sweeps_custody_and_compensation_conserves_value(
    coordinator, ledger, journal
) -> None:
    """Escrow -> split -> custody sweep, then a compensation that conserves the book.

    Value is asserted twice.  After the close the gross P&L lives in the four
    vault legs (plus the statutory bucket) and the silo total is unchanged: the
    saga converts, it never mints.  After ``compensate`` the split and the
    statutory escrow are reversed leg by leg, while the committed venue transfer
    is only *recorded* (``VOID_SWEEP_TRANSFER`` is left for the read-only
    reconciler), so ``CASH`` returns to its pre-close value minus exactly the swept
    amount, which now sits in ``ReserveYield``.  The book-wide total is restored to
    the micro, and a second compensation is a no-op.
    """

    from ring0_vault.ibor.ledger_outbox import TAX_ESCROW_ACCOUNT
    from ring0_vault.ibor.profit_split_saga import SAGA_JOURNAL_KEY, SAGA_STAGES
    from ring0_vault.ibor.state_journal import AtomicStateJournal
    from ring0_vault.silos.crypto_wallet_sweep import CRYPTO_SILO

    ledger.fund_cash(CRYPTO_SILO, 50_000_000)
    before = balances(ledger, CRYPTO_SILO)
    gross = 10 * UNITS
    notional = 100 * UNITS

    saga = coordinator.run_trade_close(
        silo=CRYPTO_SILO,
        symbol="BTC/USDT",
        gross_pnl_micros=gross,
        notional_micros=notional,
        side="SELL",
        mission_id="",
    )

    # -- the checkpoint ladder runs in order and terminates -------------------
    assert saga["state"] == "COMPLETED"
    assert saga["reason"] == "TRADE_CLOSE_SAGA_SEALED"
    assert [row["stage"] for row in saga["stages"]] == list(SAGA_STAGES)
    assert [row["status"] for row in saga["stages"]][:3] == [
        "BOOKED",
        "APPLIED",
        "COMMITTED",
    ]
    assert saga["progress_pct"] == 100.0
    assert len(saga["saga_sha256"]) == 64

    # -- integer-micro conservation, to the last micro ------------------------
    assert saga["statutory_cost_micros"] > 0
    assert saga["realized_net_micros"] == gross - saga["statutory_cost_micros"]
    split = saga["split"]
    assert split["splits_sum_micros"] == saga["realized_net_micros"]
    assert split["applied"] is True
    assert split["cross_border_wire_bps"] == 0.0
    assert (
        int(ledger.balance(CRYPTO_SILO, TAX_ESCROW_ACCOUNT))
        == split["tax_escrow_micros"]
    )
    assert split["tax_escrow_micros"] > 0

    # -- the custody move is physical, signed and UMFUTURE_MAIN -> SPOT -------
    sweep = saga["sweep"]
    assert sweep is not None and sweep["accepted"] is True, sweep
    assert sweep["amount_micros"] == split["reserve_micros"]
    assert sweep["from_wallet"] == "UMFUTURE_MAIN"
    assert sweep["to_wallet"] == "SPOT"
    assert sweep["transfer_type"] == 2
    assert sweep["signature_present"] is True
    assert saga["liquidity_available_at_utc_ns"] > 0
    # A crypto close has no regulated margin surface to lock.
    assert saga["reserve_lock"] is None
    assert saga["cross_border_wire_bps"] == 0.0
    assert ledger.invariant_report()["holds"] is True

    after = balances(ledger, CRYPTO_SILO)
    # The book converts gross P&L into its legs; it never mints or burns value.
    assert sum(after.values()) == sum(before.values())
    # ``ReserveYield`` holds the split's reserve leg *and* the custody transfer.
    assert after["ReserveYield"] == (
        before.get("ReserveYield", 0)
        + split["reserve_micros"]
        + sweep["amount_micros"]
    )
    assert after["CASH"] == before["CASH"] - sweep["amount_micros"]

    # -- durability: the sealed record is in the journal, not only in RAM -----
    assert coordinator.status()["persist_errors"] == 0
    rows = AtomicStateJournal(journal.path).load()[SAGA_JOURNAL_KEY]
    assert [row["saga_id"] for row in rows] == [saga["saga_id"]]
    assert rows[0]["state"] == "COMPLETED"

    # -- compensation reverses the ledger and the venue sweep -----------------
    undone = coordinator.compensate(saga["saga_id"])
    # V2.8 Pass 1: the split legs are Ring 0's to reverse, and the committed
    # venue sweep is reversed only through the venue's own inverse transfer.
    # ``COMPENSATED`` is therefore reachable *only* because the inverse posted.
    assert undone["state"] == "COMPENSATED", undone["state"]
    assert str(undone["reason"]).startswith("COMPENSATED:")
    detail = undone["stages"][-1]["detail"]
    assert detail["failures"] == [], detail["failures"]
    restored = balances(ledger, CRYPTO_SILO)
    swept = int(sweep["amount_micros"])
    assert int(ledger.balance(CRYPTO_SILO, TAX_ESCROW_ACCOUNT)) == before.get(
        TAX_ESCROW_ACCOUNT, 0
    )
    assert restored["CASH"] == before["CASH"]
    assert restored["ReserveYield"] == before.get("ReserveYield", 0)
    for code in (
        "LongTermCompounder",
        "TacticalSwing",
        "SpinalScalper",
        "FEE_TAX_ACCRUAL",
        "REALIZED_PNL",
    ):
        assert restored[code] == before.get(code, 0), code
    assert sum(restored.values()) == sum(before.values())
    assert ledger.invariant_report()["holds"] is True
    assert any(
        marker.startswith("REVERSED_SWEEP_TRANSFER:")
        for marker in undone["rollbacks"]
    ), undone["rollbacks"]
    assert swept > 0

    replay = coordinator.compensate(saga["saga_id"])
    # A retried compensation is idempotent: still COMPENSATED, no double
    # reversal, and the book is byte-identical to the first attempt.
    assert replay["state"] == "COMPENSATED"
    assert balances(ledger, CRYPTO_SILO) == restored
    assert ledger.invariant_report()["holds"] is True


def test_compensating_an_unswept_close_restores_every_balance_exactly(
    coordinator, ledger
) -> None:
    """With no spare cash the sweep is voided, so compensation restores *every* account.

    ``CryptoWalletSweeper`` refuses to lock more than ``CASH`` can cover, and the
    saga refuses to fund a sweep out of the slice it just booked for itself.  The
    resulting ``NO_SWEEPABLE_CASH`` close is still COMPLETED, and because no venue
    transfer ever committed, compensation must return each account -- ``CASH`` and
    ``TAX_ESCROW`` included -- to its pre-close value, exactly.
    """

    from core.schemas import VaultName
    from ring0_vault.ibor.ledger_outbox import TAX_ESCROW_ACCOUNT
    from ring0_vault.silos.crypto_wallet_sweep import CASH_ACCOUNT, CRYPTO_SILO

    spare = int(ledger.available(CRYPTO_SILO, CASH_ACCOUNT))
    assert spare > 0
    ledger.fund_vault(CRYPTO_SILO, VaultName.SPINAL_SCALPER, spare)
    assert int(ledger.available(CRYPTO_SILO, CASH_ACCOUNT)) == 0

    before = balances(ledger, CRYPTO_SILO)
    saga = coordinator.run_trade_close(
        silo=CRYPTO_SILO,
        symbol="ETH/USDT",
        gross_pnl_micros=10 * UNITS,
        notional_micros=100 * UNITS,
        side="SELL",
    )

    assert saga["state"] == "COMPLETED"
    assert saga["sweep"]["accepted"] is False
    assert saga["sweep"]["reason"] == "NO_SWEEPABLE_CASH"
    assert saga["stages"][2]["status"] == "VOIDED"
    assert saga["split"]["splits_sum_micros"] == saga["realized_net_micros"]
    assert int(ledger.balance(CRYPTO_SILO, TAX_ESCROW_ACCOUNT)) > 0
    assert ledger.invariant_report()["holds"] is True

    undone = coordinator.compensate(saga["saga_id"])
    assert undone["state"] == "COMPENSATED"
    assert undone["stages"][-1]["detail"]["failures"] == []
    assert nonzero(balances(ledger, CRYPTO_SILO)) == nonzero(before)
    assert ledger.invariant_report()["holds"] is True

    coordinator.compensate(saga["saga_id"])
    assert nonzero(balances(ledger, CRYPTO_SILO)) == nonzero(before)


def test_regulated_and_losing_closes_conserve_the_book(coordinator, ledger) -> None:
    """A regulated silo locks a *virtual* quota; a losing close only books its cost.

    Both are the same conservation contract as the crypto close, and neither may
    wire money: the India close issues a revocable ``VirtualMarginQuota``
    (``no_funds_moved``) and the losing close stops after ``COST_ESCROW`` because
    there is nothing to split, sweep or lock.
    """

    from ring0_vault.ibor.ledger_outbox import TAX_ESCROW_ACCOUNT
    from ring0_vault.ibor.profit_split_saga import SAGA_STAGES

    # -- a regulated winner ---------------------------------------------------
    india = "INDIA_ZERODHA_DHAN"
    before_india = balances(ledger, india)
    gross = 10 * UNITS
    winner = coordinator.run_trade_close(
        silo=india,
        symbol="RELIANCE",
        gross_pnl_micros=gross,
        notional_micros=100 * UNITS,
        side="SELL",
    )

    assert winner["state"] == "COMPLETED"
    assert [row["stage"] for row in winner["stages"]] == list(SAGA_STAGES)
    assert winner["stages"][2]["status"] == "NOT_APPLICABLE"
    assert winner["stages"][3]["status"] == "ISSUED"
    assert winner["sweep"] is None
    assert winner["cross_border_wire_bps"] == 0.0
    assert winner["statutory_cost_micros"] > 0
    assert winner["realized_net_micros"] == gross - winner["statutory_cost_micros"]
    assert winner["split"]["splits_sum_micros"] == winner["realized_net_micros"]
    assert (
        int(ledger.balance(india, TAX_ESCROW_ACCOUNT))
        == winner["split"]["tax_escrow_micros"]
    )

    lock = winner["reserve_lock"]
    assert isinstance(lock, dict) and lock["issued"] is True
    assert lock["amount_micros"] == winner["split"]["reserve_micros"] > 0
    assert lock["no_funds_moved"] is True
    assert lock["quota_id"]
    assert ledger.invariant_report()["holds"] is True
    after_india = balances(ledger, india)
    assert sum(after_india.values()) == sum(before_india.values())
    # A virtual lock moves no funds: CASH never budges on this path.
    assert after_india["CASH"] == before_india["CASH"]

    undone = coordinator.compensate(winner["saga_id"])
    assert undone["state"] == "COMPENSATED"
    assert undone["stages"][-1]["detail"]["failures"] == []
    assert nonzero(balances(ledger, india)) == nonzero(before_india)
    assert coordinator.quota_engine.status()["active_count"] == 0
    assert ledger.invariant_report()["holds"] is True

    # -- a loser ---------------------------------------------------------------
    usa = "US_IBKR"
    before_us = balances(ledger, usa)
    loser = coordinator.run_trade_close(
        silo=usa,
        symbol="NVDA",
        gross_pnl_micros=-5 * UNITS,
        notional_micros=50 * UNITS,
        side="BUY",
    )

    assert loser["state"] == "LOSS_RECORDED"
    assert loser["reason"] == "NON_POSITIVE_REALIZED"
    assert [row["stage"] for row in loser["stages"]] == ["COST_ESCROW", "COMPLETED"]
    assert loser["stages"][1]["status"] == "NO_PROFIT"
    assert loser["progress_pct"] == 100.0
    assert len(loser["saga_sha256"]) == 64
    assert loser["statutory_cost_micros"] > 0
    assert loser["realized_net_micros"] == (
        loser["gross_pnl_micros"] - loser["statutory_cost_micros"]
    )
    assert loser["realized_net_micros"] < 0
    # Nothing to split, sweep or lock: inventing one would invent capital.
    assert loser["split"] is None
    assert loser["sweep"] is None
    assert loser["reserve_lock"] is None
    assert int(ledger.balance(usa, TAX_ESCROW_ACCOUNT)) == 0
    assert int(ledger.balance(usa, "FEE_TAX_ACCRUAL")) == loser["statutory_cost_micros"]
    after_us = balances(ledger, usa)
    assert sum(after_us.values()) == sum(before_us.values())
    assert ledger.invariant_report()["holds"] is True

    # The statutory drag is reversible even though the close stopped early.
    reverted = coordinator.compensate(loser["saga_id"])
    assert reverted["state"] == "COMPENSATED"
    assert nonzero(balances(ledger, usa)) == nonzero(before_us)
    assert ledger.invariant_report()["holds"] is True


# ---------------------------------------------------------------------------
# PART 4 -- LLM base-URL normalization
# ---------------------------------------------------------------------------


def test_normalize_base_url_maps_every_spelling_to_one_completion_endpoint() -> None:
    """An operator may paste a root, a slash-terminated root, or the endpoint itself.

    All of them have to resolve to exactly one ``/chat/completions``; the root is
    the same URL with the known endpoint suffix stripped, and ``models`` appends
    ``/models`` exactly once.
    """

    from core.llm_transport import normalize_base_url

    expected = {
        "https://gw/v1": (
            "https://gw/v1",
            "https://gw/v1/chat/completions",
            "https://gw/v1/models",
        ),
        "https://gw/v1/": (
            "https://gw/v1",
            "https://gw/v1/chat/completions",
            "https://gw/v1/models",
        ),
        "https://gw/v1/chat/completions": (
            "https://gw/v1",
            "https://gw/v1/chat/completions",
            "https://gw/v1/models",
        ),
        "https://gw/v1/chat/completions/": (
            "https://gw/v1",
            "https://gw/v1/chat/completions",
            "https://gw/v1/models",
        ),
        "https://gw/v1/models": (
            "https://gw/v1",
            "https://gw/v1/chat/completions",
            "https://gw/v1/models",
        ),
        "https://gw": (
            "https://gw",
            "https://gw/chat/completions",
            "https://gw/models",
        ),
    }
    for raw, trio in expected.items():
        assert normalize_base_url(raw) == trio, raw
        root, completion, models = normalize_base_url(raw)
        assert completion == f"{root}/chat/completions"
        assert completion.count("/chat/completions") == 1
        assert models == f"{root}/models"
        assert models.count("/models") == 1

    assert normalize_base_url("") == ("", "", "")
    # A provider-specific suffix that is not an endpoint is preserved verbatim.
    root, completion, _models = normalize_base_url(
        "https://generativelanguage.googleapis.com/v1beta/openai"
    )
    assert root == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert completion == f"{root}/chat/completions"


def test_prepare_routes_a_pasted_endpoint_to_exactly_one_completion_path() -> None:
    """``_prepare`` and the wire call must agree on the completion URL.

    A base URL that already names ``/chat/completions`` is the endpoint, not a
    root: appending blindly sends ``.../chat/completions/chat/completions``.  The
    injected ``MockTransport`` records the URL that actually left the pool, so the
    prepared URL and the requested URL are proven identical for all three spellings.
    """

    import httpx

    from core.llm_transport import LLMHttp2TransportPool, LLMProviderSpec

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "model": "hy4-flash-free",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    for base_url in ("https://gw/v1", "https://gw/v1/", "https://gw/v1/chat/completions"):
        spec = LLMProviderSpec(
            name="gw",
            system=2,
            kind="openai",
            model="hy4-flash-free",
            base_url=base_url,
            local=True,
        )
        pool = LLMHttp2TransportPool(
            providers=[spec], transport=httpx.MockTransport(handler)
        )
        try:
            method, url, headers, payload = pool._prepare(
                spec,
                "ping",
                max_tokens=8,
                reasoning_effort="low",
                temperature=0.0,
            )
            assert method == "POST"
            assert url == "https://gw/v1/chat/completions", base_url
            assert url.count("/chat/completions") == 1, base_url
            assert headers["content-type"] == "application/json"
            assert payload["model"] == "hy4-flash-free"
            assert payload["max_tokens"] == 8

            completion = pool.complete("gw", "ping", max_tokens=8)
            assert completion.text == "ok"
            assert completion.provider == "gw"
            assert seen[-1] == url
        finally:
            pool.close()

    assert seen == ["https://gw/v1/chat/completions"] * 3


def test_completion_text_and_instinct_model_lock_fail_closed() -> None:
    """Reasoning-only replies are readable; a foreign model id is not.

    ``hy4-flash-free`` often answers with an empty ``content`` and the payload in
    ``reasoning_content``, wrapped in a Markdown fence.  The transport must read
    that, must never raise on a malformed body, and must refuse to mint an
    instinct from a model that was not the one dispatched.
    """

    from core.llm_transport import (
        ProviderUnavailable,
        extract_completion_text,
        parse_instinct_response,
    )

    answer = '{"mode": "LONG_ONLY", "target_bps": 4.5, "stop_bps": 2.5, "confidence": 0.7}'
    reasoning_only = {
        "model": "hy4-flash-free",
        "choices": [{"message": {"content": "", "reasoning_content": answer}}],
    }
    assert extract_completion_text(reasoning_only) == answer

    fenced = {"choices": [{"message": {"content": f"```json\n{answer}\n```"}}]}
    assert extract_completion_text(fenced) == answer

    # Content wins when it is real, and ``text`` blocks are flattened.
    assert extract_completion_text(
        {"choices": [{"message": {"content": "plain", "reasoning_content": "ignored"}}]}
    ) == "plain"
    assert extract_completion_text(
        {"choices": [{"text": [{"type": "text", "text": "blocks"}]}]}
    ) == "blocks"

    # A parser never raises at the transport edge.
    assert extract_completion_text(None) == ""
    assert extract_completion_text({}) == ""
    assert extract_completion_text({"choices": []}) == ""
    assert extract_completion_text({"choices": "not-a-list"}) == ""

    parsed = parse_instinct_response(answer, model="hy4-flash-free")
    assert parsed["mode"] == "LONG_ONLY"
    assert parsed["target_bps"] == 4.5
    assert parsed["stop_bps"] == 2.5
    assert parsed["confidence"] == 0.7

    # An empty ``text`` is filled from the reasoning-only body, fence unwrapped.
    from_reasoning = parse_instinct_response("", raw=reasoning_only)
    assert from_reasoning["mode"] == "LONG_ONLY"

    with pytest.raises(ProviderUnavailable) as explicit:
        parse_instinct_response(answer, model="gpt-4o")
    assert getattr(explicit.value, "code", "") == "MODEL_NOT_ALLOWED"

    with pytest.raises(ProviderUnavailable) as from_payload:
        parse_instinct_response(answer, raw={"model": "gpt-4o"})
    assert getattr(from_payload.value, "code", "") == "MODEL_NOT_ALLOWED"

    with pytest.raises(ProviderUnavailable) as from_body:
        parse_instinct_response(
            json.dumps({"model": "gpt-4o", "mode": "LONG_ONLY"}), model="hy4-flash-free"
        )
    assert getattr(from_body.value, "code", "") == "MODEL_NOT_ALLOWED"


# ---------------------------------------------------------------------------
# PART 5 -- multi-thread WAL writes and restart rehydration
# ---------------------------------------------------------------------------


def test_multithread_writes_and_restart_rehydration(tmp_path) -> None:
    """Eight cookie+CSRF workers write through one app, then a restart must remember.

    The control-plane journal is a ``BEGIN IMMEDIATE`` SQLite WAL: concurrent
    writers serialise on ``busy_timeout`` instead of failing late with
    ``SQLITE_BUSY``, and a persistence failure is counted rather than swallowed.
    A second ``clean_slate=False`` runtime on the same workspace must rehydrate
    every alert and logbook row the first boot wrote, with the database still
    reporting ``integrity=ok`` and ``journal_mode=wal``.
    """

    from fastapi.testclient import TestClient

    from core.orchestrator import NIOSCoreOrchestrator
    from ring3_cockpit.gateway.control_plane import create_app
    from ring3_cockpit.gateway.v2_1_control import CSRF_HEADER, csrf_token_for

    workspace = tmp_path / "workspace"
    vault = tmp_path / "vault"
    workspace.mkdir(parents=True, exist_ok=True)
    vault.mkdir(parents=True, exist_ok=True)

    first = NIOSCoreOrchestrator(
        workspace=workspace, key_vault_root=vault, clean_slate=True
    )
    second = None
    workers = 8
    try:
        app = create_app(first.control)
        codes = {f"SUITE43_MT_{index}" for index in range(workers)}
        with TestClient(app) as client:
            created = client.post("/api/v2/auth/setup", json=OPERATOR)
            assert created.status_code == 200, created.text
            login = client.post(
                "/api/v2/auth/login/paper",
                json={"username": OPERATOR["username"], "password": OPERATOR["password"]},
            )
            assert login.status_code == 200, login.text
            assert login.json()["tier"] == "PAPER"
            token = login.json()["token"]
            client.cookies.set("nios_session", token)
            headers = {CSRF_HEADER: csrf_token_for(token)}

            results: list[tuple[int, int, int, int, str]] = []
            failures: list[str] = []
            lock = threading.Lock()

            def worker(index: int) -> None:
                local = TestClient(app)
                local.cookies.set("nios_session", token)
                try:
                    alert = local.post(
                        "/api/v2/alerts",
                        json={
                            "code": f"SUITE43_MT_{index}",
                            "severity": "WARNING",
                            "silo": "US_IBKR",
                            "message": f"suite 43 worker {index}",
                        },
                        headers=headers,
                    )
                    entry = local.post(
                        "/api/v2/control/logbook/entry",
                        json={
                            "silo": "US_IBKR",
                            "symbol": "NVDA",
                            "side": "LONG",
                            "entry_price": 100.0 + index,
                            "exit_price": 101.0 + index,
                            "quantity": 1.0,
                            "stop_loss": 99.0,
                            "setup_strategy": "suite43-mt",
                            "thesis": "suite 43",
                            "lessons_learned": "",
                        },
                        headers=headers,
                    )
                    status = local.get("/api/v2/status")
                    with lock:
                        results.append(
                            (
                                index,
                                alert.status_code,
                                entry.status_code,
                                status.status_code,
                                alert.text + entry.text + status.text,
                            )
                        )
                except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                    with lock:
                        failures.append(f"{index}: {type(exc).__name__}: {exc}")
                finally:
                    local.close()

            threads = [
                threading.Thread(target=worker, args=(index,), name=f"suite43-{index}")
                for index in range(workers)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120.0)

            assert failures == []
            assert len(results) == workers
            for index, alert_code, entry_code, status_code, text in sorted(results):
                assert alert_code == 200, (index, text[:300])
                assert entry_code == 200, (index, text[:300])
                assert status_code == 200, (index, text[:300])
                assert status_code < 500, (index, text[:300])
                assert "SQLITE_BUSY" not in text, index
                assert "database is locked" not in text, index

            # Durability accounting: nothing was swallowed and the book is sound.
            assert first.control.persist_errors == 0, first.control.last_persist_error
            assert getattr(first.ledger, "persist_errors", 0) == 0
            assert first.ledger.invariant_report()["holds"] is True

            listed = client.get("/api/v2/alerts").json()
            assert {row["code"] for row in listed["alerts"]} >= codes
            page = client.get("/api/v2/cockpit/logbook").json()
            assert page["counts"]["entries"] >= workers
            seed_codes = {row["code"] for row in listed["alerts"]}
            seed_entries = {row["entry_id"] for row in page["entries"]}

        first.close()

        # -- restart on the same workspace: the journal is the memory ---------
        second = NIOSCoreOrchestrator(
            workspace=workspace, key_vault_root=vault, clean_slate=False
        )
        assert second.control._journal_restored["logbook"] >= workers
        app2 = create_app(second.control)
        with TestClient(app2) as client2:
            login2 = client2.post(
                "/api/v2/auth/login/paper",
                json={"username": OPERATOR["username"], "password": OPERATOR["password"]},
            )
            assert login2.status_code == 200, login2.text
            token2 = login2.json()["token"]
            session_headers = {"X-NIOS-Session": token2}

            alerts2 = client2.get("/api/v2/alerts", headers=session_headers).json()
            assert {row["code"] for row in alerts2["alerts"]} >= seed_codes
            page2 = client2.get("/api/v2/cockpit/logbook", headers=session_headers).json()
            assert {row["entry_id"] for row in page2["entries"]} >= seed_entries

        stats = second.control.state_journal.store_stats()
        assert stats["storage"] == "sqlite-wal"
        assert Path(stats["path"]).is_file()
        if "integrity" in stats:
            assert stats["integrity"] == "ok"
        if "journal_mode" in stats:
            assert stats["journal_mode"] == "wal"
        assert second.control.persist_errors == 0
        assert second.ledger.invariant_report()["holds"] is True
    finally:
        for instance in (second, first):
            if instance is None:
                continue
            try:
                instance.control.reset_workspace()
            except Exception:
                pass
            try:
                instance.close()
            except Exception:
                pass
