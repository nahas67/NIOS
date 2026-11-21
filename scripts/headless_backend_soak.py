#!/usr/bin/env python3
"""NIOS Ring 3 headless-backend soak harness (``V2.8``).

ONE RUN = TWO BOOTS OF THE REAL GATEWAY AGAINST ONE ISOLATED DATA ROOT.

``BOOT #1 - concurrent load and invariant stress``
    ``auth/setup`` then ``auth/login/paper`` (keeping the ``nios_session`` cookie
    and echoing the G11 ``X-NIOS-CSRF`` header), paper-fund the four silos, open
    four SSE readers, then fire >= 40 mixed requests across >= 12
    barrier-synchronised workers: duplicate-idempotency storms on
    ``control/orders/paper`` and ``control/trades/close`` (including a cold burst
    at the first use of the lazily-built saga coordinator), concurrent WAL
    mutations (alerts, logbook, ticks, missions + plannotator override, memory
    compaction, post-mortem events) and concurrent reads.
    Asserted: zero 5xx, zero ``SQLITE_BUSY``/``database is locked``, zero
    non-zero ``persist_errors``, exactly one booking per idempotency key, a
    holding ledger invariant, drained SSE readers, gzip on the 274-instrument
    catalogue, and a working (then no-op) saga compensation.

``BOOT #2 - hard-restart durable-state proof``
    Stop boot #1, assert the port is free, boot again on the SAME data root.
    Log in with the boot #1 credential (no second ``setup``) to prove the Ring 0
    operator vault survived; then verify WAL durability (``journal_mode``,
    ``synchronous``, ``integrity_check``, migration count), logbook entries,
    settled sagas, alerts + acks, runtime settings, the ``EntityMemoryGraph``
    truths (byte-identical ``truth_sha256``), the episodic override, and the
    persisted closed bars.  ``auth/login/live`` must pass three-factor auth and
    ``control/workspace/reset`` must return a clean-slate zero state while
    preserving the migration ledger.

EXACT COMMANDS
--------------
    C:\\Users\\nahas\\AppData\\Local\\Temp\\opencode\\nios-venv\\Scripts\\python.exe ^
        scripts\\headless_backend_soak.py

    ... options: --port 8001 --workers 12 --keep --verbose

Exit code is 0 only when every check passes; any defect exits 1.  Offline-safe:
no network egress, no secret file read, and every path it writes is pinned
inside one ``tempfile.mkdtemp`` root (``NIOS_DATA_DIR``, ``NIOS_JOURNAL_PATH``,
``NIOS_OPERATOR_AUTH_DIR``, ``--workspace``) that it deletes in a ``finally``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

READY_TIMEOUT_S, READY_POLL_S, STOP_TIMEOUT_S = 120.0, 0.25, 30.0
REQUEST_TIMEOUT_S, SSE_JOIN_TIMEOUT_S, STORM_JOIN_TIMEOUT_S = 120.0, 90.0, 240.0
MIN_WORKERS, MIN_REQUESTS, BARRIER_TIMEOUT_S, SSE_WAIT_S = 12, 40, 30.0, 120.0
CSRF_HEADER, SESSION_COOKIE = "X-NIOS-CSRF", "nios_session"
JOURNAL_NAME = "nios_workstation_journal.json"

OPERATOR = {"username": "soak.operator", "password": "Soak-Operator-V2.8", "live_pin": "246813"}
SILOS = ("CRYPTO_BINANCE", "INDIA_ZERODHA_DHAN", "US_IBKR", "FX_MT5")
FUND_UNITS = 250_000.0

ORDER_KEY, CLOSE_KEY, CLOSE_KEY_FALLBACK = "soak-order-1", "soak-close-1", "soak-close-1-neutral"
#: A second key used by the ``cold`` burst: six identical closes fired at the
#: *first* use of the lazily-built saga coordinator, which is where a build race
#: would double-book.  The storm's own group is the warm control.
COLD_CLOSE_KEY = "soak-close-cold-1"
ORDER_BODY = {"silo": "CRYPTO_BINANCE", "symbol": "BTCUSDT", "side": "BUY", "quantity": 0.05,
              "order_style": "MAKER_PEG", "fill_immediately": True, "idempotency_key": ORDER_KEY}
CLOSE_BODY = {"silo": "CRYPTO_BINANCE", "symbol": "BTCUSDT", "gross_pnl_micros": 2_500_000,
              "notional_micros": 50_000_000, "side": "SELL", "regime": "TREND",
              "slippage_bps": 1.5, "idempotency_key": CLOSE_KEY}
#: The same close with a regime Ring 0's ``SplitPolicy`` accepts.  Only the
#: booking invariants use it; the spec payload above is always probed first.
CLOSE_BODY_NEUTRAL = dict(CLOSE_BODY, regime="NEUTRAL", idempotency_key=CLOSE_KEY_FALLBACK)

MISSION_ID, MISSION_TARGET_UNITS, MISSION_RISK_UNITS, MISSION_DAYS = "SOAK-MISSION-1", 1_000.0, 750.0, 30
DAY_NS = 86_400 * 1_000_000_000
STREAM_COUNT_KEYS = ("active_streams", "open_streams", "streams_active", "stream_count")
PROTECTED_FILES = (
    "core/temp_cleanup.py", "scripts/run_nios.py", "ring0_vault/ibor/tb_pg_provisioner.py",
    "core/orchestrator.py", "ring3_cockpit/gateway/v2_1_control.py",
    "ring0_vault/ibor/profit_split_saga.py", "core/llm_transport.py", "core/llm_api_config.py",
)


# --------------------------------------------------------------------------- reporting
class Report:
    """Thread-safe ``CHECK | RESULT | DETAIL`` table plus defect accounting."""

    def __init__(self, verbose: bool = False) -> None:
        self.rows: list[tuple[str, str, str]] = []
        self.defects: list[str] = []
        self.verbose = verbose
        self._lock = threading.Lock()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        with self._lock:
            self.rows.append((name, "PASS" if ok else "FAIL", detail))
            if not ok:
                self.defects.append(f"{name}: {detail}")
        return ok

    def info(self, name: str, detail: str = "") -> None:
        with self._lock:
            self.rows.append((name, "INFO", detail))

    def defect(self, name: str, detail: str) -> bool:
        """A check that cannot be evaluated, or a genuine server-side problem."""
        return self.check(name, False, f"DEFECT: {detail}")

    def log(self, message: str) -> None:
        if self.verbose:
            print(f"    . {message}", flush=True)

    def render(self) -> None:
        width = max([len(row[0]) for row in self.rows] + [5])
        print("\n" + "=" * 104)
        print(f"{'CHECK'.ljust(width)} | RESULT | DETAIL")
        print("-" * 104)
        for name, result, detail in self.rows:
            print(f"{name.ljust(width)} | {result.ljust(6)} | {detail}")
        print("=" * 104)
        passed = sum(1 for row in self.rows if row[1] == "PASS")
        if self.defects:
            print(f"\nDEFECTS ({len(self.defects)}):")
            for defect in self.defects:
                print(f"  * {defect}")
            print(f"\nHEADLESS SOAK: FAIL ({len(self.defects)} defects, {passed} passed)")
        else:
            print(f"\nHEADLESS SOAK: PASS ({passed} checks)")


def _short(value: object, limit: int = 180) -> str:
    text = str(value).replace("\n", " ").replace("\r", " ")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _keys_of(payload: object) -> list[str]:
    return sorted(payload.keys()) if isinstance(payload, dict) else [type(payload).__name__]


def _csrf_token_for(token: str) -> str:
    """Exactly what ``NiosCsrfASGIMiddleware`` computes, imported if cheap."""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from ring3_cockpit.gateway.v2_1_control import csrf_token_for as impl

        return str(impl(token))
    except Exception:  # pragma: no cover - import is an optimisation only
        return hashlib.sha256(f"nios-csrf-v1:{token}".encode("utf-8")).hexdigest()[:32]


def _find_key(payload: object, names: tuple[str, ...], path: str = "") -> tuple[str, object] | None:
    """Depth-first search for the first of ``names`` anywhere in ``payload``."""
    if isinstance(payload, dict):
        for name in names:
            if name in payload:
                return (f"{path}.{name}".lstrip("."), payload[name])
        for key, value in payload.items():
            found = _find_key(value, names, f"{path}.{key}".lstrip("."))
            if found is not None:
                return found
    elif isinstance(payload, list):
        for index, value in enumerate(payload[:8]):
            found = _find_key(value, names, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _persist_errors(payload: object, path: str = "") -> list[str]:
    """Every non-zero ``persist_errors`` counter in a response body."""
    hits: list[str] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "persist_errors" and isinstance(value, int) and value:
                hits.append(f"{path}.{key}={value}".lstrip("."))
            hits.extend(_persist_errors(value, f"{path}.{key}".lstrip(".")))
    elif isinstance(payload, list):
        for index, value in enumerate(payload[:8]):
            hits.extend(_persist_errors(value, f"{path}[{index}]"))
    return hits


# --------------------------------------------------------------------------- HTTP
class Response:
    __slots__ = ("status", "body", "text", "encoding", "elapsed_ms", "error")

    def __init__(self, status: int, body: object, text: str, encoding: str, elapsed_ms: float,
                 error: str = "") -> None:
        self.status, self.body, self.text = status, body, text
        self.encoding, self.elapsed_ms, self.error = encoding, elapsed_ms, error

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def get(self, *path: str, default: object = None) -> object:
        node: object = self.body
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node


class Session:
    """One operator session: cookie + CSRF, one ``urllib`` request per call."""

    def __init__(self, base: str, label: str = "session") -> None:
        self.base, self.label, self.cookie, self.csrf = base.rstrip("/"), label, "", ""

    def adopt(self, cookie: str) -> None:
        self.cookie = str(cookie or "")
        self.csrf = _csrf_token_for(self.cookie) if self.cookie else ""

    def clone(self, label: str) -> "Session":
        twin = Session(self.base, label)
        twin.cookie, twin.csrf = self.cookie, self.csrf
        return twin

    def request(self, method: str, path: str, payload: object = None, *, accept_gzip: bool = False,
                csrf: bool = True, timeout: float = REQUEST_TIMEOUT_S) -> Response:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if accept_gzip:
            headers["Accept-Encoding"] = "gzip"
        if self.cookie:
            headers["Cookie"] = f"{SESSION_COOKIE}={self.cookie}"
            if csrf and self.csrf:
                headers[CSRF_HEADER] = self.csrf
        request = urllib.request.Request(f"{self.base}{path}", data=data, headers=headers,
                                         method=method.upper())
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
                for header in response.headers.get_all("Set-Cookie") or []:
                    if header.startswith(f"{SESSION_COOKIE}="):
                        self.adopt(header.split(";", 1)[0].split("=", 1)[1])
                if encoding == "gzip":
                    import gzip as _gzip

                    raw = _gzip.decompress(raw)
                text = raw.decode("utf-8", "replace")
                try:
                    body: object = json.loads(text) if text else {}
                except ValueError:
                    body = None
                return Response(response.status, body, text, encoding,
                                (time.perf_counter() - started) * 1000.0)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                error_body: object = json.loads(text) if text else {}
            except ValueError:
                error_body = None
            elapsed = (time.perf_counter() - started) * 1000.0
            return Response(exc.code, error_body, text,
                            (exc.headers.get("Content-Encoding") or "").strip().lower(), elapsed)
        except Exception as exc:  # noqa: BLE001 - a dead server is data, not a crash
            return Response(0, None, f"{type(exc).__name__}: {exc}", "",
                            (time.perf_counter() - started) * 1000.0, error=str(exc))

    def get(self, path: str, **kwargs: object) -> Response:
        return self.request("GET", path, None, **kwargs)  # type: ignore[arg-type]

    def post(self, path: str, payload: object = None, **kwargs: object) -> Response:
        return self.request("POST", path, payload if payload is not None else {}, **kwargs)  # type: ignore[arg-type]


class SseReader(threading.Thread):
    """One SSE consumer: counts typed ``data:`` frames and records the encoding."""

    def __init__(self, name: str, session: Session, path: str, expect: int) -> None:
        super().__init__(name=f"sse-{name}", daemon=True)
        self.reader_name, self.session, self.path, self.expect = name, session, path, max(1, expect)
        self.encoding, self.error, self.finished = "", "", False
        self.frames: list[object] = []
        self.bad_frames = 0

    def run(self) -> None:
        request = urllib.request.Request(f"{self.session.base}{self.path}",
                                         headers={"Accept": "text/event-stream"})
        try:
            with urllib.request.urlopen(request, timeout=SSE_JOIN_TIMEOUT_S) as response:
                self.encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        self.frames.append(json.loads(line[5:].strip()))
                    except ValueError:
                        self.bad_frames += 1
                    if len(self.frames) >= self.expect:
                        break
                self.finished = True
        except Exception as exc:  # noqa: BLE001 - a stream cut after its frames is a pass
            self.error = "" if self.frames else f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------- server child
def port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
            return True
        except OSError:
            return False


def wait_port_free(port: int, attempts: int = 40, interval: float = 0.25) -> bool:
    for _ in range(attempts):
        if port_is_free(port):
            return True
        time.sleep(interval)
    return port_is_free(port)


class Server:
    """One ``scripts/run_nios.py`` child process with captured output."""

    def __init__(self, port: int, dataroot: Path, boot: int) -> None:
        self.port, self.dataroot, self.boot = int(port), dataroot, boot
        self.stdout_path = dataroot / f"server-boot{boot}.stdout.log"
        self.stderr_path = dataroot / f"server-boot{boot}.stderr.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self._stdout = None
        self._stderr = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def environment(self) -> dict[str, str]:
        env = dict(os.environ)
        for name in ("NIOS_LLM_LIVE", "NIOS_PORT", "NIOS_HOST"):
            env.pop(name, None)
        env["NIOS_SHM_PREFIX"] = f"nios-soak-{os.getpid()}"
        env["PYTHONUNBUFFERED"] = "1"
        # Isolation: the durable journal, the working-memory WAL and the Ring 0
        # operator vault all default to repo/user paths.  Pin each inside the
        # soak root so the harness can delete exactly what it made.
        env["NIOS_DATA_DIR"] = str(self.dataroot / "data")
        env["NIOS_JOURNAL_PATH"] = str(self.dataroot / "data" / JOURNAL_NAME)
        env["NIOS_OPERATOR_AUTH_DIR"] = str(self.dataroot / "operator_vault")
        env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def start(self) -> None:
        self._stdout = self.stdout_path.open("wb")
        self._stderr = self.stderr_path.open("wb")
        self.proc = subprocess.Popen(
            [PYTHON, "scripts/run_nios.py", "--host", "127.0.0.1", "--port", str(self.port),
             "--workspace", str(self.dataroot / f"workspace-boot{self.boot}")],
            cwd=str(REPO_ROOT), env=self.environment(), stdout=self._stdout, stderr=self._stderr)

    def ready(self, session: Session) -> tuple[bool, float]:
        started = time.perf_counter()
        deadline = started + READY_TIMEOUT_S
        while time.perf_counter() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return False, (time.perf_counter() - started) * 1000.0
            if session.get("/api/v2/cockpit/health").status == 200:
                return True, (time.perf_counter() - started) * 1000.0
            time.sleep(READY_POLL_S)
        return False, (time.perf_counter() - started) * 1000.0

    def stop(self) -> str:
        proc = self.proc
        if proc is None:
            return "not started"
        outcome = "terminated"
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                outcome = "killed after timeout"
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:  # pragma: no cover
                    outcome = "unkillable"
        else:
            outcome = f"already exited rc={proc.returncode}"
        for handle in (self._stdout, self._stderr):
            try:
                if handle is not None:
                    handle.close()
            except Exception:  # pragma: no cover
                pass
        self._stdout = self._stderr = None
        return outcome

    def _tail(self, path: Path, limit: int) -> str:
        try:
            return path.read_text("utf-8", "replace")[-limit:]
        except OSError:
            return ""

    def stderr_tail(self, limit: int = 4000) -> str:
        return self._tail(self.stderr_path, limit)

    def stdout_tail(self, limit: int = 2500) -> str:
        return self._tail(self.stdout_path, limit)


# --------------------------------------------------------------------------- storm
class Storm:
    """Barrier-synchronised mixed load with per-call receipts."""

    def __init__(self, session: Session, workers: int, report: Report) -> None:
        self.session, self.report = session, report
        self.workers = max(MIN_WORKERS, int(workers))
        self.barrier: threading.Barrier | None = None
        self.local = threading.local()
        self.lock = threading.Lock()
        self.receipts: list[dict[str, object]] = []
        self.peak = 0

    def call(self, name: str, method: str, path: str, payload: object = None,
             session: Session | None = None, **kwargs: object) -> Response:
        worker = session or self.session
        started = time.perf_counter()
        response = worker.request(method, path, payload, **kwargs)  # type: ignore[arg-type]
        receipt = {"name": name, "method": method, "path": path, "status": response.status,
                   "elapsed_ms": response.elapsed_ms, "encoding": response.encoding,
                   "body": response.body, "text": response.text[:400], "error": response.error,
                   "started": started, "finished": time.perf_counter()}
        with self.lock:
            self.receipts.append(receipt)
            in_flight = sum(1 for row in self.receipts if float(row["finished"]) >= started)
            self.peak = max(self.peak, in_flight)
        self.report.log(f"{method:4} {path:50} -> {response.status:3} "
                        f"{response.elapsed_ms:7.1f}ms {len(response.text):6}B "
                        f"{response.encoding or '-'}")
        return response

    def run(self, tasks: list[tuple[str, object]]) -> None:
        if not getattr(self.local, "joined", False):
            try:
                if self.barrier is not None:
                    self.barrier.wait(timeout=BARRIER_TIMEOUT_S)
            except threading.BrokenBarrierError:
                self.report.log("barrier broke; continuing without a synchronised start")
            self.local.joined = True
        for _, action in tasks:
            action()  # type: ignore[operator]

    def fire(self, tasks: list[tuple[str, object]]) -> None:
        chunks: list[list[tuple[str, object]]] = [[] for _ in range(min(self.workers, len(tasks)) or 1)]
        for index, task in enumerate(tasks):
            chunks[index % len(chunks)].append(task)
        threads = [threading.Thread(target=self.run, args=(chunk,), name=f"soak-worker-{i}",
                                    daemon=True) for i, chunk in enumerate(chunks) if chunk]
        # Parties == live worker threads, so a small burst still overlaps for real.
        self.barrier = threading.Barrier(len(threads)) if threads else None
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=STORM_JOIN_TIMEOUT_S)
        self.report.log(f"storm: {len(tasks)} tasks over {len(threads)} threads")

    def by_name(self, prefix: str) -> list[dict[str, object]]:
        return [row for row in self.receipts if str(row["name"]).startswith(prefix)]


def _saga_id(response: dict[str, object]) -> str:
    body = response.get("body")
    saga = body.get("saga") if isinstance(body, dict) else None
    return str(saga.get("saga_id") or "") if isinstance(saga, dict) else ""


def _order_id(response: dict[str, object]) -> str:
    body = response.get("body")
    return str(body.get("order_id") or "") if isinstance(body, dict) else ""


def _flagged(response: dict[str, object], key: str) -> bool:
    body = response.get("body")
    return bool(body.get(key)) if isinstance(body, dict) else False


def _storm_tasks(session: Session, storm: Storm) -> list[tuple[str, object]]:
    """The mixed >= 40-request workload as ``(name, callable)`` pairs."""
    tick_base = time.time_ns() - 12 * 60 * 1_000_000_000

    def post(name: str, path: str, body: object, tag: str):
        return lambda: storm.call(name, "POST", path, body, session=session.clone(tag))

    def mission(index: int):
        def run() -> None:
            worker = session.clone(f"mission-{index}")
            mission_id = MISSION_ID if index == 0 else f"{MISSION_ID}-{index}"
            if not storm.call(f"mission.{index}.create", "POST", "/api/v2/missions", {
                    "mission_id": mission_id, "target_units": MISSION_TARGET_UNITS,
                    "deadline_utc": time.time_ns() + MISSION_DAYS * DAY_NS,
                    "risk_budget_units": MISSION_RISK_UNITS, "operator": OPERATOR["username"],
                    "silos": ["US_IBKR"], "notional_cap_units": 50_000.0,
                    "state": "APPROVE"}, session=worker).ok:
                return
            storm.call(f"mission.{index}.approve", "POST", f"/api/v2/missions/{mission_id}/approve",
                       {"operator": OPERATOR["username"], "state": "OVERRIDE",
                        "operator_note": "soak override", "excluded_symbols": ["DOGEUSDT"],
                        "reserve_split_override_bps": 7000}, session=worker)
        return run

    reads = ("/api/v2/status", "/api/v2/cockpit/overview", "/api/v2/instruments?limit=274",
             "/api/v2/analytics/performance", "/api/v2/memory/entities?limit=50",
             "/api/v2/memory/episodes?limit=50")
    tasks: list[tuple[str, object]] = []
    tasks += [(f"order.dup.{i}", post(f"order.dup.{i}", "/api/v2/control/orders/paper",
                                      ORDER_BODY, f"order-{i}")) for i in range(6)]
    # The spec payload says ``regime: "TREND"``: probed six times, and excluded
    # from the blanket zero-5xx assertion so the reason is reported once, by name.
    tasks += [(f"close.regime.{i}", post(f"close.regime.{i}", "/api/v2/control/trades/close",
                                         CLOSE_BODY, f"close-spec-{i}")) for i in range(6)]
    tasks += [(f"close.neutral.{i}", post(f"close.neutral.{i}", "/api/v2/control/trades/close",
                                          CLOSE_BODY_NEUTRAL, f"close-neutral-{i}")) for i in range(6)]
    tasks += [(f"alert.{i}", post(f"alert.{i}", "/api/v2/alerts", {
        "code": f"SOAK_ALERT_{i}", "severity": "WARNING", "silo": "US_IBKR", "message": "soak",
        "detail": {"i": i}}, f"alert-{i}")) for i in range(4)]
    tasks += [(f"logbook.{i}", post(f"logbook.{i}", "/api/v2/control/logbook/entry", {
        "silo": SILOS[i % len(SILOS)], "symbol": "SPY", "side": "LONG", "setup_strategy": "soak",
        "entry_price": 500.0 + i, "exit_price": 505.0 + i, "quantity": 10.0,
        "stop_loss": 495.0 + i, "thesis": f"soak thesis {i}", "lessons_learned": "soak",
        "workspace": "PAPER"}, f"logbook-{i}")) for i in range(4)]

    def tick_series(symbol: str, index: int):
        """Four ticks 130 s apart, in order: each one rolls the 1m bucket, so
        real closed bars exist to be proven durable across the restart."""
        def run() -> None:
            worker = session.clone(f"ticks-{symbol}")
            for step in range(4):
                storm.call(f"tick.{symbol}.{step}", "POST", "/api/v2/control/market/tick", {
                    "silo": "US_IBKR", "symbol": symbol, "price": 500.0 + index + step,
                    "size": 10.0, "bid": 499.5 + index + step, "ask": 500.5 + index + step,
                    "now_ns": tick_base + (index + step) * 130 * 1_000_000_000}, session=worker)
        return run

    tasks += [(f"ticks.{symbol}", tick_series(symbol, index))
              for index, symbol in enumerate(("SPY", "QQQ"))]
    tasks += [(f"mission.{i}", mission(i)) for i in range(2)]
    tasks += [(f"memory.{i}", post(f"memory.{i}", "/api/v2/memory/entities", {
        "outcome_kind": "LOSS" if i == 0 else "SLIPPAGE_SPIKE", "net_pnl_units": -12.5 - i,
        "slippage_bps": 4.5, "symbol": "BTCUSDT", "silo": "CRYPTO_BINANCE",
        "strategy_id": "soak", "regime": "NEUTRAL",
        "lesson_summary": f"soak post-mortem {i}"}, f"memory-{i}")) for i in range(2)]
    tasks += [("compact.0", post("compact.0", "/api/v2/memory/compact",
                                 {"keep_recent": 50, "operator": OPERATOR["username"]}, "compact"))]
    tasks += [(f"read.{i}", (lambda path=path, i=i: storm.call(
        f"read.{i}", "GET", path, None, session=session.clone(f"read-{i}"), accept_gzip=True)))
        for i, path in enumerate(reads * 2)]
    return tasks


def _booking_audit(session: Session, rows: list[dict[str, object]], key: str) -> dict[str, object]:
    """Ground truth for one idempotency key: returned ids, records and P&L."""
    returned = {_saga_id(row) for row in rows if _saga_id(row)}
    records = [row for row in (session.get("/api/v2/trades/sagas?limit=200").get("records") or [])
               if isinstance(row, dict)]
    keyed = [row for row in records if row.get("idempotency_key") == key]
    known = {str(row.get("saga_id")) for row in records}
    return {"returned": returned, "records": records, "keyed": keyed,
            "gross": sum(int(row.get("gross_pnl_micros") or 0) for row in keyed),
            "surviving": str(keyed[0].get("saga_id")) if keyed else "",
            "lost": sorted(returned - known)}


def _close_burst(session: Session, report: Report, workers: int, key: str,
                 count: int = 6) -> Storm:
    """N barrier-synchronised identical trade closes, all carrying ``key``."""
    burst = Storm(session, workers, report)

    def job(index: int):
        def run() -> None:
            burst.call(f"close.{key}.{index}", "POST", "/api/v2/control/trades/close",
                       dict(CLOSE_BODY_NEUTRAL, idempotency_key=key),
                       session=session.clone(f"burst-{index}"))
        return run

    burst.fire([(f"close.{key}.{i}", job(i)) for i in range(count)])
    return burst


# --------------------------------------------------------------------------- boot #1
def boot_one(report: Report, args: argparse.Namespace, dataroot: Path) -> dict[str, object] | None:
    observations: dict[str, object] = {}
    server, session = Server(args.port, dataroot, 1), Session(f"http://127.0.0.1:{args.port}", "boot1")
    try:
        if not report.check("boot1.port_free_before", port_is_free(args.port),
                            f"127.0.0.1:{args.port} " + ("is free" if port_is_free(args.port)
                                                         else "is ALREADY IN USE")):
            return None
        server.start()
        ready, ready_ms = server.ready(session)
        if not report.check("boot1.ready", ready,
                            f"{ready_ms / 1000.0:.1f}s, pid={server.proc.pid if server.proc else '?'}"):
            _boot_failure(report, server, "boot1")
            return None

        # ``P0-6``: a real server boot is *locked down* until the operator exists.
        # The soak must prove that first, because it is the surface a scanner
        # hits before anyone has logged in.
        locked = session.get("/api/v2/cockpit/ledger")
        report.check(
            "security.pre_setup_lockdown",
            locked.status == 401 and "SETUP_REQUIRED" in locked.text,
            f"anonymous GET /api/v2/cockpit/ledger before /setup -> "
            f"{locked.status} {_short(locked.text, 70)}",
        )
        docs = session.get("/docs")
        report.check(
            "security.pre_setup_docs_closed",
            docs.status == 404,
            f"GET /docs before /setup -> {docs.status}",
        )

        setup = session.post("/api/v2/auth/setup", {
            "username": OPERATOR["username"], "password": OPERATOR["password"],
            "live_pin": OPERATOR["live_pin"], "start_clean_slate": True})
        if not report.check("auth.setup", setup.ok and bool(session.cookie) and bool(session.csrf),
                            f"status={setup.status} token={'yes' if setup.get('token') else 'no'} "
                            f"cookie={'yes' if session.cookie else 'no'} csrf={'yes' if session.csrf else 'no'} "
                            f"clean_slate={setup.get('clean_slate')}"):
            _boot_failure(report, server, "boot1")
            return None
        login = session.post("/api/v2/auth/login/paper",
                             {"username": OPERATOR["username"], "password": OPERATOR["password"]})
        report.check("auth.login_paper", login.ok and str(login.get("tier")) == "PAPER",
                     f"status={login.status} tier={login.get('tier')} portal={login.get('portal')}")
        bare = session.post("/api/v2/alerts", {"code": "SOAK_CSRF_PROBE", "severity": "INFO",
                                              "message": "probe"}, csrf=False)
        report.check("auth.csrf_enforced", bare.status == 403 and "CSRF" in bare.text.upper(),
                     f"cookie POST without {CSRF_HEADER} -> {bare.status} {_short(bare.text, 70)}")

        funded = [silo for silo in SILOS
                  if session.post("/api/v2/control/ledger/fund-paper", {
                      "silo": silo, "amount_units": FUND_UNITS, "vault": "ALL_CANONICAL"}).ok]
        report.check("fund_paper.all_silos", len(funded) == len(SILOS),
                     f"{len(funded)}/{len(SILOS)} silos funded at {FUND_UNITS:.0f} units: {funded}")
        settings = session.post("/api/v2/settings", {"alert_slippage_bps": 3.5,
                                                     "operator": OPERATOR["username"]})
        report.check("settings.persist",
                     settings.ok and float(settings.get("alert_slippage_bps") or 0.0) == 3.5,
                     f"status={settings.status} changed={settings.get('changed_count')} "
                     f"alert_slippage_bps={settings.get('alert_slippage_bps')}")

        readers = [SseReader("typed-1", session, "/api/v2/stream?max_events=6&fps=60", 6),
                   SseReader("typed-2", session, "/api/v2/stream?max_events=6&fps=60", 6),
                   SseReader("typed-3", session, "/api/v2/stream?max_events=6&fps=60&silo=US_IBKR", 6),
                   SseReader("cockpit", session, "/api/v2/cockpit/stream?frames=3&fps=60", 3)]
        for reader in readers:
            reader.start()

        # ---- cold burst: six identical closes at FIRST use of the saga ----
        # The saga coordinator is a lazily-built singleton; making its first
        # touch concurrent is where an unlocked build would double-book.
        cold = _close_burst(session, report, args.workers, COLD_CLOSE_KEY)
        cold_audit = _booking_audit(session, cold.receipts, COLD_CLOSE_KEY)
        cold_ids = cold_audit["returned"]
        report.check(
            "trades.cold_first_use",
            len(cold.receipts) == 6 and all(int(r["status"]) == 200 for r in cold.receipts)
            and len(cold_ids) == 1 and len(cold_audit["keyed"]) == 1
            and cold_audit["gross"] == int(CLOSE_BODY["gross_pnl_micros"]),
            f"6 barrier-synchronised identical closes on a cold coordinator -> "
            f"{len(cold_ids)} distinct saga_id ({', '.join(sorted(cold_ids)) or 'none'}), "
            f"{len(cold_audit['keyed'])} record(s) with the key, gross booked = "
            f"{cold_audit['gross']} (expected 1 / 1 / {CLOSE_BODY['gross_pnl_micros']})",
        )

        storm = Storm(session, args.workers, report)
        peak_streams: list[int] = []

        def watch_streams() -> None:
            for _ in range(6):
                found = _find_key(session.get("/api/v2/status", timeout=30.0).body, STREAM_COUNT_KEYS)
                if found is not None:
                    peak_streams.append(int(found[1] or 0))
                time.sleep(0.4)

        watcher = threading.Thread(target=watch_streams, name="status-watcher", daemon=True)
        watcher.start()
        storm.fire(_storm_tasks(session, storm))
        watcher.join(timeout=30.0)
        stderr = server.stderr_tail(20000)
        tracebacks = stderr.count("Traceback (most recent call last)")
        report.info("boot1.stderr_tracebacks",
                    f"{tracebacks} traceback(s) in the child's stderr"
                    + (f"; last: {_short(stderr.strip().splitlines()[-1], 110)}" if tracebacks else ""))

        # ---- storm aggregates --------------------------------------------
        receipts = storm.receipts
        report.check("storm.volume", len(receipts) >= MIN_REQUESTS,
                     f"{len(receipts)} requests (>= {MIN_REQUESTS}) over {storm.workers} workers")
        report.check("storm.overlap", storm.peak >= 2, f"peak in-flight concurrency = {storm.peak}")
        probe = storm.by_name("close.regime")
        others = [row for row in receipts if not str(row["name"]).startswith("close.regime")]
        failures = [row for row in others if int(row["status"]) >= 500 or int(row["status"]) == 0]
        report.check("storm.zero_5xx", not failures,
                     f"no 5xx/transport failure across {len(others)} requests" if not failures else
                     "; ".join(f"{r['name']} {r['method']} {r['path']} -> {r['status']} "
                               f"{_short(r['text'], 60)}" for r in failures[:4]))
        busy = [row for row in receipts if "SQLITE_BUSY" in str(row["text"])
                or "database is locked" in str(row["text"])]
        report.check("storm.sqlite_busy", not busy,
                     "no SQLITE_BUSY / 'database is locked' body" if not busy else
                     f"{len(busy)} responses: {_short(busy[0]['text'])}")
        hits = [f"{row['name']}:{hit}" for row in receipts for hit in _persist_errors(row["body"])]
        report.check("storm.persist_errors", not hits,
                     "every persist_errors counter is 0" if not hits else _short(hits))

        # ---- duplicate idempotency: paper order --------------------------
        order_rows = storm.by_name("order.dup")
        order_ids = {_order_id(row) for row in order_rows}
        created = [row for row in order_rows if int(row["status"]) == 200 and not _flagged(row, "duplicate")]
        report.check("orders.idempotent",
                     len(order_rows) == 6 and all(int(r["status"]) == 200 for r in order_rows)
                     and len(order_ids) == 1 and len(created) == 1,
                     f"{len(order_rows)} posts -> {len(created)} created, {len(order_ids)} distinct "
                     f"order_id ({', '.join(sorted(order_ids)) or 'none'})")
        reservations = int(session.get("/api/v2/cockpit/orders").get("counts", "reservations", default=0) or 0)
        report.check("orders.single_reservation", reservations == 1,
                     f"/api/v2/cockpit/orders counts.reservations = {reservations} (expected 1)")

        # ---- duplicate idempotency: trade close --------------------------
        # Ring 0's ``SplitPolicy`` only accepts EXPANSION/NEUTRAL/CONTRACTION, so
        # an unvalidated regime must be a clean 4xx at the boundary, never a 5xx.
        statuses = sorted({int(row["status"]) for row in probe})
        report.check("close.regime_contract", bool(probe) and all(s < 500 for s in statuses),
                     f"regime='TREND' -> {statuses}; " + ("clean 4xx/2xx" if all(s < 500 for s in statuses)
                                                          else "unhandled 5xx at the boundary"))
        neutral = storm.by_name("close.neutral")
        audit = _booking_audit(session, neutral, CLOSE_KEY_FALLBACK)
        report.check("trades.single_booking",
                     len(neutral) == 6 and all(int(r["status"]) == 200 for r in neutral)
                     and len(audit["returned"]) == 1 and len(audit["keyed"]) == 1
                     and audit["gross"] == int(CLOSE_BODY["gross_pnl_micros"]),
                     f"{len(neutral)} identical posts -> {len(audit['returned'])} distinct saga_id "
                     f"({', '.join(sorted(audit['returned'])) or 'none'}), "
                     f"{len(audit['keyed'])} record(s) carrying the key, gross booked = "
                     f"{audit['gross']} (expected 1 / 1 / {CLOSE_BODY['gross_pnl_micros']})")
        lost = sorted(set(cold_audit["lost"]) | set(audit["lost"]))
        report.check("sagas.returned_ids_resolvable", not lost,
                     "every returned saga_id is retrievable from /api/v2/trades/sagas"
                     if not lost else f"{len(lost)} returned saga_id(s) missing from /trades/sagas "
                                      f"(compensate would 404): {', '.join(lost[:3])}")
        saga_id = audit["surviving"] or cold_audit["surviving"] or next(iter(audit["returned"]), "")
        observations["saga_id"] = saga_id

        # ---- ledger invariants -------------------------------------------
        ledger = session.get("/api/v2/cockpit/ledger")
        invariant = ledger.get("invariant") or {}
        holds = invariant.get("holds") if isinstance(invariant, dict) else None
        if holds is None:
            report.defect("ledger.invariant", f"/api/v2/cockpit/ledger missing invariant.holds; "
                                              f"actual keys: {_keys_of(invariant)}")
        else:
            report.check("ledger.invariant", bool(holds),
                         f"invariant_report().holds = {holds}, "
                         f"violations = {invariant.get('violations')}")
        double_entry = ledger.get("double_entry") or {}
        report.check("ledger.double_entry", bool(isinstance(double_entry, dict)
                                                 and double_entry.get("balanced")),
                     f"debits={double_entry.get('debits_micros')} "
                     f"credits={double_entry.get('credits_micros')} "
                     f"balanced={double_entry.get('balanced')}")

        # ---- compensation: once, then a no-op ----------------------------
        if not saga_id:
            report.defect("sagas.compensate",
                          "cannot evaluate POST /control/trades/sagas/{id}/compensate: no returned "
                          f"saga_id is retrievable (returned: {', '.join(sorted(audit['returned'])) or 'none'}; "
                          f"records: {len(audit['records'])})")
            first_state, first_rollbacks = "", 0
        else:
            first = session.post(f"/api/v2/control/trades/sagas/{saga_id}/compensate",
                                 {"reason": "SOAK_COMPENSATE"})
            first_state = str(first.get("saga", "state", default=""))
            first_rollbacks = len(first.get("saga", "rollbacks", default=[]) or [])
            # V2.8 Pass 1: a saga that really moved custody to the venue is only
            # ``COMPENSATED`` once the inverse sweep has actually posted; without
            # a confirmed inversion it must stay ``PENDING_REVERSAL`` and raise a
            # CRITICAL ``CUSTODY_REVERSAL_REQUIRED``.  Both honest outcomes are
            # accepted here, but each has to carry its own proof.
            rollback_markers = [
                str(item)
                for item in (first.get("saga", "rollbacks", default=[]) or [])
            ]
            custody_committed = any(
                marker.startswith("VOID_SWEEP_TRANSFER:") for marker in rollback_markers
            )
            reversed_ok = any(
                marker.startswith("REVERSED_SWEEP_TRANSFER:") for marker in rollback_markers
            )
            reversal_codes = {
                str(row.get("code"))
                for row in (session.get("/api/v2/alerts?limit=200").get("alerts") or [])
                if isinstance(row, dict)
            }
            reversal_alert = "CUSTODY_REVERSAL_REQUIRED" in reversal_codes
            if custody_committed:
                compensated_ok = (
                    first_state == "COMPENSATED" and reversed_ok and not reversal_alert
                ) or (first_state == "PENDING_REVERSAL" and reversal_alert)
            else:
                compensated_ok = first_state == "COMPENSATED"
            expected_state = (
                first_state if compensated_ok
                else ("PENDING_REVERSAL" if custody_committed else "COMPENSATED")
            )
            report.check("sagas.compensate", first.ok and compensated_ok,
                         f"status={first.status} state={first_state} "
                         f"(expected {expected_state}, custody_committed={custody_committed}, "
                         f"reversed={reversed_ok}, reversal_alert={reversal_alert}) "
                         f"rollbacks={first_rollbacks}")
            second = session.post(f"/api/v2/control/trades/sagas/{saga_id}/compensate",
                                  {"reason": "SOAK_COMPENSATE"})
            second_state = str(second.get("saga", "state", default=""))
            second_rollbacks = len(second.get("saga", "rollbacks", default=[]) or [])
            report.check("sagas.compensate_noop",
                         second.ok and second_state == first_state
                         and second_rollbacks == first_rollbacks,
                         f"second compensate -> {second.status} state={second_state} "
                         f"rollbacks={second_rollbacks} (was {first_rollbacks})")
        after = (session.get("/api/v2/cockpit/ledger").get("invariant") or {})
        report.check("ledger.invariant_after_compensate",
                     bool(isinstance(after, dict) and after.get("holds")),
                     f"holds={after.get('holds') if isinstance(after, dict) else None}")

        # ---- alerts / logbook / bars / mission / memory -------------------
        alerts = session.get("/api/v2/alerts?limit=200")
        rows = [row for row in (alerts.get("alerts") or []) if isinstance(row, dict)]
        codes = {str(row.get("code")) for row in rows}
        wanted = {f"SOAK_ALERT_{i}" for i in range(4)}
        report.check("alerts.raised", wanted.issubset(codes),
                     f"{sorted(wanted & codes)} present of {sorted(wanted)}")
        alert_id = next((str(row.get("alert_id")) for row in rows
                         if str(row.get("code")) == "SOAK_ALERT_0"), "")
        ack = session.post(f"/api/v2/alerts/{alert_id}/ack",
                           {"operator": OPERATOR["username"], "note": "soak ack"})
        report.check("alerts.acked", ack.ok and bool(ack.get("acked")),
                     f"status={ack.status} acked={ack.get('acked')} id={alert_id}")
        observations["alert_codes"] = sorted(wanted)
        entries = int(session.get("/api/v2/cockpit/logbook").get("counts", "entries", default=0) or 0)
        report.check("logbook.written", entries >= 4, f"counts.entries = {entries} (>= 4 soak entries)")
        observations["logbook_entries"] = entries
        bars = session.get("/api/v2/market/bars")
        bar_rows = [row for row in (bars.get("bars") or []) if isinstance(row, dict)]
        closed = sum(1 for row in bar_rows if row.get("closed"))
        report.check("bars.closed", closed >= 1,
                     f"count={bars.get('count')} closed={closed} "
                     f"bars_closed={bars.get('status', 'bars_closed', default='?')}")
        observations["bars_count"], observations["bars_closed"] = int(bars.get("count") or 0), closed
        mission = session.get(f"/api/v2/missions/{MISSION_ID}")
        state = str(mission.get("approval_state") or mission.get("plan_state") or "")
        report.check("mission.override", mission.ok and state.upper() == "OVERRIDE",
                     f"status={mission.status} approval_state={state or '?'} "
                     f"(plannotator override accepted)")
        episodes = session.get("/api/v2/memory/episodes?limit=100")
        override = [row for row in (episodes.get("episodes") or []) if isinstance(row, dict)
                    and str(row.get("action_kind")) == "MISSION_OVERRIDE"]
        context_ok = any((row.get("context_tags") or {}).get("excluded_symbols") == ["DOGEUSDT"]
                         and (row.get("context_tags") or {}).get("reserve_split_override_bps") == 7000
                         for row in override)
        report.check("episodes.override_recorded", bool(override) and context_ok,
                     f"{len(override)} MISSION_OVERRIDE episode(s), context_ok={context_ok}")
        observations["episode_count"] = int(episodes.get("count") or 0)
        compact = session.post("/api/v2/memory/compact",
                              {"keep_recent": 50, "operator": OPERATOR["username"]})
        checkpoint = str(compact.get("checkpoint_sha256") or "")
        threshold, active = int(compact.get("compact_threshold") or 0), int(compact.get("active_events") or 0)
        declined = compact.get("compacted") is False and threshold > 0 and active <= threshold
        report.check("memory.compacted",
                     compact.ok and (len(checkpoint) == 64 or (not checkpoint and declined)),
                     f"status={compact.status} compacted={compact.get('compacted')} "
                     f"checkpoint_sha256={_short(checkpoint, 16) or 'none'} "
                     f"events={active} threshold={threshold}")
        truths = _truth_digests(session)
        report.check("memory.truths_present", bool(truths["digest"]),
                     f"entity_count={truths['entity_count']} events={truths['event_count']} "
                     f"composite_truth_sha256={_short(truths['digest'], 16)}")
        observations["truth_digest"] = truths["digest"]
        observations["checkpoint_sha256"] = truths["checkpoint_sha256"]

        # ---- concurrent reads --------------------------------------------
        reads = storm.by_name("read.")
        bad_reads = [row for row in reads if int(row["status"]) != 200]
        report.check("reads.all_200", not bad_reads,
                     f"{len(reads)} concurrent reads, {len(bad_reads)} non-200"
                     + (f": {bad_reads[0]['path']} -> {bad_reads[0]['status']}" if bad_reads else ""))
        catalogue = [row for row in reads if str(row["path"]).startswith("/api/v2/instruments")]
        gz = [row for row in catalogue if row["encoding"] == "gzip"]
        report.check("instruments.gzip", bool(catalogue) and len(gz) == len(catalogue),
                     f"{len(gz)}/{len(catalogue)} catalogue reads served Content-Encoding: gzip")
        counts = {len((row["body"] or {}).get("items") or []) for row in catalogue
                  if isinstance(row["body"], dict)}
        report.check("instruments.count", counts == {274},
                     f"items per catalogue read = {sorted(counts)} (expected [274])")

        # ---- SSE drain ----------------------------------------------------
        deadline = time.time() + SSE_WAIT_S
        for reader in readers:
            reader.join(timeout=max(0.1, deadline - time.time()))
        alive = [reader.reader_name for reader in readers if reader.is_alive()]
        typed = all(len(reader.frames) >= reader.expect
                    and all(isinstance(frame, dict) and frame.get("type") for frame in reader.frames)
                    for reader in readers)
        errors = {reader.reader_name: reader.error for reader in readers if reader.error}
        report.check("sse.readers_drained", not alive and typed and not errors,
                     f"frames={ {r.reader_name: len(r.frames) for r in readers} } "
                     f"alive={alive or 'none'} unparsable={sum(r.bad_frames for r in readers)} "
                     f"errors={_short(errors) if errors else 'none'}")
        report.check("sse.no_gzip", all(reader.encoding != "gzip" for reader in readers),
                     "Content-Encoding absent (never gzip): "
                     + ", ".join(f"{r.reader_name}={r.encoding or 'identity'}" for r in readers))
        found = _find_key(session.get("/api/v2/status").body, STREAM_COUNT_KEYS)
        if found is None:
            report.defect("sse.active_streams",
                          f"/api/v2/status (and /api/v2/cockpit/state) publish no active-stream "
                          f"counter; /api/v2/status keys: {_keys_of(session.get('/api/v2/status').body)}")
        else:
            report.check("sse.active_streams", int(found[1] or 0) == 0,
                         f"{found[0]} = {found[1]} after drain (peak observed {max(peak_streams, default=0)})")

        # ---- V2.8 Pass 1: the durable IBOR baseline boot #2 must reproduce ---
        ledger_final = session.get("/api/v2/cockpit/ledger")
        observations["nav_micros"] = int(ledger_final.get("counts", "nav_micros", default=0) or 0)
        observations["positions"] = dict(
            session.get("/api/v2/cockpit/orders").get("positions") or {}
        )
        report.check(
            "ibor.nav_baseline",
            int(observations["nav_micros"]) > 0
            and int(observations["nav_micros"]) != 20_000_000_000_000,
            f"NAV = {observations['nav_micros']} micros, "
            f"{len(observations['positions'])} position(s) (no 20e12 demo book)",
        )
        return observations
    except Exception as exc:  # noqa: BLE001 - a harness fault is reported, not raised
        report.defect("boot1.harness", f"{type(exc).__name__}: {exc}")
        return observations
    finally:
        outcome = server.stop()
        stopped = wait_port_free(args.port)
        report.check("boot1.port_free_after_stop", stopped,
                     f"terminate -> {outcome}; 127.0.0.1:{args.port} "
                     + ("rebindable" if stopped else "STILL BOUND"))


def _truth_digests(session: Session) -> dict[str, object]:
    """Composite digest over ``(entity_id, truth_sha256)`` plus the checkpoint."""
    payload = session.get("/api/v2/memory/entities?limit=200")
    rows = [row for row in (payload.get("entities") or []) if isinstance(row, dict)]
    pairs = sorted((str(row.get("entity_id") or ""), str(row.get("truth_sha256") or "")) for row in rows)
    composite = (hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()
                 if pairs and all(digest for _, digest in pairs) else "")
    return {"digest": composite, "entity_count": int(payload.get("entity_count") or len(rows)),
            "event_count": int(payload.get("event_count") or 0),
            "checkpoint_sha256": str(payload.get("checkpoint_sha256") or "")}


# --------------------------------------------------------------------------- boot #2
def boot_two(report: Report, args: argparse.Namespace, dataroot: Path,
             observations: dict[str, object]) -> None:
    server = Server(args.port, dataroot, 2)
    session = Session(f"http://127.0.0.1:{args.port}", "boot2")
    try:
        if not report.check("boot2.port_free_before", port_is_free(args.port),
                            f"127.0.0.1:{args.port} " + ("is free" if port_is_free(args.port)
                                                         else "STILL BOUND")):
            return
        server.start()
        ready, ready_ms = server.ready(session)
        if not report.check("boot2.ready", ready, f"{ready_ms / 1000.0:.1f}s on the same data root"):
            _boot_failure(report, server, "boot2")
            return

        login = session.post("/api/v2/auth/login/paper",
                             {"username": OPERATOR["username"], "password": OPERATOR["password"]})
        if not report.check("auth.vault_survived", login.ok and str(login.get("tier")) == "PAPER",
                            f"login/paper with the boot #1 credential -> {login.status} "
                            f"tier={login.get('tier')} (no second setup)"):
            return

        settings = session.get("/api/v2/settings")
        report.check("settings.durable",
                     settings.ok and bool(settings.get("journal_backed"))
                     and int(settings.get("persist_errors") or 0) == 0,
                     f"journal_backed={settings.get('journal_backed')} "
                     f"persist_errors={settings.get('persist_errors')}")
        report.check("settings.value_survived",
                     float(settings.get("alert_slippage_bps") or 0.0) == 3.5,
                     f"alert_slippage_bps={settings.get('alert_slippage_bps')} "
                     f"(written as 3.5 in boot #1)")
        found = _find_key(settings.body, ("journal_mode", "integrity_check", "synchronous"))
        if found is None:
            report.defect("wal.rest_exposure",
                          f"GET /api/v2/settings publishes no WAL pragma; actual keys: "
                          f"{_keys_of(settings.body)}")
        else:
            report.check("wal.rest_exposure", True, f"published at {found[0]}={found[1]!r}")

        pragmas = _wal_pragmas(dataroot)
        if pragmas.get("error"):
            report.defect("wal.pragmas", str(pragmas["error"]))
        else:
            report.check("wal.journal_mode", pragmas["journal_mode"] == "wal",
                         f"PRAGMA journal_mode = {pragmas['journal_mode']!r} "
                         f"(store {pragmas['path']})")
            report.check("wal.synchronous", str(pragmas["synchronous"]).upper() in {"2", "FULL"},
                         f"PRAGMA synchronous = {pragmas['synchronous']!r} (2/FULL, connection-scoped, "
                         f"read read-only)")
            report.check("wal.integrity_check", str(pragmas["integrity_check"]).lower() == "ok",
                         f"PRAGMA integrity_check = {pragmas['integrity_check']!r}")
            report.check("wal.migrations", int(pragmas["migrations"]) > 0,
                         f"nios_schema_migrations_local rows = {pragmas['migrations']}")

        # ---- V2.8 Pass 1: durable IBOR + durable idempotency --------------
        ledger_after = session.get("/api/v2/cockpit/ledger")
        nav_reboot = int(ledger_after.get("counts", "nav_micros", default=0) or 0)
        expected_nav = int(observations.get("nav_micros") or 0)
        report.check("ibor.nav_survived", nav_reboot == expected_nav,
                     f"NAV boot #2 = {nav_reboot} micros, boot #1 = {expected_nav} micros "
                     f"(exact rehydration, no demo seeding)")
        report.check("ibor.no_demo_capital", nav_reboot != 20_000_000_000_000,
                     f"NAV = {nav_reboot} micros (never the 20,000,000,000,000 demo book)")
        expected_positions = dict(observations.get("positions") or {})
        positions_reboot = dict(session.get("/api/v2/cockpit/orders").get("positions") or {})
        report.check(
            "ibor.positions_survived",
            all(
                str(positions_reboot.get(key, {}).get("qty_micros")) == str(record.get("qty_micros"))
                for key, record in expected_positions.items()
                if isinstance(record, dict)
            )
            and len(positions_reboot) >= len(expected_positions),
            f"{len(positions_reboot)} position(s) on boot #2, {len(expected_positions)} on boot #1",
        )
        replay = session.post("/api/v2/control/orders/paper", ORDER_BODY)
        report.check(
            "orders.idempotent_across_restart",
            replay.ok and bool(replay.get("duplicate")) and bool(replay.get("idempotent_replay")),
            f"replaying {ORDER_KEY!r} after the restart -> status={replay.status} "
            f"duplicate={replay.get('duplicate')} idempotent_replay={replay.get('idempotent_replay')}",
        )
        nav_after_replay = int(
            session.get("/api/v2/cockpit/ledger").get("counts", "nav_micros", default=0) or 0
        )
        report.check(
            "ibor.replay_zero_nav_change",
            nav_after_replay == nav_reboot,
            f"NAV {nav_reboot} -> {nav_after_replay} micros after the replay "
            f"(delta {nav_after_replay - nav_reboot})",
        )

        entries = int(session.get("/api/v2/cockpit/logbook").get("counts", "entries", default=0) or 0)
        expected = int(observations.get("logbook_entries") or 0)
        report.check("durable.logbook", entries >= max(4, expected),
                     f"counts.entries = {entries} (boot #1 wrote {expected})")

        records = [row for row in (session.get("/api/v2/trades/sagas?limit=200").get("records") or [])
                   if isinstance(row, dict)]
        saga_ids = {str(row.get("saga_id")) for row in records}
        expected_saga = str(observations.get("saga_id") or "")
        compensated = next((row for row in records if str(row.get("saga_id")) == expected_saga), {})
        report.check("durable.sagas",
                     expected_saga in saga_ids and str(compensated.get("state")) == "COMPENSATED",
                     f"{len(saga_ids)} saga record(s); {expected_saga} "
                     f"state={compensated.get('state') or 'MISSING'}")

        rows = [row for row in (session.get("/api/v2/alerts?limit=200").get("alerts") or [])
                if isinstance(row, dict)]
        codes = {str(row.get("code")) for row in rows}
        wanted = set(observations.get("alert_codes") or [])
        acked = [row for row in rows if str(row.get("code")) == "SOAK_ALERT_0"]
        report.check("durable.alerts",
                     wanted.issubset(codes) and bool(acked) and bool(acked[0].get("acknowledged")),
                     f"{len(wanted & codes)}/{len(wanted)} soak alerts survived; SOAK_ALERT_0 "
                     f"acknowledged={acked[0].get('acknowledged') if acked else 'MISSING'}")

        truths = _truth_digests(session)
        expected_digest = str(observations.get("truth_digest") or "")
        report.check("durable.truth_sha256",
                     bool(expected_digest) and truths["digest"] == expected_digest,
                     f"composite truth digest {_short(truths['digest'], 16)} vs boot #1 "
                     f"{_short(expected_digest, 16)}; entities={truths['entity_count']}")
        expected_checkpoint = str(observations.get("checkpoint_sha256") or "")
        report.check("durable.checkpoint",
                     truths["checkpoint_sha256"] == expected_checkpoint
                     and (not expected_checkpoint or len(expected_checkpoint) == 64),
                     f"checkpoint_sha256 {_short(truths['checkpoint_sha256'], 16) or 'none'} vs "
                     f"boot #1 {_short(expected_checkpoint, 16) or 'none'}"
                     + ("" if expected_checkpoint else " (threshold not reached)"))
        override = [row for row in (session.get("/api/v2/memory/episodes?limit=100").get("episodes") or [])
                    if isinstance(row, dict) and str(row.get("action_kind")) == "MISSION_OVERRIDE"]
        report.check("durable.episodes", bool(override),
                     f"{len(override)} MISSION_OVERRIDE episode(s) restored "
                     f"(boot #1 count={observations.get('episode_count')})")

        bars = session.get("/api/v2/market/bars")
        bar_rows = [row for row in (bars.get("bars") or []) if isinstance(row, dict)]
        closed = sum(1 for row in bar_rows if row.get("closed"))
        expected_closed = int(observations.get("bars_closed") or 0)
        report.check("durable.bars", closed >= max(1, expected_closed) and int(bars.get("count") or 0) >= closed,
                     f"count={bars.get('count')} closed={closed} "
                     f"(boot #1 closed={expected_closed})")

        live = session.post("/api/v2/auth/login/live", {
            "username": OPERATOR["username"], "password": OPERATOR["password"],
            "live_pin": OPERATOR["live_pin"]})
        report.check("auth.live_3fa", live.ok and str(live.get("tier")) == "LIVE",
                     f"login/live -> {live.status} tier={live.get('tier')} "
                     f"workspace={live.get('workspace')}")

        migrations_before = int(_wal_pragmas(dataroot).get("migrations") or 0)
        reset = session.post("/api/v2/control/workspace/reset", {
            "reason": "soak reset", "workspace": "paper", "confirm": False})
        ledger = (reset.get("ledger") or {}) if isinstance(reset.body, dict) else {}
        invariant = (ledger.get("invariant") or {}) if isinstance(ledger, dict) else {}
        balances = invariant.get("balances") or {}
        non_zero = {k: v for k, v in balances.items() if v} if isinstance(balances, dict) else {"?": "?"}
        report.check("reset.clean_slate",
                     reset.ok and bool(reset.get("clean_slate")) and not non_zero
                     and invariant.get("holds") is True and reset.get("orders") == [],
                     f"status={reset.status} clean_slate={reset.get('clean_slate')} "
                     f"nonzero_balances={_short(non_zero, 100) if non_zero else 'none'} "
                     f"holds={invariant.get('holds')} orders={reset.get('orders')!r}")
        migrations_after = int(_wal_pragmas(dataroot).get("migrations") or 0)
        report.check("reset.migrations_preserved",
                     migrations_after == migrations_before and migrations_after > 0,
                     f"nios_schema_migrations_local {migrations_before} -> {migrations_after}")
    except Exception as exc:  # noqa: BLE001
        report.defect("boot2.harness", f"{type(exc).__name__}: {exc}")
    finally:
        outcome = server.stop()
        stopped = wait_port_free(args.port)
        report.check("boot2.port_free_after_stop", stopped,
                     f"terminate -> {outcome}; 127.0.0.1:{args.port} "
                     + ("rebindable" if stopped else "STILL BOUND"))


def _wal_pragmas(dataroot: Path) -> dict[str, object]:
    """Read the durable WAL database the gateway wrote, strictly read-only."""
    path = dataroot / "data" / f"{JOURNAL_NAME}.wal.sqlite3"
    if not path.exists():
        candidates = sorted(dataroot.rglob("*.wal.sqlite3"))
        if not candidates:
            return {"error": f"no WAL store under {dataroot} (looked for {path.name})"}
        path = candidates[0]
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10.0)
        try:
            mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
            sync = connection.execute("PRAGMA synchronous").fetchone()[0]
            integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            migrations = int(connection.execute(
                "SELECT COUNT(*) FROM nios_schema_migrations_local").fetchone()[0])
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc} ({path})"}
    return {"path": str(path.relative_to(dataroot)), "journal_mode": mode, "synchronous": sync,
            "integrity_check": integrity, "migrations": migrations}


def _boot_failure(report: Report, server: Server, boot: str) -> None:
    """Print the child's own traceback, and name a concurrent-edit block."""
    stderr = server.stderr_tail()
    blocked = sorted({name for name in PROTECTED_FILES if name in stderr})
    head = "\n".join(stderr.strip().splitlines()[-25:]) or "(empty stderr)"
    report.defect(f"{boot}.boot", f"server did not become ready; stderr head:\n{head}")
    if blocked:
        report.info(f"{boot}.blocked_by_concurrent_edit",
                    "BLOCKED-BY-CONCURRENT-EDIT: traceback mentions " + ", ".join(blocked))
    report.info(f"{boot}.stdout_tail", _short(server.stdout_tail().replace("\n", " | "), 600))


# --------------------------------------------------------------------------- entry point
def _force_rmtree(path: Path) -> bool:
    def _on_error(func, target, _exc_info):  # type: ignore[no-untyped-def]
        try:
            os.chmod(target, 0o700)
            func(target)
        except Exception:  # pragma: no cover - last resort
            pass

    for _ in range(6):
        shutil.rmtree(path, onerror=_on_error)
        if not path.exists():
            return True
        time.sleep(0.2)
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="headless_backend_soak.py",
                                     description="Two-boot headless backend soak for the NIOS gateway.")
    parser.add_argument("--port", type=int, default=8001, help="loopback port (default 8001)")
    parser.add_argument("--workers", type=int, default=MIN_WORKERS,
                        help=f"concurrent storm workers, minimum {MIN_WORKERS}")
    parser.add_argument("--keep", action="store_true", help="keep the temp data root")
    parser.add_argument("--verbose", action="store_true", help="log every request")
    args = parser.parse_args(argv)
    if args.workers < MIN_WORKERS:
        print(f"[soak] --workers {args.workers} raised to the required minimum {MIN_WORKERS}")
        args.workers = MIN_WORKERS
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = Report(verbose=args.verbose)
    dataroot = Path(tempfile.mkdtemp(prefix="nios-soak-"))
    print(f"[soak] data root: {dataroot}")
    print(f"[soak] port {args.port}, {args.workers} workers, interpreter {PYTHON}")
    try:
        observations = boot_one(report, args, dataroot)
        if observations is None:
            report.info("boot2.skipped", "boot #1 did not reach a usable state")
        else:
            boot_two(report, args, dataroot, observations)
    finally:
        if args.keep:
            report.info("cleanup.temp_root", f"--keep: leaving {dataroot}")
        else:
            removed = _force_rmtree(dataroot)
            report.check("cleanup.temp_root", removed and not dataroot.exists(),
                         f"{dataroot} " + ("deleted" if removed else "STILL PRESENT"))
        report.render()
        return 1 if report.defects else 0


if __name__ == "__main__":
    raise SystemExit(main())
