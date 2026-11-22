"""NIOS V2.8 -- Suite 46: honest health/readiness, graceful SSE shutdown, silent-error
closure and buildable pure-headless Docker (``P0-13``, ``P0-14``).

Every assertion here is a real, non-mocked proof against the shipped objects:

* **P0-13 honest readiness** -- ``GET /api/v2/cockpit/health`` no longer hardcodes
  ``"ok": True``.  A healthy runtime answers ``200``; an intentional operator
  ``HALTED`` also answers ``200`` (with ``status == "HALTED"``) because a kill
  switch is not an outage; a closed IBOR database, a non-zero persistence counter
  or an unusable data directory answers a real ``503`` with the exact failing
  check named in ``degraded_reasons``.  An empty grounding ledger reports
  ``verified: False`` / ``status: "EMPTY"`` instead of claiming cryptographic
  certainty over zero packets.
* **P0-13 honest clock** -- the broker handshake clock skew is read from
  ``core.clock_health``; the old SHA-256 "measurement" is gone from the source.
* **Graceful SSE shutdown** -- a real ``scripts/run_nios.py`` subprocess with a
  live ``/api/v2/cockpit/stream`` client stops in bounded time instead of hanging
  on a stream that is designed never to end, and every SSE route is counted by
  ``active_streams()``.
* **Silent-error closure** -- a raising autopilot tick is counted, published and
  alerted instead of being swallowed by ``except Exception: pass``.
* **P0-14 packaging** -- the Dockerfile is a pure headless, non-root, pinned
  image with no Node/npm stage; every read-only compose service owns a writable
  volume; the ignore files exclude state, secrets and dead donor binaries.

Fully offline and deterministic: no socket is opened except the loopback HTTP
calls to the subprocess this suite itself starts, ``connector_mode`` stays
``OFFLINE_REPLAY``, ``probe=False``, and ``NIOS_LLM_LIVE`` is never set.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RELEASE = "v4.8.3-V2.8"
DOCKER_DIR = ROOT / "docker"
DOCKERFILE = DOCKER_DIR / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"
LOCK = ROOT / "requirements.lock.txt"
DIST = ROOT / "ring3_cockpit" / "ui" / "openalgo_shell" / "dist"

OPERATOR = {
    "username": "suite46.operator",
    "password": "Suite46-Operator-V2.8",
    "live_pin": "4417",
}


# ---------------------------------------------------------------------------
# environment + fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Nothing in this suite may reach a network, an LLM or a shared vault."""

    monkeypatch.delenv("NIOS_LLM_LIVE", raising=False)
    monkeypatch.delenv("NIOS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("NIOS_EGRESS_IP", raising=False)
    monkeypatch.setenv("NIOS_OPERATOR_AUTH_DIR", str(tmp_path / "operator-auth"))
    yield
    assert "NIOS_LLM_LIVE" not in os.environ


@pytest.fixture()
def boot(tmp_path: Path):
    """An isolated orchestrator plus a real FastAPI app on top of it."""

    from core.orchestrator import NIOSCoreOrchestrator
    from ring0_vault.silos.key_vault.operator_auth import OperatorAuth
    from ring3_cockpit.gateway.control_plane import create_app

    created: list[tuple[object, object]] = []

    def _make(name: str, *, fail_closed: bool = False):
        workspace = tmp_path / f"ws-{name}"
        workspace.mkdir(parents=True, exist_ok=True)
        instance = NIOSCoreOrchestrator(
            workspace=workspace,
            key_vault_root=tmp_path / f"kv-{name}",
            clean_slate=True,
        )
        instance.control._operator_auth = OperatorAuth(tmp_path / f"operator-{name}")
        app = create_app(instance.control, fail_closed_before_setup=fail_closed)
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


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


# ---------------------------------------------------------------------------
# P0-13 -- honest health and readiness
# ---------------------------------------------------------------------------


def test_healthy_runtime_reports_measured_readiness(boot):
    """``ok`` is computed from live state, never hardcoded."""

    _instance, app = boot("healthy")
    with _client(app) as client:
        health = client.get("/api/v2/cockpit/health")
        assert health.status_code == 200, health.text
        body = health.json()
        assert body["ok"] is True
        assert body["status"] in {"ARMED", "HALTED"}
        assert body["degraded_reasons"] == []

        readiness = body["readiness"]
        assert readiness["ok"] is True
        assert readiness["status"] == "READY"
        # Every invariant is really probed.
        assert set(readiness["checks"]) >= {
            "state_journal",
            "saga_journal",
            "alert_center",
            "runtime_settings",
            "wal",
            "data_dir",
            "ledger",
            "disk",
            "grounding",
        }
        assert all(readiness["checks"].values())
        assert readiness["persist_errors"]["total"] == 0
        assert readiness["detail"]["ledger"]["select_ok"] is True
        assert readiness["detail"]["data_dir"]["writable"] is True
        assert readiness["detail"]["wal"]["status"] in {"OK", "UNOPENED"}
        # A healthy host has real headroom above the real floor.
        assert readiness["disk_free_bytes"] > readiness["disk_floor_bytes"]

        status = client.get("/api/v2/status")
        assert status.status_code == 200, status.text
        status_body = status.json()
        assert status_body["ok"] is True
        assert status_body["readiness"]["ok"] is True
        assert status_body["persist_errors"]["total"] == 0
        assert status_body["degraded_reasons"] == []


def test_grounding_ledger_never_claims_verification_when_empty(boot):
    """An empty ledger has verified nothing; the payload must say so."""

    _instance, app = boot("grounding")
    with _client(app) as client:
        readiness = client.get("/api/v2/cockpit/health").json()["readiness"]
    grounding = readiness["grounding"]
    assert grounding["entries"] == 0
    assert grounding["verified"] is False
    assert grounding["status"] == "EMPTY"
    # Backward-compatible keys stay present.
    assert set(grounding) >= {"entries", "verified", "status"}


def test_operator_halt_stays_http_200(boot):
    """An intentional kill switch is a healthy system, not a degraded one."""

    from ring3_cockpit.gateway.control_plane import KillSwitchRequest

    instance, app = boot("halted")
    control = instance.control
    report = control.kill(
        KillSwitchRequest(confirm=True, reason="suite46 halt", flatten=False)
    )
    assert report["status"] == "HALTED"
    assert report["audit_errors"] == 0

    with _client(app) as client:
        health = client.get("/api/v2/cockpit/health")
        assert health.status_code == 200, health.text
        body = health.json()
        assert body["ok"] is True
        assert body["status"] == "HALTED"
        assert body["readiness"]["ok"] is True


def test_closed_ledger_degrades_health_and_status_to_503(boot):
    """A closed IBOR database is a real outage: both surfaces answer 503."""

    instance, app = boot("closed-ledger")
    instance.control.ledger.store.close()

    with _client(app) as client:
        health = client.get("/api/v2/cockpit/health")
        assert health.status_code == 503, health.text
        body = health.json()
        assert body["ok"] is False
        assert body["status"] == "DEGRADED"
        assert "LEDGER_UNAVAILABLE" in body["degraded_reasons"]
        assert body["readiness"]["checks"]["ledger"] is False

        status = client.get("/api/v2/status")
        assert status.status_code == 503, status.text
        status_body = status.json()
        assert status_body["ok"] is False
        assert "LEDGER_UNAVAILABLE" in status_body["degraded_reasons"]


def test_persistence_errors_degrade_readiness(boot):
    """A swallowed journal write must be visible as degraded readiness."""

    instance, app = boot("persist-errors")
    control = instance.control
    control.persist_errors = 3
    control.last_persist_error = r"disk full writing C:\Users\operator\secret\state.db"

    with _client(app) as client:
        health = client.get("/api/v2/cockpit/health")
        assert health.status_code == 503, health.text
        body = health.json()
        assert body["ok"] is False
        assert "STATE_JOURNAL_PERSIST_ERRORS" in body["degraded_reasons"]
        assert body["readiness"]["persist_errors"]["state_journal"] == 3
        # The raw path is redacted out of every published field.
        serialised = json.dumps(body)
        assert "C:\\\\Users" not in serialised
        assert "C:\\Users" not in serialised


def test_unusable_data_directory_degrades_readiness(boot, tmp_path: Path):
    """A data directory that cannot be written is a real degraded state."""

    instance, app = boot("unwritable")
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    # The nearest existing ancestor is a *file*, so no write can ever succeed.
    instance.control._readiness_data_dir_override = blocker / "data"

    with _client(app) as client:
        health = client.get("/api/v2/cockpit/health")
        assert health.status_code == 503, health.text
        body = health.json()
        assert body["ok"] is False
        assert "DATA_DIR_NOT_WRITABLE" in body["degraded_reasons"]
        assert body["readiness"]["detail"]["data_dir"]["probe"] == "NOT_A_DIRECTORY"


def test_wal_integrity_check_is_a_real_sqlite_probe():
    """``PRAGMA integrity_check`` must reject a corrupt file, not assume health."""

    from ring3_cockpit.gateway.control_plane import (
        _sqlite_integrity_ok,
        _sqlite_select_ok,
    )

    connection = sqlite3.connect(":memory:")
    try:
        assert _sqlite_integrity_ok(connection) is True
        assert _sqlite_select_ok(connection) is True
        connection.execute("CREATE TABLE t (v INTEGER)")
        connection.execute("INSERT INTO t VALUES (1)")
        assert _sqlite_integrity_ok(connection) is True
    finally:
        connection.close()
    # A closed handle can never be "ok".
    assert _sqlite_integrity_ok(connection) is False
    assert _sqlite_select_ok(connection) is False
    assert _sqlite_integrity_ok(None) is False


def test_readiness_report_never_raises(boot):
    """A probe that explodes degrades the verdict instead of a 500."""

    instance, _app = boot("probe-raises")
    control = instance.control

    def _boom() -> Path:
        raise RuntimeError(r"exploded at C:\Users\operator\secret")

    control._readiness_data_dir = _boom  # type: ignore[method-assign]
    report = control.readiness_report()
    assert report["ok"] is False
    assert report["status"] == "DEGRADED"
    assert report["degraded_reasons"] == ["READINESS_PROBE_FAILED"]
    assert "C:\\Users" not in json.dumps(report)


# ---------------------------------------------------------------------------
# P0-13 -- the broker clock is measured, never hashed
# ---------------------------------------------------------------------------


def test_clock_skew_path_has_no_hash_fabrication():
    """The SHA-256 "measurement" must be gone from the clock-skew code path."""

    source = (ROOT / "ring3_cockpit" / "gateway" / "control_plane.py").read_text(
        encoding="utf-8"
    )
    assert '_stable_unit(venue, "clock_skew")' not in source
    assert "4.0 + 11.0 * _stable_unit" not in source
    # The honest replacement is present and imports the real probe.
    assert "from core.clock_health import" in source
    assert '"UNMEASURED"' in source


def test_broker_handshake_reports_a_real_clock_reading(boot):
    """The published skew equals what ``core.clock_health`` actually measured."""

    from core.clock_health import clock_health

    _instance, app = boot("handshake")
    measured = clock_health()
    with _client(app) as client:
        response = client.post(
            "/api/v2/control/brokers/handshake",
            json={"venue": "binance", "operator": "suite46", "dry_run": True},
        )
        if response.status_code == 404:  # pragma: no cover - route alias drift
            pytest.skip("handshake route not mounted in this build")
        assert response.status_code == 200, response.text
        skew = response.json()["clock_skew"]
    assert skew["source"] == measured["source"]
    assert skew["budget_ms"] == measured["budget_ms"]
    assert skew["status"] == "MEASURED"
    # The reading is the live host measurement, not a hash.  ``time.time_ns`` has
    # ~15 ms granularity on Windows, so the two samples may differ by one tick;
    # a fabricated 4-15 ms constant could never track the clock like this.
    assert isinstance(skew["venue_skew_ms"], int)
    assert abs(skew["venue_skew_ms"] - measured["offset_ms"]) <= 64
    assert skew["venue_skew_ms"] == skew["host_offset_ms"]
    assert skew["within_budget"] is True


# ---------------------------------------------------------------------------
# graceful shutdown + stream accounting
# ---------------------------------------------------------------------------


def test_every_stream_generator_is_counted_and_drains_to_zero(boot):
    """``active_streams()`` reflects the cockpit hub, the typed hub and MCP SSE."""

    from fastapi import FastAPI

    from ring3_cockpit.gateway.mcp_bridge import MCPBridge

    instance, app = boot("streams")
    control = instance.control
    assert control.active_streams() == 0

    async def _drain_cockpit() -> list[int]:
        seen: list[int] = []
        generator = control.stream(fps=120, frames=3)
        try:
            async for _chunk in generator:
                seen.append(control.active_streams())
        finally:
            await generator.aclose()
        return seen

    async def _drain_typed() -> list[int]:
        seen: list[int] = []
        generator = control.typed_stream(max_events=2, fps=120)
        try:
            async for _chunk in generator:
                seen.append(control.active_streams())
        finally:
            await generator.aclose()
        return seen

    cockpit = asyncio.run(_drain_cockpit())
    assert cockpit and min(cockpit) >= 1
    assert control.active_streams() == 0

    typed = asyncio.run(_drain_typed())
    assert typed and min(typed) >= 1
    assert control.active_streams() == 0

    bridge = MCPBridge(control)
    # A dedicated app: ``create_app`` already mounts the control plane's own MCP
    # bridge, and FastAPI serves the *first* matching route.
    mcp_app = bridge.register_routes(FastAPI())
    observed: dict[str, int] = {}

    def _probe() -> list[dict]:
        observed["active"] = control.active_streams()
        return []

    bridge.list_tools = _probe  # type: ignore[method-assign]
    with _client(mcp_app) as client:
        response = client.get("/api/v2/mcp/sse")
        assert response.status_code == 200, response.text
        assert "event: endpoint" in response.text
    assert observed["active"] == 1
    assert control.active_streams() == 0


def test_shutdown_flag_breaks_an_open_stream_within_250ms(boot):
    """A shutdown request must end an unbounded stream almost immediately."""

    instance, _app = boot("shutdown-flag")
    control = instance.control
    assert control.shutdown_requested() is False

    async def _open_then_stop() -> float:
        generator = control.typed_stream(fps=1)  # 1 fps: one frame per second
        started = 0.0
        try:
            await generator.__anext__()
            started = time.perf_counter()
            control.request_shutdown()
            with pytest.raises(StopAsyncIteration):
                await generator.__anext__()
        finally:
            await generator.aclose()
        return time.perf_counter() - started

    elapsed = asyncio.run(_open_then_stop())
    assert elapsed < 0.25, elapsed
    assert control.active_streams() == 0
    control.clear_shutdown()
    assert control.shutdown_requested() is False


def test_fastapi_lifespan_raises_the_shutdown_flag(boot):
    """Leaving the ASGI lifespan is what sets the flag in production."""

    instance, app = boot("lifespan")
    control = instance.control
    with _client(app):
        assert control.shutdown_requested() is False
    assert control.shutdown_requested() is True


def test_autopilot_tick_failure_is_recorded_and_alerted(boot):
    """A raising tick must be counted, published and alerted -- never swallowed."""

    from ring3_cockpit.gateway.control_plane import autopilot_paper_loop

    instance, _app = boot("autopilot-errors")
    control = instance.control
    control._autopilot_override = True
    calls = {"n": 0}

    def _raising_tick(*_args, **_kwargs):
        calls["n"] += 1
        raise RuntimeError(r"tape exploded under C:\Users\operator\secret")

    control.autopilot_tick = _raising_tick  # type: ignore[method-assign]

    asyncio.run(autopilot_paper_loop(control, interval_s=0.25, max_rounds=1))

    assert calls["n"] == 1
    assert control._autopilot_errors == 1
    state = control.autopilot_state()
    assert state["autopilot_errors"] == 1
    assert state["last_autopilot_error"]
    assert "RuntimeError" in state["last_autopilot_error"]
    assert "C:\\Users" not in state["last_autopilot_error"]

    alerts = control.alert_center
    assert "AUTOPILOT_TICK_FAILED" in set(alerts.codes())


def test_kill_switch_audit_failure_is_reported(boot):
    """A dropped kill-switch audit write is counted, never silently lost."""

    from ring3_cockpit.gateway.control_plane import KillSwitchRequest

    instance, _app = boot("kill-audit")
    control = instance.control

    def _boom(*_args, **_kwargs):
        raise OSError(r"audit sink unavailable at C:\Users\operator\secret")

    control.oms.record_execution = _boom  # type: ignore[method-assign]
    report = control.kill(
        KillSwitchRequest(confirm=True, reason="suite46 audit", flatten=False)
    )
    assert report["status"] == "HALTED"
    assert report["audit_errors"] == 1
    assert "OSError" in report["last_audit_error"]
    assert "C:\\Users" not in report["last_audit_error"]
    assert report["within_budget"] is True


def test_http_5xx_details_carry_no_local_paths():
    """No 5xx ``detail`` may be built from a raw exception string."""

    source = (ROOT / "ring3_cockpit" / "gateway" / "control_plane.py").read_text(
        encoding="utf-8"
    )
    assert ': {type(exc).__name__}: {exc}"' not in source
    assert 'detail=f"vault rotation aborted: {exc}"' not in source
    assert "_public_error_detail(" in source

    from ring3_cockpit.gateway.control_plane import _public_error_detail

    detail = _public_error_detail(
        "option pricing failed", OSError(r"[WinError 2] missing C:\Users\me\x.db")
    )
    assert detail.startswith("option pricing failed [OSError]:")
    assert "C:\\Users" not in detail


# ---------------------------------------------------------------------------
# graceful shutdown of a REAL launcher subprocess
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def _http_json(url: str, *, timeout: float = 5.0) -> tuple[int, dict]:
    import httpx

    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.get(url)
            try:
                payload = response.json()
            except ValueError:  # pragma: no cover - non-JSON error body
                payload = {}
            return response.status_code, payload
    except httpx.HTTPError:
        # "Not listening yet" and "already gone" are both normal during boot and
        # shutdown; the caller polls against a deadline.
        return 0, {}


def _wait_until(predicate, *, deadline_s: float, interval_s: float = 0.2) -> bool:
    """Poll a short check against a deadline (never a fixed sleep)."""

    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def test_real_launcher_stops_cleanly_with_an_open_sse_client(tmp_path: Path):
    """A live SSE client must not turn a Ctrl-Break into a 25 s hang."""

    if os.name != "nt":  # pragma: no cover - CTRL_BREAK is the Windows path
        pytest.skip("Windows-only console signal path")

    operator_auth = tmp_path / "operator-auth"
    operator_auth.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "data"
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env.update(
        {
            "NIOS_DATA_DIR": str(data_dir),
            "NIOS_OPERATOR_AUTH_DIR": str(operator_auth),
            "NIOS_LLM_LIVE": "",
            "PYTHONPATH": str(ROOT),
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        }
    )
    env.pop("NIOS_LLM_LIVE", None)

    port = _free_port()
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    stdout_path = tmp_path / "launcher.out"
    handle = stdout_path.open("w", encoding="utf-8", errors="replace")
    process = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "scripts" / "run_nios.py"),
            "--port",
            str(port),
            "--workspace",
            str(workspace),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )

    base = f"http://127.0.0.1:{port}"
    stream_stop = threading.Event()
    stream_ready = threading.Event()
    stream_errors: list[str] = []

    def _consume_stream() -> None:
        import httpx

        try:
            with httpx.Client(timeout=httpx.Timeout(20.0, read=60.0)) as client:
                with client.stream("GET", f"{base}/api/v2/cockpit/stream") as response:
                    for _chunk in response.iter_raw():
                        stream_ready.set()
                        if stream_stop.is_set():
                            break
        except Exception as exc:  # pragma: no cover - reported by the assertion
            stream_errors.append(f"{type(exc).__name__}: {exc}")

    reader = threading.Thread(target=_consume_stream, daemon=True)
    elapsed_exit: float | None = None
    try:
        booted = _wait_until(
            lambda: _http_json(f"{base}/api/v2/cockpit/health")[0] in (200, 503),
            deadline_s=120.0,
        )
        if not booted:  # pragma: no cover - a failed boot reports its own log
            handle.flush()
            pytest.fail(
                f"launcher never answered on {base}\n"
                f"{stdout_path.read_text(encoding='utf-8', errors='replace')[-4000:]}"
            )

        # A fresh install answers 401 to the stream until an operator exists.
        import httpx

        with httpx.Client(timeout=10.0) as client:
            setup = client.post(
                f"{base}/api/v2/auth/setup", json=dict(OPERATOR)
            )
            assert setup.status_code in (200, 201, 409), setup.text

        reader.start()
        assert stream_ready.wait(30.0), (
            "the SSE client never received a frame: " + "; ".join(stream_errors)
        )

        counted = _wait_until(
            lambda: (_http_json(f"{base}/api/v2/status")[1].get("active_streams", 0) or 0)
            >= 1,
            deadline_s=10.0,
        )
        assert counted, "active_streams() never counted the live SSE client"

        started = time.monotonic()
        process.send_signal(getattr(__import__("signal"), "CTRL_BREAK_EVENT"))
        try:
            returncode = process.wait(timeout=8.0)
        except subprocess.TimeoutExpired:  # pragma: no cover - the bug being fixed
            process.kill()
            process.wait(timeout=10.0)
            pytest.fail(
                "the launcher did not stop within 8 s while an SSE client was open "
                "(the unbounded uvicorn graceful-shutdown regression)"
            )
        elapsed_exit = time.monotonic() - started
        assert returncode == 0, (
            f"clean shutdown must exit 0, got {returncode}\n"
            f"{stdout_path.read_text(encoding='utf-8', errors='replace')[-4000:]}"
        )
        assert elapsed_exit <= 8.0, elapsed_exit
        assert _wait_until(lambda: _port_is_free(port), deadline_s=5.0), (
            f"port {port} was still bound after shutdown"
        )
    finally:
        stream_stop.set()
        if process.poll() is None:  # pragma: no cover - failure cleanup
            process.kill()
            process.wait(timeout=10.0)
        if reader.ident is not None:
            reader.join(timeout=10.0)
        handle.close()
        shutil.rmtree(workspace, ignore_errors=True)

    assert process.returncode == 0
    assert elapsed_exit is not None and elapsed_exit <= 8.0


# ---------------------------------------------------------------------------
# P0-14 -- buildable pure-headless Docker + repo hygiene
# ---------------------------------------------------------------------------


def _pinned_requirement_lines() -> list[tuple[int, str]]:
    return [
        (number, line.strip())
        for number, line in enumerate(
            LOCK.read_text(encoding="utf-8").splitlines(), start=1
        )
        if line.strip() and not line.strip().startswith("#")
    ]


def test_dockerfile_is_pure_headless_and_non_root():
    text = DOCKERFILE.read_text(encoding="utf-8")
    lowered = text.lower()
    assert "package.json" not in lowered
    assert re.search(r"\bnpm\b", lowered) is None
    assert re.search(r"\bnode(js)?\b", lowered) is None
    assert "FROM python:3.12-slim" in text
    assert re.search(r"^USER\s+nios\s*$", text, flags=re.MULTILINE)
    assert "10001" in text
    assert "ENV NIOS_DATA_DIR=/var/lib/nios" in text
    assert "ENV PYTHONDONTWRITEBYTECODE=1" in text
    assert "ENV PYTHONUNBUFFERED=1" in text
    assert "EXPOSE 8001" in text
    assert "requirements.lock.txt" in text
    assert "HEALTHCHECK" in text
    assert "/api/v2/cockpit/health" in text
    assert 'CMD ["python", "scripts/run_nios.py", "--port", "8001"]' in text
    # The image must never ship the test suite or the frontend shell.
    assert "COPY tests" not in text
    assert "openalgo_shell" not in lowered


def test_requirements_lock_is_fully_pinned():
    assert LOCK.is_file(), "requirements.lock.txt is missing"
    lines = _pinned_requirement_lines()
    assert lines, "requirements.lock.txt holds no requirements"
    for number, line in lines:
        assert re.fullmatch(r"[A-Za-z0-9_.\-]+==[0-9][^\s]*", line), (
            f"requirements.lock.txt:{number} is not pinned: {line!r}"
        )


def test_compose_read_only_services_have_writable_state():
    import yaml

    document = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = document.get("services") or {}
    assert services, "docker-compose.yml declares no services"
    volumes = set((document.get("volumes") or {}).keys())
    read_only = {
        name: spec for name, spec in services.items() if spec.get("read_only") is True
    }
    assert read_only, "no read_only service to verify"
    for name, spec in read_only.items():
        mounts = spec.get("volumes") or []
        assert any("/var/lib/nios" in str(mount) for mount in mounts), (
            f"service {name!r} is read_only but mounts no writable "
            "/var/lib/nios volume"
        )
        for mount in mounts:
            if "/var/lib/nios" in str(mount):
                source = str(mount).split(":", 1)[0]
                assert source in volumes, (
                    f"service {name!r} mounts undeclared volume {source!r}"
                )
        tmpfs = spec.get("tmpfs") or []
        assert any("/tmp" in str(entry) for entry in tmpfs), (
            f"service {name!r} has no /tmp tmpfs"
        )
        environment = spec.get("environment") or {}
        if isinstance(environment, list):
            environment = dict(
                str(item).split("=", 1) for item in environment if "=" in str(item)
            )
        assert environment.get("NIOS_DATA_DIR") == "/var/lib/nios"

    ring3 = services.get("ring3-cockpit") or services.get("ring3")
    assert ring3 is not None, "no ring3 service in docker-compose.yml"
    healthcheck = ring3.get("healthcheck") or {}
    probe = json.dumps(healthcheck)
    assert "/api/v2/cockpit/health" in probe
    for name, spec in services.items():
        if name == "ring3-cockpit":
            continue
        healthcheck = spec.get("healthcheck") or {}
        command = json.dumps(healthcheck.get("test") or [])
        if not command:
            continue
        assert "import" in command or "/api/v2/cockpit/health" in command, (
            f"service {name!r} healthcheck is not a real probe: {command}"
        )


def test_ignore_files_exclude_state_secrets_and_donor_binaries():
    docker_ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    git_ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    required_images = (
        ".git",
        "data/",
        "operator_vault/",
        ".env",
        "tests/",
        "__pycache__",
        "*.pyc",
        "vnpy_ctp",
    )
    for token in required_images:
        assert token in docker_ignore, f".dockerignore is missing {token!r}"
    for token in ("operator_vault/", "data/", ".env"):
        assert token in git_ignore, f".gitignore is missing {token!r}"


def test_docker_build_check_is_optional_offline():
    """``docker build --check`` runs only when a daemon is actually reachable."""

    docker = shutil.which("docker")
    if docker is None:  # pragma: no cover - no docker on this host
        pytest.skip("docker CLI is not installed")

    probe = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [docker, "info", "--format", "{{.ServerVersion}}"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if probe.returncode != 0:  # pragma: no cover - daemon offline
        pytest.skip("docker daemon is not reachable")

    checked = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [docker, "build", "--check", "-f", str(DOCKERFILE), str(ROOT)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert checked.returncode == 0, (checked.stdout or "") + (checked.stderr or "")


# ---------------------------------------------------------------------------
# pure-headless hygiene
# ---------------------------------------------------------------------------


def test_repository_stays_pure_headless():
    shell = ROOT / "ring3_cockpit" / "ui" / "openalgo_shell"
    assert not (shell / "src").exists()
    assert not (shell / "dist" / "assets").exists()
    assert not shell.joinpath("package.json").exists()
    index = (DIST / "index.html").read_text(encoding="utf-8")
    assert "<script" not in index.lower()
    manifest = json.loads((DIST / "headless-manifest.json").read_text(encoding="utf-8"))
    assert manifest["release"] == RELEASE
    assert f'content="{RELEASE}"' in index
    nested = [
        path for path in ROOT.rglob(".git") if path.is_dir() and path != ROOT / ".git"
    ]
    assert nested == [], f"nested .git directories present: {nested}"
