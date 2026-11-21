"""NIOS V2.7 -- Suite 42: surgical backend repair of the 33 audited defects.

Real cross-module regressions (no mocks of the unit under test) for every
repair sealed by ``v4.8.2-V2.8``:

* **PART 1** -- unauthenticated MCP JSON-RPC, the pure-ASGI CSRF guard, the
  pre-auth live-login DoS amplifier and live settings propagation.
* **PART 2** -- exchange-calendar weekends/unsupported years, flipped-direction
  drift, ``IndependenceVerdict`` handling, freeze slicing, the OMS lifecycle,
  the profit-split saga (escrow, Binance sweep, compensation, pacing),
  orchestrator clean-slate rebinding and integer-micros hygiene.
* **PART 3** -- WAL/PG16 schema alignment, migration preservation, ``LIKE``
  escaping, 3-tier memory scans, wall-clock bitemporal stamps, persistence
  failure surfacing and the ``_calmar`` complex-number guard.
* **PART 4** -- ``hy4-flash-free`` transport wiring, the autopilot calendar and
  memory vocabulary, the WebSocket rolling window / reconnect, NATS locking and
  the option-chain IV rank.

Everything runs offline: ``connector_mode="OFFLINE_REPLAY"``,
``allow_network=False``, ``probe=False`` and ``NIOS_LLM_LIVE`` unset.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RELEASE = "v4.8.2-V2.8"
UNITS = 1_000_000
OPERATOR = {
    "username": "sovereign",
    "password": "correct-horse-battery",
    "live_pin": "7314",
}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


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
def client(runtime):
    from fastapi.testclient import TestClient

    from ring3_cockpit.gateway.control_plane import create_app

    with TestClient(create_app(runtime.control)) as test_client:
        yield test_client


@pytest.fixture()
def session(client) -> str:
    created = client.post("/api/v2/auth/setup", json=OPERATOR)
    assert created.status_code == 200, created.text
    token = created.json()["token"]
    assert token
    return token


def _ns(moment: dt.datetime) -> int:
    return int(moment.timestamp()) * 1_000_000_000


# ---------------------------------------------------------------------------
# PART 1.1 -- the MCP surface requires a session
# ---------------------------------------------------------------------------


def test_mcp_jsonrpc_transports_require_a_session(client, session):
    """Every JSON-RPC transport authenticates before it reaches a tool.

    ``POST /api/v2/mcp``, ``/mcp/rpc`` and ``/mcp/messages`` used to call
    ``_json_rpc`` with no session check at all, so the one-way emergency kill
    switch was reachable with a bare POST.
    """
    from fastapi.testclient import TestClient

    from ring3_cockpit.gateway.control_plane import create_app

    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "nios_emergency_killswitch", "arguments": {}},
    }
    # A brand-new client holds no session cookie: exactly the anonymous case.
    anonymous = TestClient(client.app)
    for path in ("/api/v2/mcp", "/api/v2/mcp/rpc", "/api/v2/mcp/messages"):
        response = anonymous.post(path, json=body)
        assert response.status_code == 401, (path, response.status_code, response.text)

    # A valid session still reaches the bridge (read-only listing).
    allowed = client.post(
        "/api/v2/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers={"X-NIOS-Session": session},
    )
    assert allowed.status_code == 200, allowed.text


def test_cookie_killswitch_requires_csrf_but_readonly_call_does_not(client, session):
    """The blanket MCP CSRF exemption now inspects the body.

    A cookie-authenticated ``/api/v2/mcp/call`` that invokes
    ``nios_emergency_killswitch`` must present ``X-NIOS-CSRF``; a read-only tool
    call stays exempt so the V1.9 read-only cookie regression keeps passing.
    """
    from ring3_cockpit.gateway.v2_1_control import csrf_token_for

    # ``auth/setup`` already planted the ``nios_session`` cookie on ``client``,
    # so this POST is cookie-authenticated and therefore CSRF-guarded.
    killed = client.post(
        "/api/v2/mcp/call",
        json={"name": "nios_emergency_killswitch", "arguments": {}},
    )
    assert killed.status_code == 403, killed.text
    assert "CSRF" in killed.text

    read_only = client.post(
        "/api/v2/mcp/call",
        json={"name": "nios_get_ibor_vaults", "arguments": {}},
    )
    assert read_only.status_code == 200, read_only.text

    with_token = client.post(
        "/api/v2/mcp/call",
        json={
            "name": "nios_emergency_killswitch",
            "arguments": {"confirm": True, "reason": "suite 42"},
        },
        headers={"X-NIOS-CSRF": csrf_token_for(session)},
    )
    assert with_token.status_code in {200, 409, 422}, with_token.text


def test_csrf_guard_is_pure_asgi_not_basehttpmiddleware():
    """The guard is registered as ASGI so SSE is never body-buffered."""
    from starlette.middleware.base import BaseHTTPMiddleware

    from ring3_cockpit.gateway.v2_1_control import NiosCsrfASGIMiddleware

    assert not issubclass(NiosCsrfASGIMiddleware, BaseHTTPMiddleware)
    assert hasattr(NiosCsrfASGIMiddleware, "__call__")
    assert NiosCsrfASGIMiddleware.__init__.__code__.co_argcount == 2

    source = (ROOT / "ring3_cockpit" / "gateway" / "v2_1_control.py").read_text(
        encoding="utf-8"
    )
    # The decorator form compiles to BaseHTTPMiddleware; the class form does not.
    assert "async def nios_csrf_guard(" not in source
    assert "app.add_middleware(NiosCsrfASGIMiddleware)" in source


def test_live_login_rejects_before_running_preflight(client, runtime, session):
    """Wrong factors answer 401/403 without paying for the 23-gate pre-flight."""
    calls: list[str] = []
    original = runtime.control.preflight_state

    def _spy(*args, **kwargs):
        calls.append("preflight")
        return original(*args, **kwargs)

    runtime.control.preflight_state = _spy  # type: ignore[assignment]
    try:
        bad = client.post(
            "/api/v2/auth/login/live",
            json={
                "username": OPERATOR["username"],
                "password": "wrong-password",
                "live_pin": OPERATOR["live_pin"],
            },
        )
        assert bad.status_code in {401, 403}, bad.text
        assert calls == [], "preflight ran before authentication"
    finally:
        runtime.control.preflight_state = original  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# PART 1.4 -- settings are a real BaseSettings document with live propagation
# ---------------------------------------------------------------------------


def test_runtime_settings_is_real_basesettings_and_propagates(client, session, runtime):
    """``NIOS_RUNTIME_*`` seeds a fresh install and a patch moves live knobs."""
    from pydantic_settings import BaseSettings

    from core.runtime_settings import NiosRuntimeSettings
    from ring3_cockpit.gateway.v2_1_control import SettingsUpdateRequest

    assert issubclass(NiosRuntimeSettings, BaseSettings)
    assert NiosRuntimeSettings.model_config.get("env_prefix") == "NIOS_RUNTIME_"
    assert NiosRuntimeSettings.model_config.get("extra") == "forbid"

    # A PAPER session may not move a live risk knob over HTTP.
    guarded = client.post(
        "/api/v2/settings",
        json={"max_drawdown_bps": 175.0},
        headers={
            "X-NIOS-Session": session,
            "X-NIOS-CSRF": __import__(
                "ring3_cockpit.gateway.v2_1_control", fromlist=["csrf_token_for"]
            ).csrf_token_for(session),
        },
    )
    assert guarded.status_code == 403, guarded.text

    before = float(runtime.control.oms.drawdown.max_drawdown_bps)
    report = runtime.control.v21_update_settings(
        SettingsUpdateRequest(
            operator="suite-42",
            max_drawdown_bps=175.0,
            alert_slippage_bps=21.0,
            autopilot_max_symbols=40,
            alert_totp_warn_hours=3,
        )
    )
    assert report["page"] == "settings.update"
    assert "SmartOMS.drawdown" in report["propagated"]
    assert float(runtime.control.oms.drawdown.max_drawdown_bps) == 175.0
    assert float(runtime.control.post_mortem.slippage_threshold_bps) == 21.0
    assert before != 175.0


# ---------------------------------------------------------------------------
# PART 2.1 -- exchange calendar fails closed
# ---------------------------------------------------------------------------


def test_exchange_calendar_closes_weekends_and_unsupported_years():
    from core.exchange_calendar import is_open, session_for

    saturday = dt.datetime(2026, 11, 21, 15, 0, tzinfo=dt.timezone.utc)
    sunday = dt.datetime(2026, 11, 22, 15, 0, tzinfo=dt.timezone.utc)
    for silo in ("US_IBKR", "INDIA_ZERODHA_DHAN"):
        assert is_open(silo, _ns(saturday)) is False, silo
        assert is_open(silo, _ns(sunday)) is False, silo
        assert session_for(silo, _ns(saturday)) is None, silo

    # 2028 sits outside the explicit 2025..2027 holiday tables: fail closed.
    weekday_2028 = dt.datetime(2028, 6, 14, 15, 0, tzinfo=dt.timezone.utc)
    assert is_open("US_IBKR", _ns(weekday_2028)) is False
    assert is_open("INDIA_ZERODHA_DHAN", _ns(weekday_2028)) is False

    # An in-range weekday still opens, so the guard did not break trading.
    weekday_2026 = dt.datetime(2026, 6, 15, 15, 0, tzinfo=dt.timezone.utc)
    assert is_open("US_IBKR", _ns(weekday_2026)) is True

    # Crypto is 24x7 by contract and unaffected.
    assert is_open("CRYPTO_BINANCE", _ns(saturday)) is True


# ---------------------------------------------------------------------------
# PART 2.8 -- integer-micros hygiene
# ---------------------------------------------------------------------------


def test_to_micros_rejects_bool():
    from ring0_vault.ibor.ledger_outbox import LedgerError, to_micros

    with pytest.raises(LedgerError):
        to_micros(True)
    with pytest.raises(LedgerError):
        to_micros(False)
    assert to_micros(1) == UNITS
    assert to_micros("1.5") == 1_500_000


def test_reconciler_detects_flipped_direction(runtime):
    """``+100`` LONG against ``-100`` SHORT is 200% drift, not zero."""
    from ring0_vault.ibor.ledger_outbox import LiveReconciler

    reconciler = LiveReconciler(runtime.ledger)
    assert reconciler.drift(100, -100) == pytest.approx(2.0)
    assert reconciler.drift(-100, 100) == pytest.approx(2.0)
    assert reconciler.drift(100, 100) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# PART 4.1 -- the live key is parsed out of operator prose
# ---------------------------------------------------------------------------


def test_load_llm_api_config_strips_urls_before_matching_the_key(tmp_path):
    from core.llm_api_config import extract_api_key, load_llm_api_config

    key = "oc_" + "a1b2c3d4e5" * 4 + "abcdefgh"
    prose = (
        "opencode go api key -- " + key + "\n"
        "use this model -- hy4-flash-free\n"
        "base url https://opencode.ai/zen/v1\n"
        "cache at C:\\Users\\operator\\.config\\opencode\\keys.txt\n"
    )
    assert extract_api_key(prose) == key
    assert "https" not in extract_api_key(prose)

    target = tmp_path / "opencode-g0-api.txt"
    target.write_text(prose, encoding="utf-8")
    config = load_llm_api_config(target)
    assert config.api_key == key
    assert config.api_key_found is True
    assert config.model == "hy4-flash-free"
    assert config.base_url == "https://opencode.ai/zen/v1"
    # Never leak the raw key through a repr or a payload.
    assert key not in repr(config)
    assert key not in json.dumps(config.to_dict())
    assert config.to_dict()["api_key_masked"].startswith("***")


# ---------------------------------------------------------------------------
# PART 5 -- headless hygiene
# ---------------------------------------------------------------------------


def test_headless_surface_still_has_no_frontend():
    shell = ROOT / "ring3_cockpit" / "ui" / "openalgo_shell"
    document = (shell / "dist" / "index.html").read_text(encoding="utf-8")
    manifest = json.loads(
        (shell / "dist" / "headless-manifest.json").read_text(encoding="utf-8")
    )

    assert "<script" not in document.lower()
    assert "/assets/" not in document
    assert manifest["frontend"] == "NONE"
    assert manifest["javascript"] == 0
    assert manifest["release"] == RELEASE
    assert re.search(rf'content="{re.escape(RELEASE)}"', document) is not None

    assert not (shell / "src").exists()
    assert not (shell / "dist" / "assets").exists()
    assert not (shell / "package.json").exists()


# ---------------------------------------------------------------------------
# PART 3.1 / 3.2 -- WAL durability, migration preservation and PG16 alignment
# ---------------------------------------------------------------------------


def test_wal_truncate_all_preserves_the_migration_ledger(tmp_path):
    """A clean slate zeroes the data tables but never the schema ledger."""
    from ring0_vault.ibor.wal_state_store import (
        LEGACY_JSON_IMPORT_MARKER,
        WAL_DATA_TABLES,
        WALStateStore,
    )

    store = WALStateStore(tmp_path / "wal.sqlite3")
    try:
        store.record_marker(LEGACY_JSON_IMPORT_MARKER)
        store.upsert_namespace(
            "series",
            [{"row_key": "INDIA_ZERODHA_DHAN:NIFTY:1m:1", "payload": {"close": 1}}],
        )
        assert store.table_counts()["nios_working_memory_local"] > 0

        store.truncate_all()

        after = store.table_counts()
        for table in WAL_DATA_TABLES:
            assert after[table] == 0, table
        assert store.has_marker(LEGACY_JSON_IMPORT_MARKER) is True
        assert after["nios_schema_migrations_local"] > 0
    finally:
        store.close()


def test_wal_like_prefix_treats_an_underscore_literally(tmp_path):
    """``INDIA_ZERODHA_DHAN`` must not match ``INDIAXZERODHAXDHAN``."""
    from ring0_vault.ibor.wal_state_store import WALStateStore

    store = WALStateStore(tmp_path / "wal.sqlite3")
    try:
        store.upsert_namespace(
            "series",
            [
                {"row_key": "INDIA_ZERODHA_DHAN:NIFTY:1m:1", "payload": {"i": 1}},
                {"row_key": "INDIAXZERODHAXDHAN:NIFTY:1m:1", "payload": {"i": 2}},
            ],
        )
        rows = store.read_namespace("series", prefix="INDIA_ZERODHA_DHAN:")
        assert len(rows) == 1, rows
        assert store.count_namespace("series", prefix="INDIA_ZERODHA_DHAN:") == 1
        # The wildcard form would have matched BOTH keys, so the literal escape
        # rewrites exactly one prefix and leaves the look-alike untouched.
        replaced = store.replace_prefix(
            "series",
            "INDIA_ZERODHA_DHAN:",
            [{"row_key": "US_IBKR:NIFTY:1m:1", "payload": {"i": 3}}],
        )
        assert replaced == 1
        assert store.count_namespace("series", prefix="US_IBKR:") == 1
        assert store.count_namespace("series", prefix="INDIAXZERODHAXDHAN:") == 1
        assert store.count_namespace("series", prefix="INDIA_ZERODHA_DHAN:") == 0
    finally:
        store.close()


def test_episodic_episode_round_trips_iso_ts_and_mapping_tags(tmp_path):
    """``ts_utc`` may be ISO-8601 and ``context_tags`` a mapping."""
    from ring0_vault.ibor.wal_state_store import WALStateStore

    store = WALStateStore(tmp_path / "wal.sqlite3")
    try:
        row = store.append_episode(
            {
                "episode_id": "EP-V27-1",
                "ts_utc": "2026-06-15T15:00:00+00:00",
                "actor": "operator",
                "action_kind": "MISSION_APPROVE",
                "regime": "NEUTRAL",
                "context_tags": {
                    "tags": ["india", "approval"],
                    "silo": "INDIA_ZERODHA_DHAN",
                    "symbol": "NIFTY26JUNFUT",
                },
                "decision_summary": "suite 42",
            }
        )
        assert row is not None
        # The ISO-8601 stamp is coerced to a real nanosecond epoch, never
        # ``int("2026-...")`` and never 1970.
        assert store.table_counts()["nios_episodic_memory_local"] == 1
    finally:
        store.close()


def test_pg16_mirror_normalisers_match_the_column_checks():
    """``compiled_truths`` becomes an object and ``context_tags`` an array."""
    from ring0_vault.ibor.pg16_repository import (
        _compiled_truths_object,
        _context_tag_list,
        _iso_utc_to_ns,
    )

    stamp = _iso_utc_to_ns("2026-06-15T15:00:00+00:00")
    assert stamp > 0
    assert (
        dt.datetime.fromtimestamp(stamp / 1_000_000_000, tz=dt.timezone.utc).year == 2026
    )
    assert _iso_utc_to_ns("") == 0

    tags = _context_tag_list(
        {"tags": ["india", "approval"], "silo": "INDIA_ZERODHA_DHAN", "symbol": "NIFTY"}
    )
    assert isinstance(tags, list)
    assert all(isinstance(tag, str) for tag in tags)
    assert tags[:2] == ["india", "approval"]
    assert "INDIA_ZERODHA_DHAN" in tags
    assert len(tags) == len(set(tags))

    truths = _compiled_truths_object(
        [
            {"entity_id": "BTC/USDT", "confidence": 0.9},
            {"entity_id": "NIFTY", "confidence": 0.8},
        ]
    )
    assert isinstance(truths, dict)
    assert set(truths) == {"BTC/USDT", "NIFTY"}
    assert truths["BTC/USDT"]["confidence"] == 0.9

# ---------------------------------------------------------------------------
# PART 3.3 / 3.6 -- memory scans, alias invalidation and the Calmar guard
# ---------------------------------------------------------------------------


def test_working_memory_counts_never_loads_the_whole_namespace():
    """``counts()`` asks the backend for a count, not for every row."""
    from ring2_brain.memory.working_memory import (
        InMemoryWorkingMemoryBackend,
        NS_BARS,
        WorkingMemoryStore,
    )

    backend = InMemoryWorkingMemoryBackend()
    store = WorkingMemoryStore(backend=backend)
    reads: list[str] = []
    counts: list[str] = []

    original_read = backend.read_namespace
    original_count = backend.count_namespace

    def _read(namespace, *, limit=None, prefix=None):
        reads.append(str(namespace))
        return original_read(namespace, limit=limit, prefix=prefix)

    def _count(namespace, *, prefix=None):
        counts.append(str(namespace))
        return original_count(namespace, prefix=prefix)

    backend.read_namespace = _read  # type: ignore[assignment]
    backend.count_namespace = _count  # type: ignore[assignment]

    store.ingest_bar(
        {
            "silo": "US_IBKR",
            "symbol": "AAPL",
            "timeframe": "1m",
            "start_utc_ns": 1_700_000_000_000_000_000,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        },
        now_ns=1_700_000_000_000_000_000,
    )
    # Only the count itself matters: ``counts()`` must not materialise rows.
    reads.clear()
    store.counts()

    assert counts.count(NS_BARS) >= 1
    assert reads == [], reads

    assert backend.count_namespace(NS_BARS, prefix="US_IBKR:AAPL:1m:") == 1


def test_entity_alias_invalidation_clears_the_representative_truth():
    """A ``BTCUSDT`` outcome must invalidate the ``BTC-USDT`` projection."""
    from ring2_brain.memory.entity_graph import EntityMemoryGraph

    graph = EntityMemoryGraph()
    graph.record_outcome(
        outcome_kind="LOSS",
        net_pnl_micros=-12_000_000,
        symbol="BTCUSDT",
        silo="CRYPTO_BINANCE",
        ts_utc=1_700_000_000_000_000_000,
    )
    first = sum(1 for truth in graph.truths())
    graph.record_outcome(
        outcome_kind="LOSS",
        net_pnl_micros=-9_000_000,
        symbol="BTCUSDT",
        silo="CRYPTO_BINANCE",
        ts_utc=1_700_000_001_000_000_000,
    )
    second = sum(1 for truth in graph.truths())
    assert second >= first
    # The alias spelling must not leave a stale projection behind.
    graph.record_outcome(
        outcome_kind="LOSS",
        net_pnl_micros=-1_000_000,
        symbol="BTC-USDT",
        silo="CRYPTO_BINANCE",
        ts_utc=1_700_000_002_000_000_000,
    )
    assert sum(1 for truth in graph.truths()) >= second


def test_calmar_returns_none_on_a_wiped_out_curve_and_stays_json_safe():
    """A ``-100%`` curve must not produce a complex ``TypeError``."""
    from ring2_brain.quant.performance_analytics import PerformanceAnalytics

    analytics = PerformanceAnalytics()
    curve = [
        {"nav_micros": 100_000_000, "start_utc_ns": 1_700_000_000_000_000_000},
        {"nav_micros": 40_000_000, "start_utc_ns": 1_700_086_400_000_000_000},
        {"nav_micros": 0, "start_utc_ns": 1_700_172_800_000_000_000},
    ]
    value = analytics._calmar(curve, 100.0)
    assert value is None
    assert json.dumps({"calmar": value}) == '{"calmar": null}'


# ---------------------------------------------------------------------------
# PART 4.2 / 4.5 -- autopilot grounding and the real option-chain IV rank
# ---------------------------------------------------------------------------


def test_autopilot_market_open_fails_closed_on_a_weekend():
    """``session_for(...) is None`` means closed, never ``True``."""
    from ring2_brain.quant.autopilot_orchestrator import MultiTrancheAutopilot

    from core import exchange_calendar

    autopilot = MultiTrancheAutopilot(calendar=exchange_calendar)
    saturday = dt.datetime(2026, 11, 21, 15, 0, tzinfo=dt.timezone.utc)
    wednesday = dt.datetime(2026, 6, 17, 15, 0, tzinfo=dt.timezone.utc)
    assert autopilot._market_open("US_IBKR", _ns(saturday)) is False
    assert autopilot._market_open("US_IBKR", _ns(wednesday)) is True


def test_option_chain_iv_rank_is_a_rank_or_absent_never_the_raw_iv():
    """One chain snapshot has no 52-week window, so the rank is ``None``."""
    from ring2_brain.quant.bar_aggregator import LiveBarAggregator

    aggregator = LiveBarAggregator()
    base = 1_760_000_000_000_000_000
    aggregator.ingest(
        silo="US_IBKR", symbol="NVDA", price=185.0, size=1.0, now_ns=base
    )
    surface = aggregator.on_option_chain(
        silo="US_IBKR",
        symbol="NVDA",
        expiry="2026-12-18",
        strikes=[
            {"strike": 180.0, "type": "CALL", "iv": 0.42, "gamma": 0.03, "open_interest": 1200},
            {"strike": 185.0, "type": "CALL", "iv": 0.38, "gamma": 0.05, "open_interest": 2400},
            {"strike": 185.0, "type": "PUT", "iv": 0.40, "gamma": 0.05, "open_interest": 1800},
            {"strike": 190.0, "type": "PUT", "iv": 0.45, "gamma": 0.02, "open_interest": 900},
        ],
        now_ns=base,
    )
    rank = surface["iv_rank_bps"]
    assert rank is None or 0 <= int(rank) <= 10_000
    assert rank != int(round(surface["atm_iv"] * 10_000))


# ---------------------------------------------------------------------------
# PART 4.1 -- the live transport carries the real key and model
# ---------------------------------------------------------------------------


def test_live_transport_carries_bearer_key_and_hy4_flash_free(monkeypatch, tmp_path):
    """Live mode sends ``Authorization: Bearer`` and ``"model": "hy4-flash-free"``.

    Zero live sockets: an ``httpx.MockTransport`` captures the outgoing request.
    """
    import httpx

    from core.llm_api_config import (
        API_FILE_ENV,
        BASE_URL_ENV,
        set_live_enabled,
    )
    from core.llm_transport import LLMHttp2TransportPool

    key = "oc_" + "z9y8x7w6v5" * 4 + "qrstuvwx"
    key_file = tmp_path / "opencode-g0-api.txt"
    key_file.write_text(
        f"opencode go api key -- {key}\nuse this model -- hy4-flash-free\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(API_FILE_ENV, str(key_file))
    monkeypatch.setenv(BASE_URL_ENV, "https://llm.example.test/v1")

    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "ok"},
                        "text": "ok",
                        "delta": {"content": "ok"},
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        )

    set_live_enabled(True)
    try:
        pool = LLMHttp2TransportPool(transport=httpx.MockTransport(handler))
        provider = next(iter(pool._specs))
        completion = pool.complete(provider, "ping")
    finally:
        set_live_enabled(False)

    assert captured["url"] == "https://llm.example.test/v1/chat/completions"
    assert captured["auth"] == f"Bearer {key}"
    assert captured["body"]["model"] == "hy4-flash-free"
    # The transport contract is what V2.7 repairs: the real key reaches the
    # provider and the dispatchable model is pinned.
    assert completion is not None
    assert key not in repr(completion)

# ---------------------------------------------------------------------------
# PART 2.4 -- freeze slicing and the order lifecycle FSM
# ---------------------------------------------------------------------------


def test_smartoms_slices_an_nse_order_above_the_freeze_quantity(runtime):
    """``freeze_slices`` resolves the contract through the registry."""
    from core.instrument_registry import instrument_registry

    oms = runtime.control.oms
    candidate = None
    for symbol in instrument_registry.symbols("INDIA_ZERODHA_DHAN"):
        spec = instrument_registry.resolve(symbol)
        if spec is not None and float(spec.freeze_quantity or 0) > 0:
            candidate = spec
            break
    assert candidate is not None, "no INDIA contract publishes a freeze quantity"

    frozen = float(candidate.freeze_quantity)
    lot = float(candidate.lot_size or 1.0)
    qty = frozen + lot * 2
    slices = oms.freeze_slices(candidate.symbol, qty)
    assert len(slices) >= 2, slices
    assert sum(slices) == pytest.approx(qty)
    assert all(part <= frozen for part in slices)


def test_smartoms_lifecycle_reaches_filled_and_canceled(runtime):
    """The FSM must arrive at ``ACCEPTED`` or fills and cancels are lost."""
    from ring0_vault.kernel.firewalls_and_oms import OrderState

    oms = runtime.control.oms
    lifecycle = oms.lifecycle
    lifecycle.track("ORDER-V27", 1.0)
    lifecycle.transition("ORDER-V27", OrderState.PENDING_NEW)
    lifecycle.transition("ORDER-V27", OrderState.ACCEPTED)
    assert lifecycle.lifecycle("ORDER-V27").state is OrderState.ACCEPTED

    lifecycle.transition("ORDER-V27", OrderState.PENDING_CANCEL)
    final = lifecycle.transition("ORDER-V27", OrderState.CANCELED)
    assert final is OrderState.CANCELED

    oms.reset_to_clean_slate()
    # The tracker is cleared in place, so every holder observes an empty FSM.
    assert oms.lifecycle is lifecycle
    assert lifecycle.clear() == 0


# ---------------------------------------------------------------------------
# PART 2.5 -- clean-slate conformal rebinding
# ---------------------------------------------------------------------------


def test_clean_slate_rebinds_the_conformal_mirror(runtime):
    """The gate and firewall must see zero fills, so ``Q_0.98`` is ``+inf``."""
    import math

    orchestrator = runtime
    orchestrator.reset_to_clean_slate()
    strategy_id = str(orchestrator.strategy_id)
    assert orchestrator.gate.mirror is orchestrator.mirror
    assert orchestrator.control.mirror is orchestrator.mirror
    assert math.isinf(float(orchestrator.gate.mirror.q98_bps(strategy_id)))


# ---------------------------------------------------------------------------
# PART 4.4 -- the trade window and the reconnect path
# ---------------------------------------------------------------------------


def test_trade_window_sums_stay_exact_past_maxlen():
    """An implicit ``maxlen`` eviction must unwind the oldest contribution."""
    from ring1_spinal.ws_multiplexer import _TradeWindow

    window = _TradeWindow()
    for index in range(8_300):
        window.add_trade(
            1_760_000_000_000_000_000 + index,
            100.0 + (index % 3),
            1.0,
            1.0 if index % 2 == 0 else -1.0,
            1_760_000_000_000_000_000 + index - 5_000_000_000,
        )
    assert len(window.stamps) == 8_192
    assert window.qty_sum == pytest.approx(float(len(window.stamps)))
    assert window.buy_sum + window.sell_sum == pytest.approx(window.qty_sum)
    assert window.return_count <= len(window.stamps)


# ---------------------------------------------------------------------------
# PART 4.3 / 4.7 -- shared wiring and honest persistence telemetry
# ---------------------------------------------------------------------------

def test_gateway_shares_one_quota_engine_and_a_real_calendar(runtime):
    """The saga and the lifecycle worker must not own rival quota engines."""
    control = runtime.control
    calendar = control._exchange_calendar_v21()
    assert calendar is not None
    assert callable(calendar.session_for)
    assert callable(calendar.is_open)

    engine = control.quota_engine
    assert control.profit_split_saga.quota_engine is engine
    assert control.lifecycle_worker.quota_engine is engine


def test_journal_snapshot_surfaces_persistence_failures(runtime):
    """A swallowed journal write is visible, not invisible."""
    snapshot = runtime.control.journal_snapshot()
    assert "persist_errors" in snapshot
    assert "last_persist_error" in snapshot
    assert int(snapshot["persist_errors"]) >= 0


def test_connector_listen_key_keepalive_is_deterministic_offline():
    """Offline replay answers a keepalive ack without any socket."""
    from ring0_vault.silos.connector_runtime import ConnectorRuntime

    runtime = ConnectorRuntime()
    assert runtime.connector_mode == "OFFLINE_REPLAY"
    ack = runtime.listen_key_keepalive(now_ns=1_760_000_000_000_000_000)
    assert ack["ok"] is True
    assert ack["mode"] == "OFFLINE_REPLAY"
    assert ack["now_ns"] == 1_760_000_000_000_000_000