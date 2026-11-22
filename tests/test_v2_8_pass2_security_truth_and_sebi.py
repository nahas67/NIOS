"""NIOS V2.8 -- Suite 45: security lockdown, SSRF/file-read block, live market-data
truth and SEBI 2026 wiring (``P0-6``, ``P0-7``, ``P0-8``, ``P0-9``, ``P0-10``).

Every assertion here is a real, non-mocked adversarial proof against the shipped
objects:

* **P0-6** -- a fresh install answers ``401 SETUP_REQUIRED`` to every financial or
  control route, ``/docs`` and ``/openapi.json`` are gone, an operator's sensitive
  reads need a session, the 1 MiB body ceiling answers ``413``, the hardening
  headers are present, and a brute-force lockout is scoped to the attacking
  ``(username, client)`` bucket instead of locking the operator out.
* **P0-7** -- ``file://``, an arbitrary loopback port, the cloud metadata address
  and a private LAN address are refused both at the LLM control surface and at
  the probe egress, while the documented local Ollama runtime still works.
* **P0-8** -- a ``LIVE`` autopilot cycle refuses to score a symbol it has no real
  tick for (``SYNTHETIC_DATA_FORBIDDEN_IN_LIVE``) and stamps ``data_origin``.
* **P0-9** -- a LIVE silo rejects a self-hashed unregistered digest
  (``UNGROUNDED-NUMERICAL-CLAIM``) and accepts a registered one; the OMS circuit
  band anchors on the live spot and fails closed without it.
* **P0-10** -- the orchestrator's firewall really owns the calendar, OPS bucket,
  tranche guard and independence gate; a closed venue, an exhausted OPS budget, a
  missing egress allowlist and a raw ``MARKET`` Indian order are all refused; an
  unconfigured TOTP renewal never reports ``RENEWED``.

Fully offline: ``connector_mode="OFFLINE_REPLAY"``, ``allow_network=False``,
``probe=False`` and ``NIOS_LLM_LIVE`` unset.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RELEASE = "v4.8.3-V2.8"
SILO = "INDIA_ZERODHA_DHAN"
OPERATOR = {
    "username": "suite45.operator",
    "password": "Suite45-Operator-V2.8",
    "live_pin": "9182",
}
SECURITY_HEADER_NAMES = (
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
    "cross-origin-opener-policy",
    "content-security-policy",
)


def _utc_ns(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
    ) * 1_000_000_000


#: Sunday: no Indian venue session at all.
WEEKEND_NS = _utc_ns(2026, 1, 11, 4)
#: Monday 09:30 IST -- the Indian session is open.
OPEN_NS = _utc_ns(2026, 1, 12, 4)


@pytest.fixture(autouse=True)
def offline_llm_environment(monkeypatch: pytest.MonkeyPatch):
    """A live LLM flag would open a socket; this suite never carries one."""

    monkeypatch.delenv("NIOS_LLM_LIVE", raising=False)
    monkeypatch.delenv("NIOS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("NIOS_EGRESS_IP", raising=False)
    monkeypatch.delenv("NIOS_INDIA_EGRESS_WHITELIST", raising=False)
    monkeypatch.delenv("NIOS_ENABLE_OPENAPI_DOCS", raising=False)
    yield
    assert "NIOS_LLM_LIVE" not in os.environ


@pytest.fixture()
def boot(tmp_path: Path):
    """Boot an isolated orchestrator with its **own** operator vault.

    ``conftest`` pins ``NIOS_OPERATOR_AUTH_DIR`` to a per-process scratch dir, so
    a suite that registers an operator would otherwise leave every later test in
    the same process looking "already initialized".  Each boot here therefore
    swaps in a fresh ``OperatorAuth`` rooted in ``tmp_path``.
    """

    from core.orchestrator import NIOSCoreOrchestrator
    from ring0_vault.silos.key_vault.operator_auth import OperatorAuth
    from ring3_cockpit.gateway.control_plane import create_app

    created: list[tuple[NIOSCoreOrchestrator, object]] = []

    def _make(name: str, *, fail_closed: bool) -> tuple[object, object]:
        workspace = tmp_path / f"ws-{name}"
        workspace.mkdir(parents=True, exist_ok=True)
        instance = NIOSCoreOrchestrator(
            workspace=workspace,
            key_vault_root=tmp_path / f"kv-{name}",
            clean_slate=True,
        )
        instance.control._operator_auth = OperatorAuth(tmp_path / f"operator-{name}")
        app = create_app(
            instance.control, fail_closed_before_setup=fail_closed
        )
        created.append((instance, app))
        return instance, app

    try:
        yield _make
    finally:
        for instance, _app in created:
            try:
                instance.close()
            except Exception:  # pragma: no cover - teardown is best effort
                pass


class _OrderType:
    """``UnsignedProposal`` plus the order type the SEBI gate reads.

    ``core.schemas.UnsignedProposal`` is a frozen, hashed contract that predates
    the ``order_type`` field, and the firewall deliberately reads it with
    ``getattr(proposal, "order_type", "LIMIT")`` so a Ring 1 caller can attach it.
    This wrapper supplies exactly that attribute without mutating the shipped
    schema (and therefore without moving any existing digest).
    """

    def __init__(self, proposal, order_type: str) -> None:
        self._proposal = proposal
        self.order_type = str(order_type)

    def __getattr__(self, name: str):
        return getattr(self._proposal, name)


def _proposal(
    *,
    silo: str = SILO,
    symbol: str = "NIFTY26JANFUT",
    grounding_hash: str = "a" * 64,
    algo_id: str = "NIOS_GENERIC_ALGO",
    algo_kind: str = "GENERIC",
    order_type: str | None = None,
    reduce_only: bool = False,
):
    from core.schemas import UnsignedProposal, VaultName

    proposal = UnsignedProposal(
        proposal_id="suite45-p1",
        strategy_id="suite45",
        silo=silo,
        vault=VaultName.SPINAL_SCALPER,
        symbol=symbol,
        side="BUY",
        qty=1.0,
        limit_price=100.0,
        expected_gross_bps=40.0,
        spread_bps=2.0,
        grounding_hash=grounding_hash,
        is_reduce_only=reduce_only,
        exchange_algo_id=algo_id,
        algo_id_kind=algo_kind,
        created_at_ns=0,
    )
    if order_type is None:
        return proposal
    return _OrderType(proposal, order_type)


class _QuotingAggregator:
    """A duck-typed Ring 1 seam: real ticks for the symbols it was given."""

    def __init__(self, quotes: dict[tuple[str, str], int]) -> None:
        self.quotes = {
            (str(silo).upper(), str(symbol).upper()): int(micros)
            for (silo, symbol), micros in quotes.items()
        }

    def spot(self, *, silo: str, symbol: str) -> dict[str, object] | None:
        micros = self.quotes.get((str(silo).upper(), str(symbol).upper()))
        if micros is None:
            return None
        return {
            "silo": str(silo).upper(),
            "symbol": str(symbol).upper(),
            "price_micros": int(micros),
            "ts_utc_ns": 1,
        }


# ---------------------------------------------------------------------------
# P0-6 -- pre-setup lockdown, route auth, body cap, headers, lockout scope
# ---------------------------------------------------------------------------


def test_p0_6_pre_setup_lockdown_refuses_every_financial_and_control_route(boot) -> None:
    from fastapi.testclient import TestClient

    _instance, app = boot("lockdown", fail_closed=True)
    with TestClient(app) as anon:
        # A freshly installed box cannot be walked into LIVE mode anonymously.
        refused = (
            ("post", "/api/v2/control/brokers", {"mode": "LIVE"}),
            (
                "post",
                "/api/v2/control/brokers/credentials",
                {
                    "silo": SILO,
                    "venue": "zerodha",
                    "api_key": "k",
                    "api_secret": "s",
                },
            ),
            ("post", "/api/v2/control/vault/rotate-keys", {}),
            ("post", "/api/v2/control/rearm", {}),
            ("post", "/api/v2/settings", {"autopilot_interval_s": 30}),
            ("post", "/api/v2/control/workspace/reset", {}),
            ("get", "/api/v2/cockpit/ledger", None),
            ("get", "/api/v2/mcp/tools", None),
        )
        for method, path, payload in refused:
            if method == "get":
                response = anon.get(path)
            else:
                response = anon.post(path, json=payload)
            assert response.status_code == 401, (path, response.status_code, response.text)
            assert response.json()["detail"] == "SETUP_REQUIRED", path

        # The documented non-financial surfaces stay readable.
        assert anon.get("/api/v2/cockpit/health").status_code == 200
        assert anon.get("/api/v2/status").status_code == 200
        assert anon.get("/api/v2/instruments").status_code == 200

        # The API map is not published to an unauthenticated caller.
        assert anon.get("/docs").status_code == 404
        assert anon.get("/openapi.json").status_code == 404
        assert anon.get("/redoc").status_code == 404


def test_p0_6_openapi_docs_stay_available_only_when_explicitly_enabled(
    boot, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from ring3_cockpit.gateway.control_plane import create_app

    instance, _app = boot("docs", fail_closed=True)
    monkeypatch.setenv("NIOS_ENABLE_OPENAPI_DOCS", "1")
    app = create_app(instance.control, fail_closed_before_setup=True)
    with TestClient(app) as anon:
        assert anon.get("/openapi.json").status_code == 200


def test_p0_6_sensitive_reads_require_a_session_once_an_operator_exists(boot) -> None:
    from fastapi.testclient import TestClient

    _instance, app = boot("reads", fail_closed=True)
    with TestClient(app) as client:
        created = client.post("/api/v2/auth/setup", json=OPERATOR)
        assert created.status_code == 200, created.text
        token = str(created.json().get("token") or "")
        assert token

        # Drop the cookie the setup route planted: this is now a *different*
        # anonymous caller.
        client.cookies.clear()

        sensitive = (
            "/api/v2/cockpit/ledger",
            "/api/v2/control/brokers/credentials",
            "/api/v2/control/preflight",
            "/api/v2/alerts",
            "/api/v2/settings",
            "/api/v2/trades/sagas",
            "/api/v2/mcp/tools",
            "/api/v2/analytics/performance",
            "/api/v2/reconciliation/status",
        )
        for path in sensitive:
            anonymous = client.get(path)
            assert anonymous.status_code == 401, (path, anonymous.text)
            assert anonymous.json()["detail"] == "AUTH_REQUIRED", path

        # The same read with a real session succeeds: the gate is auth, not a
        # blanket 401.
        headers = {"X-NIOS-Session": token}
        ledger = client.get("/api/v2/cockpit/ledger", headers=headers)
        assert ledger.status_code == 200, ledger.text
        assert "counts" in ledger.json()

        # Health/status/instruments remain public (documented read surface).
        assert client.get("/api/v2/cockpit/health").status_code == 200
        assert client.get("/api/v2/status").status_code == 200


def test_p0_6_body_cap_and_security_headers(boot) -> None:
    from fastapi.testclient import TestClient

    _instance, app = boot("body", fail_closed=True)
    with TestClient(app) as anon:
        oversized = anon.post(
            "/api/v2/auth/login/paper",
            json={"username": "nobody", "password": "x" * 1_100_000},
        )
        assert oversized.status_code == 413, oversized.text
        assert oversized.json()["detail"] == "PAYLOAD_TOO_LARGE"
        assert int(oversized.json()["limit"]) == 1_048_576

        # A request under the ceiling reaches the route (and is refused for the
        # real reason, not the size).
        small = anon.post(
            "/api/v2/auth/login/paper",
            json={"username": "nobody", "password": "short"},
        )
        assert small.status_code in (401, 409, 422), small.text

        health = anon.get("/api/v2/cockpit/health")
        assert health.status_code == 200
        headers = {key.lower(): value for key, value in health.headers.items()}
        for name in SECURITY_HEADER_NAMES:
            assert name in headers, name
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"
        assert "default-src 'none'" in headers["content-security-policy"]

        # An auth surface is not cached by any intermediary.
        status = anon.get("/api/v2/auth/status")
        assert status.status_code == 200
        assert status.headers.get("cache-control") == "no-store"


def test_p0_6_lockout_is_scoped_to_the_attacking_client_and_ignores_forwarded_for(
    tmp_path: Path,
) -> None:
    from ring0_vault.silos.key_vault.operator_auth import (
        OperatorAuth,
        OperatorAuthFailed,
        OperatorAuthLocked,
    )

    auth = OperatorAuth(
        tmp_path / "op",
        max_failed_attempts=5,
        failure_window_s=600,
        base_lockout_s=60,
        max_lockout_s=600,
    )
    auth.setup_operator(OPERATOR["username"], OPERATOR["password"], OPERATOR["live_pin"])

    attacker = "203.0.113.9"
    for _ in range(5):
        with pytest.raises(OperatorAuthFailed):
            auth.login_paper(OPERATOR["username"], "wrong", client_id=attacker)

    # The attacker's bucket is shut...
    with pytest.raises(OperatorAuthLocked) as locked:
        auth.login_paper(OPERATOR["username"], OPERATOR["password"], client_id=attacker)
    assert locked.value.retry_after_s >= 1
    assert auth.lockout_state(client_id=attacker, username=OPERATOR["username"])[
        "locked"
    ]

    # ...and the legitimate operator from another client is untouched.
    session = auth.login_paper(
        OPERATOR["username"], OPERATOR["password"], client_id="198.51.100.20"
    )
    assert session.tier == "PAPER"
    assert not auth.lockout_state(
        client_id="198.51.100.20", username=OPERATOR["username"]
    )["locked"]

    # An unknown username from a third client gets its own bucket: it cannot
    # consume the operator's headroom.
    for _ in range(5):
        with pytest.raises(OperatorAuthFailed):
            auth.login_paper("not-the-operator", "wrong", client_id="192.0.2.77")
    assert auth.login_paper(
        OPERATOR["username"], OPERATOR["password"], client_id="198.51.100.21"
    ).tier == "PAPER"


def test_p0_6_http_login_lockout_cannot_be_escaped_with_x_forwarded_for(
    boot, tmp_path: Path
) -> None:
    from fastapi.testclient import TestClient
    from ring0_vault.silos.key_vault.operator_auth import OperatorAuth

    instance, app = boot("http-lockout", fail_closed=False)
    # A dedicated vault so this lockout cannot leak into another test.
    instance.control._operator_auth = OperatorAuth(tmp_path / "http-op")
    from ring3_cockpit.gateway.control_plane import create_app

    app = create_app(instance.control)
    with TestClient(app) as client:
        assert client.post("/api/v2/auth/setup", json=OPERATOR).status_code == 200
        client.cookies.clear()
        for attempt in range(5):
            failed = client.post(
                "/api/v2/auth/login/paper",
                json={"username": OPERATOR["username"], "password": f"wrong-{attempt}"},
                headers={"X-Forwarded-For": f"10.9.9.{attempt}"},
            )
            assert failed.status_code == 401, failed.text
        # The spoofed header is ignored: the bucket is the transport identity the
        # server actually sees, so a fresh X-Forwarded-For cannot reset it.
        spoofed = client.post(
            "/api/v2/auth/login/paper",
            json={"username": OPERATOR["username"], "password": OPERATOR["password"]},
            headers={"X-Forwarded-For": "10.9.9.250"},
        )
        assert spoofed.status_code == 429, spoofed.text
        assert spoofed.json()["detail"] == "TOO_MANY_ATTEMPTS"
        assert int(spoofed.headers.get("retry-after", "0")) >= 1


# ---------------------------------------------------------------------------
# P0-7 -- SSRF and arbitrary local-file read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "file:///C:/Users/nahas/.env",
        "file:///etc/passwd",
        "http://127.0.0.1:8199/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/v1",
        "http://192.168.1.10:8000/v1",
        "gopher://127.0.0.1:6379/_INFO",
        "https://user:pass@api.example.com/v1",
        "",
        "/v1/chat/completions",
    ],
)
def test_p0_7_unsafe_base_urls_are_refused_at_the_control_surface(
    boot, unsafe_url: str
) -> None:
    from fastapi.testclient import TestClient

    _instance, app = boot(f"ssrf-{abs(hash(unsafe_url)) % 10000}", fail_closed=False)
    with TestClient(app) as client:
        response = client.post(
            "/api/v2/control/llms",
            json={"system": 1, "provider": "groq", "base_url": unsafe_url},
        )
        assert response.status_code == 422, (unsafe_url, response.text)
        assert response.json()["detail"].startswith("UNSAFE_BASE_URL"), response.text


def test_p0_7_safe_urls_still_work_including_the_local_ollama_runtime(boot) -> None:
    from fastapi.testclient import TestClient

    _instance, app = boot("ssrf-safe", fail_closed=False)
    with TestClient(app) as client:
        ollama = client.post(
            "/api/v2/control/llms",
            json={
                "system": 1,
                "provider": "ollama",
                "model": "qwen2.5:3b",
                "base_url": "http://127.0.0.1:11434",
            },
        )
        assert ollama.status_code == 200, ollama.text

        public = client.post(
            "/api/v2/control/llms",
            json={
                "system": 2,
                "provider": "groq",
                "model": "llama-3.2-3b",
                "base_url": "https://api.groq.com",
            },
        )
        assert public.status_code == 200, public.text


def test_p0_7_probe_egress_and_url_guard_agree() -> None:
    from core.llm_transport import probe_llm_endpoints
    from core.url_guard import UnsafeUrlError, validate_outbound_url

    with pytest.raises(UnsafeUrlError):
        probe_llm_endpoints(system1={"provider": "groq", "base_url": "file:///C:/x"})
    with pytest.raises(UnsafeUrlError):
        probe_llm_endpoints(
            system1={"provider": "groq", "base_url": "http://127.0.0.1:8199"}
        )
    with pytest.raises(UnsafeUrlError):
        probe_llm_endpoints(
            system1={"provider": "groq", "base_url": "http://169.254.169.254/"}
        )
    with pytest.raises(UnsafeUrlError):
        probe_llm_endpoints(
            system2={"provider": "groq", "base_url": "http://10.0.0.1"}
        )

    # The documented local runtime is allowed *and* probed through an injected
    # deterministic fetcher (no socket is opened by this test).
    seen: list[str] = []

    def fetcher(url: str, timeout_s: float) -> dict:
        seen.append(url)
        return {"models": [{"name": "qwen2.5:3b"}]}

    report = probe_llm_endpoints(
        system1={"provider": "ollama", "base_url": "http://127.0.0.1:11434"},
        fetcher=fetcher,
    )
    assert report["local_ollama_live"] is True
    assert seen and seen[0].startswith("http://127.0.0.1:11434")

    # Scheme and literal-address rules hold even for an injected test double.
    with pytest.raises(UnsafeUrlError):
        probe_llm_endpoints(
            system1={"provider": "groq", "base_url": "file:///C:/x"}, fetcher=fetcher
        )

    # A public host resolves (or fails to resolve) -- never a private one.
    assert validate_outbound_url("https://api.groq.com", resolve=False)
    with pytest.raises(UnsafeUrlError):
        validate_outbound_url("http://127.0.0.1:11434")  # http needs the Ollama flag


def test_p0_7_redirect_cannot_escape_to_a_local_file() -> None:
    from core.url_guard import NoUnsafeRedirectHandler, UnsafeUrlError

    handler_cls = NoUnsafeRedirectHandler.build()
    handler = handler_cls()

    class _Req:
        full_url = "https://api.example.com/models"

        def get_full_url(self) -> str:  # pragma: no cover - urllib compatibility
            return self.full_url

    with pytest.raises(UnsafeUrlError):
        handler.redirect_request(
            _Req(), None, 302, "Found", {}, "file:///C:/Users/nahas/.env"
        )
    with pytest.raises(UnsafeUrlError):
        handler.redirect_request(
            _Req(), None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/"
        )


# ---------------------------------------------------------------------------
# P0-8 -- live market-data truth in the autopilot
# ---------------------------------------------------------------------------


def test_p0_8_live_autopilot_blocks_symbols_without_a_real_tick(instance=None) -> None:
    from ring2_brain.quant.autopilot_orchestrator import MultiTrancheAutopilot
    from ring0_vault.silos.silo_registry import MarketSiloRegistry

    registry = MarketSiloRegistry()
    autopilot = MultiTrancheAutopilot(
        registry=registry,
        live_mode=True,
        bar_aggregator=_QuotingAggregator({}),
        max_symbols=8,
    )
    report = autopilot.run_cycle(now_ns=OPEN_NS)
    assert report["data_origin"] == "LIVE_AGGREGATOR"
    assert report["live_mode"] is True
    assert report["dispatched_count"] == 0
    reasons = {
        str(row.get("reason")) for row in (report.get("skipped_blocked") or [])
    }
    assert "SYNTHETIC_DATA_FORBIDDEN_IN_LIVE" in reasons, report

    # A paper cycle keeps the deterministic model contract and is explicitly
    # labelled as such.
    paper = MultiTrancheAutopilot(registry=registry, max_symbols=4)
    paper_report = paper.run_cycle(now_ns=OPEN_NS)
    assert paper_report["data_origin"] == "DETERMINISTIC_MODEL"
    assert paper_report["live_mode"] is False


def test_p0_8_a_real_tick_removes_the_synthetic_block() -> None:
    from core.instrument_registry import instrument_registry as catalog
    from ring0_vault.silos.silo_registry import MarketSiloRegistry
    from ring2_brain.quant.autopilot_orchestrator import MultiTrancheAutopilot

    registry = MarketSiloRegistry()
    silo = registry.silo_ids()[0]
    spec = catalog.by_silo(silo)[0]
    symbol = str(spec.symbol)
    aggregator = _QuotingAggregator({(silo, symbol): 2_900_000_000})

    autopilot = MultiTrancheAutopilot(
        registry=registry,
        live_mode=True,
        bar_aggregator=aggregator,
        max_symbols=4,
    )
    report = autopilot.run_cycle(now_ns=OPEN_NS, symbols=(symbol,))
    blocked = [
        str(row.get("reason"))
        for row in (report.get("skipped_blocked") or [])
        if str(row.get("symbol")).upper() == symbol.upper()
    ]
    # The gate is tick-driven, not a permanent refusal.
    assert "SYNTHETIC_DATA_FORBIDDEN_IN_LIVE" not in blocked, report
    assert report["data_origin"] == "LIVE_AGGREGATOR"


def test_p0_8_committee_debate_labels_model_data_and_refuses_live(boot) -> None:
    from fastapi.testclient import TestClient
    from ring0_vault.silos.silo_registry import SiloMode

    instance, app = boot("committee", fail_closed=False)
    with TestClient(app) as client:
        paper = client.post(
            "/api/v2/control/brain/committee-debate",
            json={"silo": "US_IBKR", "symbol": "AUTO", "spread_bps": 2.0},
        )
        # Either a verdict or a clean "no candidate" refusal -- never a silent
        # claim that synthetic factors are live market data.
        assert paper.status_code in (200, 409, 422), paper.text
        if paper.status_code == 200:
            assert paper.json()["data_origin"] == "DETERMINISTIC_MODEL"

        instance.registry.get("US_IBKR").mode = SiloMode.LIVE
        live = client.post(
            "/api/v2/control/brain/committee-debate",
            json={"silo": "US_IBKR", "symbol": "AUTO", "spread_bps": 2.0},
        )
        assert live.status_code == 409, live.text
        assert live.json()["detail"] == "SYNTHETIC_DATA_FORBIDDEN_IN_LIVE"


def test_p0_8_feed_state_reports_a_degraded_synthetic_fallback(boot) -> None:
    from ring2_brain.truth.live_public_feeds import (
        FEED_MODE_LIVE,
        FEED_MODE_SYNTHETIC,
        LiveDualVendorFeedConnector,
    )

    instance, _app = boot("feed", fail_closed=False)
    state = instance.control.feed_state()
    assert state["effective_feed_status"] == "PAPER_MODEL"

    connector = LiveDualVendorFeedConnector(silo="US_IBKR", synthetic_fallback=True)
    # A connector that has not produced a live frame is degraded, and it says so.
    connector._mode = FEED_MODE_SYNTHETIC
    assert connector.status()["effective_feed_status"] == "DEGRADED_SYNTHETIC"
    connector._mode = FEED_MODE_LIVE
    assert connector.status()["effective_feed_status"] == "LIVE"

    offline = LiveDualVendorFeedConnector(silo="US_IBKR", synthetic_fallback=False)
    offline._mode = FEED_MODE_SYNTHETIC
    assert offline.status()["effective_feed_status"] == "OFFLINE"

    # The control plane's own aggregate agrees with the connector vocabulary.
    instance.control._feed_mode = "LIVE_PUBLIC_DUAL_VENDOR"
    instance.control.feed_connector = None
    assert (
        instance.control.feed_state()["effective_feed_status"] == "OFFLINE"
    )


# ---------------------------------------------------------------------------
# P0-9 -- registered grounding and live-anchored circuit bands
# ---------------------------------------------------------------------------


def test_p0_9_live_silo_rejects_an_unregistered_self_hashed_digest(boot) -> None:
    from ring0_vault.silos.silo_registry import SiloMode

    instance, _app = boot("grounding", fail_closed=False)
    instance.registry.get(SILO).mode = SiloMode.LIVE

    self_hashed = _proposal(grounding_hash="b" * 64)
    accepted, reason = instance.firewall.verify_grounding(self_hashed)
    assert accepted is False
    assert "UNGROUNDED-NUMERICAL-CLAIM" in reason

    packet = instance.grounding.commit(
        "NIFTY26JANFUT",
        {"last_price": 24_250.0, "iv_rank": 41.0},
        valid_time_ns=OPEN_NS,
        knowledge_ts_ns=OPEN_NS,
        as_of_ns=OPEN_NS,
    )
    registered = _proposal(grounding_hash=packet.sha256_digest)
    accepted, reason = instance.firewall.verify_grounding(registered)
    assert accepted is True, reason
    assert "registered" in reason

    # The same unregistered digest on a PAPER silo is still only shape-checked,
    # which is the documented pre-existing contract for a rehearsal.
    paper = _proposal(silo="US_IBKR", grounding_hash="c" * 64)
    accepted, _reason = instance.firewall.verify_grounding(paper)
    assert accepted is True


def test_p0_9_circuit_band_anchors_on_live_spot_and_fails_closed_without_it(boot) -> None:
    from core.instrument_registry import instrument_registry as catalog
    from ring0_vault.silos.silo_registry import SiloMode

    instance, _app = boot("band", fail_closed=False)
    spec = catalog.by_silo("US_IBKR")[0]
    silo = str(spec.silo)
    symbol = str(spec.symbol)
    band_pct = float(getattr(spec, "circuit_limit_pct", 0.0) or 0.0)
    if band_pct <= 0.0:  # pragma: no cover - the US equity silo always publishes one
        pytest.skip("instrument publishes no exchange circuit band")

    instance.registry.get(silo).mode = SiloMode.LIVE

    # No aggregator -> no spot -> the LIVE band fails closed rather than reading
    # the modelled reference close.
    instance.bar_aggregator = None
    with pytest.raises(ValueError) as closed:
        instance.oms._enforce_circuit_band(spec, 1.0)
    assert "LIVE_REFERENCE_PRICE_UNAVAILABLE" in str(closed.value)

    live_price = 100.0
    instance.bar_aggregator = _QuotingAggregator(
        {(silo, symbol): int(live_price * 1_000_000)}
    )
    inside = live_price * (1.0 + (band_pct / 200.0))
    instance.oms._enforce_circuit_band(spec, inside)  # inside the band: accepted
    outside = live_price * (1.0 + (band_pct / 10.0))
    with pytest.raises(ValueError) as breach:
        instance.oms._enforce_circuit_band(spec, outside)
    assert "CIRCUIT_LIMIT_BREACHED" in str(breach.value)

    # The anchor really moved: a price inside the band the *live* spot defines is
    # judged by the live anchor, not by the static reference close.
    from core.market_features_store import reference_price

    static = float(reference_price(spec))
    if static > 0 and abs(static - live_price) / live_price > band_pct / 100.0 * 3:
        near_static = static * (1.0 + (band_pct / 200.0))
        # PAPER: the static reference anchors the band, so this passes...
        instance.registry.get(silo).mode = SiloMode.PAPER
        instance.oms._enforce_circuit_band(spec, near_static)
        # ...LIVE: the same price is far outside the live spot's band.
        instance.registry.get(silo).mode = SiloMode.LIVE
        with pytest.raises(ValueError) as anchored:
            instance.oms._enforce_circuit_band(spec, near_static)
        assert "CIRCUIT_LIMIT_BREACHED" in str(anchored.value)


# ---------------------------------------------------------------------------
# P0-10 -- SEBI 2026 gates, honest TOTP, loopback bind
# ---------------------------------------------------------------------------


def test_p0_10_orchestrator_wires_the_real_environment_gates(boot) -> None:
    from ring0_vault.kernel.exchange_ops_limiter import GlobalOpsTokenBucket
    from ring0_vault.ibor.ledger_outbox import TrancheGuard
    from ring0_vault.kernel.firewalls_and_oms import TrancheIndependenceGate

    instance, _app = boot("wired", fail_closed=False)
    firewall = instance.firewall
    assert firewall.calendar is not None
    assert isinstance(firewall.ops_bucket, GlobalOpsTokenBucket)
    assert isinstance(firewall.tranche_guard, TrancheGuard)
    assert isinstance(firewall.independence_gate, TrancheIndependenceGate)
    assert firewall.bus is instance.bus
    assert callable(firewall.clock_health)
    health = firewall.clock_health()
    assert health["ok"] is True
    assert health["source"] == "cpu"
    # Nothing is LIVE on a fresh paper boot, so the gates stay out of the way.
    assert firewall.live_silos() == frozenset()
    assert firewall._gate_active(SILO) is False


def test_p0_10_live_india_gates_close_the_venue_ops_egress_and_market_loopholes(
    boot,
) -> None:
    from ring0_vault.silos.silo_registry import SiloMode

    instance, _app = boot("sebi", fail_closed=False)
    firewall = instance.firewall
    instance.registry.get(SILO).mode = SiloMode.LIVE
    assert SILO in firewall.live_silos()

    registered = _proposal(algo_id="NIOS_REGISTERED_045", algo_kind="REGISTERED")

    # 1. A closed venue refuses a LIVE order outright.
    closed = firewall.preflight_checks(registered, now_ns=WEEKEND_NS)
    assert closed is not None
    assert "VENUE_CLOSED" in closed[1], closed

    # 2. No static egress allowlist configured is "not approved", not "anything".
    egress = firewall.preflight_checks(registered, now_ns=OPEN_NS)
    assert egress is not None
    assert "EGRESS_IP_NOT_WHITELISTED" in egress[1], egress

    firewall.egress_whitelist[SILO] = frozenset({"203.0.113.7"})
    firewall.egress_ip = "203.0.113.7"

    # 3. A raw MARKET algo order is prohibited by NSE/MSD/67753.
    market = firewall.preflight_checks(
        _proposal(
            algo_id="NIOS_REGISTERED_045", algo_kind="REGISTERED", order_type="MARKET"
        ),
        now_ns=OPEN_NS,
    )
    assert market is not None
    assert "MARKET_ORDER_PROHIBITED_NSE_67753" in market[1], market

    # A GENERIC algo id is not enough on a LIVE Indian silo.
    generic = firewall.preflight_checks(
        _proposal(algo_id="NIOS_GENERIC_ALGO", algo_kind="GENERIC"), now_ns=OPEN_NS
    )
    assert generic is not None
    assert "ALGO-ID-MISSING" in generic[1], generic

    # 4. The 10 OPS ceiling is enforced after the other gates pass.
    verdicts = [
        firewall.preflight_checks(registered, now_ns=OPEN_NS) for _ in range(14)
    ]
    assert any(item is None for item in verdicts), verdicts
    limited = [item for item in verdicts if item is not None]
    assert limited and any("OPS-LIMIT" in item[1] for item in limited), limited

    # A PAPER silo is unaffected by every one of those gates.
    instance.registry.get(SILO).mode = SiloMode.PAPER
    assert firewall._gate_active(SILO) is False
    assert firewall.preflight_checks(registered, now_ns=WEEKEND_NS) is None


def test_p0_10_connector_runtime_blocks_raw_market_indian_orders() -> None:
    from ring0_vault.silos.connector_runtime import ConnectorError, ConnectorRuntime

    live = ConnectorRuntime(connector_mode="SANDBOX_TESTNET", allow_network=True)
    with pytest.raises(ConnectorError) as rejected:
        live.place_order(
            silo=SILO,
            symbol="RELIANCE",
            side="BUY",
            qty=1,
            price=2_900.0,
            order_type="MARKET",
            algo_id="NIOS_REGISTERED_045",
        )
    assert rejected.value.code == "MARKET_ORDER_PROHIBITED_NSE_67753"

    # A LIMIT order is still accepted in the same mode (the transport check is
    # the next, unrelated gate).
    with pytest.raises(ConnectorError) as transport:
        live.place_order(
            silo=SILO,
            symbol="RELIANCE",
            side="BUY",
            qty=1,
            price=2_900.0,
            order_type="LIMIT",
            algo_id="NIOS_REGISTERED_045",
        )
    assert transport.value.code != "MARKET_ORDER_PROHIBITED_NSE_67753"

    # A strict offline replay enforces the same rule; a plain replay does not.
    strict = ConnectorRuntime(strict_nse_rules=True)
    with pytest.raises(ConnectorError) as strict_rejected:
        strict.place_order(
            silo=SILO,
            symbol="RELIANCE",
            side="BUY",
            qty=1,
            price=2_900.0,
            order_type="MARKET",
            algo_id="NIOS_REGISTERED_045",
        )
    assert strict_rejected.value.code == "MARKET_ORDER_PROHIBITED_NSE_67753"

    replay = ConnectorRuntime()
    order = replay.place_order(
        silo=SILO,
        symbol="RELIANCE",
        side="BUY",
        qty=1,
        price=2_900.0,
        order_type="MARKET",
        algo_id="NIOS_REGISTERED_045",
    )
    assert order["order_type"] == "MARKET"


def test_p0_10_unconfigured_totp_renewal_never_claims_a_broker_token() -> None:
    from ring0_vault.silos.key_vault.totp_renewal import (
        PreMarketTotpRenewal,
        TotpRenewalState,
    )

    machine = PreMarketTotpRenewal()
    record = machine.renew(SILO, "zerodha", now_ns=OPEN_NS, force=True)
    assert record.state is TotpRenewalState.FAILED
    assert record.renewed_at_utc == 0
    assert record.expires_at_utc == 0
    assert "MANUAL_2FA_REQUIRED" in record.last_error
    assert "RENEWAL_UNCONFIGURED" in record.last_error
    telemetry = machine.telemetry(now_ns=OPEN_NS)
    assert telemetry["renewer_configured"] is False
    assert telemetry["manual_2fa_required"] is True
    assert telemetry["live_count"] == 0
    assert telemetry["failed_count"] >= 1

    # The identical state machine still renews when a real renewal is injected.
    honest = PreMarketTotpRenewal(renewer=lambda silo, venue: True)
    renewed = honest.renew(SILO, "zerodha", now_ns=OPEN_NS, force=True)
    assert renewed.state is TotpRenewalState.RENEWED
    assert renewed.renewed_at_utc > 0


def test_p0_10_launcher_defaults_to_loopback_only() -> None:
    import importlib

    run_nios = importlib.import_module("scripts.run_nios")
    assert run_nios.DEFAULT_HOST == "127.0.0.1"
    assert "0.0.0.0" not in run_nios.DEFAULT_HOST
    assert "127.0.0.1" in run_nios.LOOPBACK_HOSTS
    # A non-loopback bind without the explicit opt-in is a fatal startup error.
    assert run_nios.run_server(host="0.0.0.0", port=8123, allow_remote=False) == 2
    assert run_nios.run_server(host="10.0.0.5", port=8123, allow_remote=False) == 2


# ---------------------------------------------------------------------------
# Release marker + headless purity
# ---------------------------------------------------------------------------


def test_suite45_release_marker_and_headless_purity() -> None:
    """The shipped markers say ``v4.8.3-V2.8`` and the tree is still headless."""

    import json

    dist = ROOT / "ring3_cockpit" / "ui" / "openalgo_shell" / "dist"
    manifest = json.loads((dist / "headless-manifest.json").read_text(encoding="utf-8"))
    assert manifest["release"] == RELEASE
    index_html = (dist / "index.html").read_text(encoding="utf-8")
    assert f'content="{RELEASE}"' in index_html
    assert f'"release": "{RELEASE}"' in index_html

    # Headless means headless: no application source, no bundle, no manifest.
    assert not (dist / "assets").exists()
    assert not (ROOT / "ring3_cockpit" / "ui" / "openalgo_shell" / "package.json").exists()
    assert "<script" not in index_html.lower()
    assert manifest["javascript"] == 0
