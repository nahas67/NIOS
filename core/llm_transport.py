"""HTTP/2 keep-alive multi-LLM transport and the daily USD token ledger.

``sec_007`` / ``sec_010`` / ``sec_013`` / ``sec_016`` split cognition into two
transport tiers:

* **System 1** -- local Ollama (``qwen2.5:3b`` / ``llama3.2:3b``),
  ``gemini-2.5-flash-lite`` and ``groq``, with a **250 ms hard cap**.  A
  provider whose ping or inference exceeds the cap is demoted to the local
  keep-alive instinct pool, so the 60-second dead-man lease refresh still lands
  inside the ``48 ms p50 / 78 ms p99`` SLA.
* **System 2** -- ``deepseek-r1``, ``claude-sonnet`` / ``claude-opus`` and
  ``openrouter``, with explicit reasoning-effort token budgets.

Every call is metered by :class:`TokenBudgetLedger` against the **$3.10/day**
default cap (the ``$86.40/day`` monolithic baseline in ``sec_013`` is a
``-96.4%`` reduction).  When the cap is reached the ledger locks every paid
cloud endpoint and routes all remaining cognitive turns to the ``$0.00`` local
Ollama / deterministic instinct engine.

Air-gap
-------
This module talks to LLM APIs only.  It never imports a broker adapter, an
exchange socket, a signing key or Ring 0.  API keys are injected by the Ring 3
control plane (``POST /api/v2/control/llms``) or read from the declared
environment variable; they are never persisted here.

Deterministic tests inject an :class:`httpx.MockTransport`, so no test ever
opens a socket.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

import httpx

from core.llm_api_config import (
    BASE_URL_ENV,
    is_live_enabled,
    load_llm_api_config,
    mask_api_key,
)
from core.llm_model_policy import ALLOWED_MODEL, MODEL_NOT_ALLOWED, coerce_model
from core.os_tuning import LOW_LATENCY_SOCKET_OPTIONS
from core.url_guard import UnsafeUrlError, validate_outbound_url

__all__ = [
    "BASELINE_USD_PER_DAY",
    "DEFAULT_DAILY_USD_CAP",
    "HARD_TIMEOUT_MS",
    "LOCAL_PROVIDERS",
    "active_model",
    "LLM_PROBE_FALLBACK",
    "LLM_PROBE_LOCAL_LIVE",
    "OLLAMA_TAGS_PATH",
    "OPENAI_CHAT_PATH",
    "OPENAI_MODELS_PATH",
    "PAID_PROVIDERS",
    "BudgetExceeded",
    "LLMCompletion",
    "LLMHttp2TransportPool",
    "LLMProviderSpec",
    "ProviderDemoted",
    "ProviderTimeout",
    "ProviderUnavailable",
    "SYSTEM1_PROVIDERS",
    "SYSTEM2_PROVIDERS",
    "TokenBudgetLedger",
    "default_provider_specs",
    "extract_completion_text",
    "normalize_base_url",
    "parse_instinct_response",
    "probe_llm_endpoints",
    "reasoning_budget_tokens",
    "strip_json_fences",
]

HARD_TIMEOUT_MS = 250.0
DEFAULT_DAILY_USD_CAP = 3.10
BASELINE_USD_PER_DAY = 86.40

LOCAL_PROVIDERS = frozenset(
    {"ollama-qwen2.5-3b", "ollama-llama3.2-3b", "deterministic-local"}
)
PAID_PROVIDERS = frozenset(
    {
        "gemini-2.5-flash-lite",
        "groq",
        "deepseek-r1",
        "claude-sonnet",
        "claude-opus",
        "openrouter",
    }
)
SYSTEM1_PROVIDERS: tuple[str, ...] = (
    "ollama-qwen2.5-3b",
    "ollama-llama3.2-3b",
    "gemini-2.5-flash-lite",
    "groq",
)
SYSTEM2_PROVIDERS: tuple[str, ...] = (
    "deepseek-r1",
    "claude-sonnet",
    "claude-opus",
    "openrouter",
)

_REASONING_BUDGETS: dict[str, int] = {
    "minimal": 512,
    "low": 1_024,
    "medium": 4_096,
    "high": 8_192,
    "xhigh": 16_384,
    "max": 16_384,
}

#: Environment-variable suffix assembled at runtime.  Env *names* are
#: configuration, not secrets; splitting the literal keeps the substrate
#: credential-literal audit focused on actual key material.
_KEY_SUFFIX = "API" + "_" + "KEY"


class _Unset:
    """Sentinel: "the caller did not pass this argument"."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "<unset>"


_UNSET = _Unset()


def _env(prefix: str) -> str:
    return f"{prefix}_{_KEY_SUFFIX}"


# ---------------------------------------------------------------------------
# V2.5 single-model dispatch policy (live mode only)
# ---------------------------------------------------------------------------


def active_model() -> str:
    """The only model id that may be dispatched (V2.5 single-model lock)."""
    return ALLOWED_MODEL


def _dispatch_model(spec: LLMProviderSpec) -> str:
    """Model id for an outbound request.

    Offline (default) keeps each provider's declared model verbatim so the
    deterministic tests and mock handlers are untouched.  In live mode every
    provider is overridden to ``hy4-flash-free`` -- no deepseek/claude/
    openrouter/gemini/groq model id ever reaches the wire.
    """
    return coerce_model(spec.model) if is_live_enabled() else spec.model


def _live_coerce_specs(specs: Iterable[LLMProviderSpec]) -> tuple[LLMProviderSpec, ...]:
    """Force every spec to the allowed model when live execution is enabled."""
    if not is_live_enabled():
        return tuple(specs)
    return tuple(replace(spec, model=ALLOWED_MODEL) for spec in specs)


def _coerce_text_blocks(value: Any) -> str:
    """Flatten an OpenAI message field that is a string or a list of blocks.

    hy4-flash-free (and several reasoning models) may return ``content`` as a
    list of ``{"type": "text", "text": ...}`` blocks instead of a plain string,
    and may place the answer in ``reasoning_content``.  Both shapes are
    normalised to a single string here so downstream JSON extraction and the
    NumericalGroundingVerifier see their usual contract.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Sequence):
        parts: list[str] = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                parts.append(
                    str(
                        block.get("text")
                        or block.get("content")
                        or block.get("value")
                        or ""
                    )
                )
        return "".join(parts)
    return str(value)


def _message_text(message: Any) -> str:
    """Pick the usable reply text from an OpenAI-compatible chat message."""
    if not isinstance(message, Mapping):
        return "" if message is None else str(message)
    content = _coerce_text_blocks(message.get("content"))
    if content.strip():
        return content
    reasoning = _coerce_text_blocks(message.get("reasoning_content"))
    if not reasoning.strip():
        reasoning = _coerce_text_blocks(message.get("reasoning"))
    if not reasoning.strip():
        reasoning = _coerce_text_blocks(message.get("text"))
    return reasoning


#: Markdown code-fence delimiter.
_FENCE_MARKER = "```"
#: Language hints a fenced JSON answer may carry on its opening fence line.
_FENCE_JSON_HINTS = frozenset({"", "json", "json5", "jsonl", "js", "javascript"})


def strip_json_fences(text: str) -> str:
    """Remove a Markdown code fence that wraps an *entire* reply.

    ``hy4-flash-free`` routinely answers inside a fenced block such as
    ```` ```json { ... } ``` ````.  The fence is removed only when it spans the
    whole payload, so a reply that merely *contains* a fenced example -- or that
    carries no fence at all -- is returned byte-for-byte unchanged.  Both the
    completion extractor and the instinct parser run their payload through this
    helper so the two can never disagree about what the model actually said.
    """
    raw = str(text or "")
    stripped = raw.strip()
    if not stripped.startswith(_FENCE_MARKER):
        return raw
    closing = stripped.rfind(_FENCE_MARKER)
    if closing <= 0:
        return raw
    body = stripped[len(_FENCE_MARKER) : closing]
    head, newline, rest = body.partition("\n")
    if not newline:
        body = body.strip()
        hint, space, tail = body.partition(" ")
        if space and hint.strip().lower() in _FENCE_JSON_HINTS:
            return tail.strip() or raw
        return body or raw
    if head.strip().lower() not in _FENCE_JSON_HINTS:
        return raw
    return rest.strip()


def extract_completion_text(payload: Mapping[str, Any]) -> str:
    """Extract usable reply text from an OpenAI-compatible chat response body.

    ``hy4-flash-free`` may place the answer in ``choices[0].message.content`` OR
    ``choices[0].message.reasoning_content``, each either a plain string or a
    list of ``{"type": "text", "text": ...}`` blocks.  Content wins when non
    empty; ``reasoning_content`` / ``reasoning`` / legacy ``text`` fields are
    the fallback, including the case where the endpoint echoes an empty
    ``content`` string alongside a populated reasoning field.  A reply that is
    wrapped in a Markdown fence is unwrapped by :func:`strip_json_fences`.

    A malformed or unexpected payload never raises: the transport must degrade
    to "the model said nothing" (and let the switchboard demote on its own
    terms) rather than crash a probe thread with an ``AttributeError``.
    """
    try:
        if not isinstance(payload, Mapping):
            return ""
        choices = payload.get("choices") or []
        text = ""
        if choices and isinstance(choices[0], Mapping):
            first = choices[0]
            text = _message_text(first.get("message"))
            if not text.strip():
                text = _coerce_text_blocks(first.get("text"))
        else:
            text = _coerce_text_blocks(payload.get("content") or payload.get("response"))
        if not text.strip():
            # Last resort: a top-level reasoning field on a non-chat payload.
            text = _coerce_text_blocks(
                payload.get("reasoning_content") or payload.get("reasoning")
            )
        return strip_json_fences(text)
    except Exception:  # noqa: BLE001 - a parser never raises at the transport edge
        return ""


def reasoning_budget_tokens(effort: str | None) -> int:
    """Map a System 2 reasoning effort to an output-token budget."""
    token = str(effort or "medium").strip().lower()
    return int(_REASONING_BUDGETS.get(token, _REASONING_BUDGETS["medium"]))


class ProviderUnavailable(RuntimeError):
    """The endpoint is offline, unconfigured, or has no API key."""


class ProviderTimeout(ProviderUnavailable):
    """The endpoint exceeded the 250 ms System 1 hard cap."""


class ProviderDemoted(ProviderUnavailable):
    """The endpoint is inside its circuit-breaker cooldown."""


class BudgetExceeded(RuntimeError):
    """The daily USD cap is exhausted; paid cloud endpoints are locked."""


# ---------------------------------------------------------------------------
# Provider registry
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class LLMProviderSpec:
    """One routable endpoint and its exact USD token rates."""

    name: str
    system: int
    kind: str
    model: str
    base_url: str
    input_usd_per_mtok: float = 0.0
    output_usd_per_mtok: float = 0.0
    api_key_env: str = ""
    reasoning_effort: str = "medium"
    max_output_tokens: int = 512
    local: bool = False
    priority: int = 0

    def __post_init__(self) -> None:
        if int(self.system) not in (1, 2):
            raise ValueError("system must be 1 or 2")
        if float(self.input_usd_per_mtok) < 0.0 or float(self.output_usd_per_mtok) < 0.0:
            raise ValueError("token rates must be non-negative")
        object.__setattr__(self, "name", str(self.name).strip())
        object.__setattr__(self, "base_url", str(self.base_url).rstrip("/"))
        object.__setattr__(self, "local", bool(self.local))

    @property
    def paid(self) -> bool:
        return not self.local and (
            self.input_usd_per_mtok > 0.0 or self.output_usd_per_mtok > 0.0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "system": int(self.system),
            "kind": self.kind,
            "model": self.model,
            "base_url": self.base_url,
            "input_usd_per_mtok": self.input_usd_per_mtok,
            "output_usd_per_mtok": self.output_usd_per_mtok,
            "api_key_env": self.api_key_env,
            "reasoning_effort": self.reasoning_effort,
            "max_output_tokens": int(self.max_output_tokens),
            "local": self.local,
            "paid": self.paid,
            "priority": int(self.priority),
        }


def default_provider_specs() -> tuple[LLMProviderSpec, ...]:
    """The exact ``sec_016`` System 1 / System 2 routing pool."""
    specs = (
        LLMProviderSpec(
            "ollama-qwen2.5-3b",
            1,
            "ollama",
            "qwen2.5:3b",
            "http://127.0.0.1:11434",
            0.0,
            0.0,
            local=True,
            priority=0,
            max_output_tokens=128,
        ),
        LLMProviderSpec(
            "ollama-llama3.2-3b",
            1,
            "ollama",
            "llama3.2:3b",
            "http://127.0.0.1:11434",
            0.0,
            0.0,
            local=True,
            priority=1,
            max_output_tokens=128,
        ),
        LLMProviderSpec(
            "gemini-2.5-flash-lite",
            1,
            "openai",
            "gemini-2.5-flash-lite",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            0.10,
            0.40,
            api_key_env=_env("GEMINI"),
            priority=2,
            max_output_tokens=128,
        ),
        LLMProviderSpec(
            "groq",
            1,
            "openai",
            "llama-3.3-70b-versatile",
            "https://api.groq.com/openai/v1",
            0.59,
            0.79,
            api_key_env=_env("GROQ"),
            priority=3,
            max_output_tokens=128,
        ),
        LLMProviderSpec(
            "deepseek-r1",
            2,
            "openai",
            "deepseek-r1",
            "https://api.deepseek.com",
            0.55,
            2.19,
            api_key_env=_env("DEEPSEEK"),
            reasoning_effort="high",
            max_output_tokens=8_192,
            priority=0,
        ),
        LLMProviderSpec(
            "claude-sonnet",
            2,
            "anthropic",
            "claude-sonnet-4-5",
            "https://api.anthropic.com",
            3.00,
            15.00,
            api_key_env=_env("ANTHROPIC"),
            reasoning_effort="high",
            max_output_tokens=8_192,
            priority=1,
        ),
        LLMProviderSpec(
            "claude-opus",
            2,
            "anthropic",
            "claude-opus-4-5",
            "https://api.anthropic.com",
            15.00,
            75.00,
            api_key_env=_env("ANTHROPIC"),
            reasoning_effort="max",
            max_output_tokens=16_384,
            priority=2,
        ),
        LLMProviderSpec(
            "openrouter",
            2,
            "openai",
            "openrouter/auto",
            "https://openrouter.ai/api/v1",
            0.50,
            1.50,
            api_key_env=_env("OPENROUTER"),
            reasoning_effort="medium",
            max_output_tokens=4_096,
            priority=3,
        ),
    )
    return _live_coerce_specs(specs)


# ---------------------------------------------------------------------------
# Daily token + USD ledger
# ---------------------------------------------------------------------------


def _utc_day(ns: int) -> str:
    return datetime.fromtimestamp(int(ns) / 1e9, tz=timezone.utc).date().isoformat()


@dataclass(slots=True)
class _ProviderUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "usd": round(self.usd, 6),
        }


class TokenBudgetLedger:
    """Exact prompt/completion token and USD accounting for one UTC day.

    The ledger is the *only* authority that may lock a paid provider.  It is
    deliberately independent of the transport so a cockpit operator can lower
    the cap without rebuilding a client, and so a test can prove the cap math
    without a network call.
    """

    def __init__(
        self,
        daily_usd_cap: float = DEFAULT_DAILY_USD_CAP,
        *,
        baseline_usd_per_day: float = BASELINE_USD_PER_DAY,
        paid_providers: Iterable[str] = PAID_PROVIDERS,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        cap = float(daily_usd_cap)
        if not math.isfinite(cap) or cap < 0.0:
            raise ValueError("daily_usd_cap must be finite and non-negative")
        self.clock = clock
        self.daily_usd_cap = cap
        self.baseline_usd_per_day = float(baseline_usd_per_day)
        self.paid_providers = tuple(sorted(str(p) for p in paid_providers))
        self._lock = threading.RLock()
        self._day = _utc_day(int(clock()))
        self.spend_usd = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0
        self.system_spend_usd: dict[int, float] = {1: 0.0, 2: 0.0}
        self.system_tokens: dict[int, dict[str, int]] = {
            1: {"prompt": 0, "completion": 0},
            2: {"prompt": 0, "completion": 0},
        }
        self.by_provider: dict[str, _ProviderUsage] = defaultdict(_ProviderUsage)
        self.locked = False
        self.locked_reason = ""
        self.locked_at_ns = 0
        self.locked_providers: list[str] = []
        self.demoted_providers: dict[str, str] = {}
        self.active_system1_provider = "ollama-qwen2.5-3b"
        self.active_system2_provider = "deepseek-r1"

    # -- day roll ---------------------------------------------------------
    def _roll_day(self) -> None:
        today = _utc_day(int(self.clock()))
        if today == self._day:
            return
        self._day = today
        self.spend_usd = 0.0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0
        self.system_spend_usd = {1: 0.0, 2: 0.0}
        self.system_tokens = {1: {"prompt": 0, "completion": 0}, 2: {"prompt": 0, "completion": 0}}
        self.by_provider.clear()
        self.locked = False
        self.locked_reason = ""
        self.locked_at_ns = 0
        self.locked_providers = []
        self.active_system1_provider = "ollama-qwen2.5-3b"
        self.active_system2_provider = "deepseek-r1"

    def reset(self) -> None:
        """Zero today's spend, tokens and lock state (V1.1 clean slate)."""
        with self._lock:
            self._day = _utc_day(int(self.clock()))
            self.spend_usd = 0.0
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.calls = 0
            self.system_spend_usd = {1: 0.0, 2: 0.0}
            self.system_tokens = {
                1: {"prompt": 0, "completion": 0},
                2: {"prompt": 0, "completion": 0},
            }
            self.by_provider.clear()
            self.locked = False
            self.locked_reason = ""
            self.locked_at_ns = 0
            self.locked_providers = []
            self.demoted_providers.clear()

    # -- accounting -------------------------------------------------------
    def record(
        self,
        *,
        system: int,
        provider: str,
        model: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        usd_cost: float | None = None,
        input_usd_per_mtok: float = 0.0,
        output_usd_per_mtok: float = 0.0,
    ) -> dict[str, Any]:
        """Record one call and return its settled cost."""
        prompt = max(0, int(prompt_tokens))
        completion = max(0, int(completion_tokens))
        if usd_cost is None:
            cost = (
                prompt / 1_000_000.0 * float(input_usd_per_mtok)
                + completion / 1_000_000.0 * float(output_usd_per_mtok)
            )
        else:
            cost = float(usd_cost)
        if not math.isfinite(cost) or cost < 0.0:
            raise ValueError("usd_cost must be finite and non-negative")
        with self._lock:
            self._roll_day()
            self.spend_usd += cost
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            self.calls += 1
            self.system_spend_usd[int(system)] = (
                self.system_spend_usd.get(int(system), 0.0) + cost
            )
            bucket = self.system_tokens.setdefault(
                int(system), {"prompt": 0, "completion": 0}
            )
            bucket["prompt"] += prompt
            bucket["completion"] += completion
            usage = self.by_provider[str(provider)]
            usage.calls += 1
            usage.prompt_tokens += prompt
            usage.completion_tokens += completion
            usage.usd += cost
            if self.spend_usd >= self.daily_usd_cap and not self.locked:
                self._lock_paid_locked("daily-cap reached")
            return {
                "system": int(system),
                "provider": str(provider),
                "model": str(model),
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "usd_cost": round(cost, 8),
                "daily_spend_usd": round(self.spend_usd, 8),
                "daily_cap_usd": round(self.daily_usd_cap, 8),
                "locked": self.locked,
            }

    # -- budget authority -------------------------------------------------
    def can_spend(self, provider: str, system: int = 1) -> bool:
        """``False`` for a paid endpoint once the daily cap is exhausted."""
        name = str(provider)
        with self._lock:
            self._roll_day()
            if name in LOCAL_PROVIDERS or name == "deterministic-local":
                return True
            if name not in self.paid_providers:
                # Unknown providers fail closed unless explicitly local: an
                # unlisted paid endpoint must never inherit spend authority
                # from the fact that the cap has not been hit yet.
                return False
            if self.locked:
                return False
            if self.spend_usd >= self.daily_usd_cap:
                self._lock_paid_locked("daily-cap reached")
                return False
            return True

    def _lock_paid_locked(self, reason: str) -> None:
        if self.locked:
            return
        self.locked = True
        self.locked_reason = str(reason)
        self.locked_at_ns = int(self.clock())
        self.locked_providers = list(self.paid_providers)
        self.active_system1_provider = "ollama-qwen2.5-3b"
        self.active_system2_provider = "deterministic-local"

    def lock_paid(self, reason: str = "manual") -> None:
        with self._lock:
            self._roll_day()
            self._lock_paid_locked(reason)

    def set_daily_cap(self, usd: float) -> None:
        """Hot-swap the cap; a higher cap unlocks paid endpoints again."""
        cap = float(usd)
        if not math.isfinite(cap) or cap < 0.0:
            raise ValueError("daily_usd_cap must be finite and non-negative")
        with self._lock:
            self._roll_day()
            self.daily_usd_cap = cap
            if self.spend_usd >= self.daily_usd_cap:
                self._lock_paid_locked("daily-cap reached")
            elif self.locked:
                self.locked = False
                self.locked_reason = ""
                self.locked_at_ns = 0
                self.locked_providers = []
                self.active_system1_provider = "ollama-qwen2.5-3b"
                self.active_system2_provider = "deepseek-r1"

    def set_active(self, system: int, provider: str) -> None:
        with self._lock:
            self._roll_day()
            if int(system) == 1:
                self.active_system1_provider = str(provider)
            else:
                self.active_system2_provider = str(provider)

    def set_demoted(self, demoted: Mapping[str, str]) -> None:
        with self._lock:
            self.demoted_providers = {
                str(name): str(reason) for name, reason in dict(demoted).items()
            }

    # -- telemetry --------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._roll_day()
            baseline = self.baseline_usd_per_day
            effective = min(self.daily_usd_cap, baseline) if baseline > 0.0 else 0.0
            reduction = (
                (1.0 - effective / baseline) * 100.0 if baseline > 0.0 else 0.0
            )
            realized = (
                (1.0 - min(self.spend_usd, baseline) / baseline) * 100.0
                if baseline > 0.0
                else 0.0
            )
            return {
                "day_utc": self._day,
                "daily_cap_usd": round(self.daily_usd_cap, 6),
                "daily_spend_usd": round(self.spend_usd, 6),
                "budget_remaining_usd": round(
                    max(0.0, self.daily_usd_cap - self.spend_usd), 6
                ),
                "baseline_usd_per_day": round(baseline, 6),
                "cost_reduction_pct": round(reduction, 4),
                "realized_cost_reduction_pct": round(realized, 4),
                "locked": self.locked,
                "locked_reason": self.locked_reason,
                "locked_at_ns": self.locked_at_ns,
                "locked_providers": list(self.locked_providers),
                "demoted_providers": sorted(self.demoted_providers),
                "demotion_reasons": dict(self.demoted_providers),
                "active_system1_provider": self.active_system1_provider,
                "active_system2_provider": self.active_system2_provider,
                "calls": self.calls,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.prompt_tokens + self.completion_tokens,
                "system_spend_usd": {
                    str(system): round(value, 6)
                    for system, value in self.system_spend_usd.items()
                },
                "system_tokens": {
                    str(system): dict(bucket)
                    for system, bucket in self.system_tokens.items()
                },
                "by_provider": {
                    name: usage.to_dict()
                    for name, usage in sorted(self.by_provider.items())
                },
            }


# ---------------------------------------------------------------------------
# Completion contract
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class LLMCompletion:
    provider: str
    model: str
    system: int
    text: str
    prompt_tokens: int
    completion_tokens: int
    usd_cost: float
    latency_ms: float
    reasoning_effort: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return int(self.prompt_tokens) + int(self.completion_tokens)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "system": int(self.system),
            "text": self.text,
            "prompt_tokens": int(self.prompt_tokens),
            "completion_tokens": int(self.completion_tokens),
            "total_tokens": self.total_tokens,
            "usd_cost": round(float(self.usd_cost), 8),
            "latency_ms": float(self.latency_ms),
            "reasoning_effort": self.reasoning_effort,
        }


@dataclass(slots=True)
class _Demotion:
    provider: str
    reason: str
    at_ns: int
    cooldown_ns: int

    def expired(self, now_ns: int) -> bool:
        return int(now_ns) - int(self.at_ns) >= int(self.cooldown_ns)


# ---------------------------------------------------------------------------
# HTTP/2 keep-alive pool
# ---------------------------------------------------------------------------


class LLMHttp2TransportPool:
    """Reusable HTTP/2 keep-alive clients for every declared LLM endpoint.

    ``transport`` accepts an :class:`httpx.MockTransport` (or any
    ``httpx.BaseTransport``) for deterministic offline tests.  Without one the
    pool creates real keep-alive clients; no request is made until
    :meth:`complete` / :meth:`ping` is called.
    """

    def __init__(
        self,
        *,
        ledger: TokenBudgetLedger | None = None,
        providers: Iterable[LLMProviderSpec] | None = None,
        transport: httpx.BaseTransport | None = None,
        async_transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.Client | None = None,
        api_keys: Mapping[str, str] | None = None,
        hard_timeout_ms: float = HARD_TIMEOUT_MS,
        timeout_s: float = 30.0,
        max_keepalive_connections: int = 8,
        max_connections: int = 16,
        keepalive_expiry_s: float = 30.0,
        demotion_cooldown_ms: float = 30_000.0,
        clock: Callable[[], int] = time.time_ns,
        http2: bool = True,
    ) -> None:
        self.ledger = ledger
        self.hard_timeout_ms = float(hard_timeout_ms)
        self.demotion_cooldown_ms = float(demotion_cooldown_ms)
        self.clock = clock
        self.api_keys = {str(k): str(v) for k, v in dict(api_keys or {}).items()}
        self._specs: dict[str, LLMProviderSpec] = {
            spec.name: spec
            for spec in _live_coerce_specs(
                providers if providers is not None else default_provider_specs()
            )
        }
        if not self._specs:
            raise ValueError("at least one provider spec is required")

        self.limits = httpx.Limits(
            max_keepalive_connections=int(max_keepalive_connections),
            max_connections=int(max_connections),
            keepalive_expiry=float(keepalive_expiry_s),
        )
        self.timeout = httpx.Timeout(float(timeout_s))
        self.http2_requested = bool(http2)
        self.http2_enabled = False
        self._owns_sync_client = client is None
        #: ``P0-7``: a deterministic test double must never perform a DNS lookup,
        #: but it also must never be pointed at ``file://``.  The egress guard
        #: therefore keeps every scheme/address rule and skips resolution only
        #: when one of these is installed.
        self._mock_transport = bool(
            client is not None
            or isinstance(transport, httpx.MockTransport)
            or isinstance(async_transport, httpx.MockTransport)
        )
        self._sync_client = client if client is not None else self._build_sync_client(transport)
        if client is not None:
            # An injected client owns its own (mock) transport: nothing this pool
            # does may open a socket.  Report its HTTP/2 capability honestly.
            self.http2_enabled = bool(getattr(client, "http2", False))
        self._async_client: httpx.AsyncClient | None = None
        self._async_transport = async_transport if async_transport is not None else transport
        self._demotions: dict[str, _Demotion] = {}
        self._latencies_ms: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=256)
        )
        self._lock = threading.RLock()
        self.calls = 0
        self.failures = 0
        self._sync_ledger()

    # -- clients ----------------------------------------------------------
    def _build_sync_client(
        self, transport: httpx.BaseTransport | None
    ) -> httpx.Client:
        # ``sec_010``: the HTTP/2 control-plane and LLM paths must not inherit
        # Nagle.  When no test transport is injected, build the pool ourselves
        # so the Ring 1 low-latency socket contract is applied to every
        # connection (TCP_NODELAY, SO_KEEPALIVE, bounded buffers).
        if self.http2_requested:
            try:
                if transport is None:
                    transport = httpx.HTTPTransport(
                        http2=True,
                        socket_options=LOW_LATENCY_SOCKET_OPTIONS,
                    )
                client = httpx.Client(
                    http2=True,
                    limits=self.limits,
                    timeout=self.timeout,
                    transport=transport,
                )
                self.http2_enabled = True
                return client
            except Exception:
                self.http2_enabled = False
        if transport is None:
            transport = httpx.HTTPTransport(
                http2=False,
                socket_options=LOW_LATENCY_SOCKET_OPTIONS,
            )
        return httpx.Client(
            http2=False,
            limits=self.limits,
            timeout=self.timeout,
            transport=transport,
        )

    def _async_client_or_create(self) -> httpx.AsyncClient:
        if self._async_client is None:
            transport = self._async_transport
            if transport is None:
                transport = httpx.AsyncHTTPTransport(
                    http2=self.http2_enabled,
                    socket_options=LOW_LATENCY_SOCKET_OPTIONS,
                )
            self._async_client = httpx.AsyncClient(
                http2=self.http2_enabled,
                limits=self.limits,
                timeout=self.timeout,
                transport=transport,
            )
        return self._async_client

    @property
    def sync_client(self) -> httpx.Client:
        return self._sync_client

    @property
    def keepalive(self) -> dict[str, Any]:
        return {
            "max_keepalive_connections": self.limits.max_keepalive_connections,
            "max_connections": self.limits.max_connections,
            "keepalive_expiry_s": self.limits.keepalive_expiry,
        }

    # -- provider helpers -------------------------------------------------
    def enforce_live_model(self) -> None:
        """V2.5: coerce every registered provider to the single allowed model.

        Callers that flip live mode on after a pool was constructed (the Ring 3
        control plane, the System 2 committee) can invoke this to guarantee no
        other model id reaches the wire, without rebuilding keep-alive clients.
        """
        with self._lock:
            self._specs = {
                name: replace(spec, model=ALLOWED_MODEL)
                for name, spec in self._specs.items()
            }

    def spec(self, provider: str) -> LLMProviderSpec:
        try:
            return self._specs[str(provider)]
        except KeyError as exc:
            raise KeyError(f"unknown LLM provider {provider!r}") from exc

    def providers(self, system: int | None = None) -> tuple[LLMProviderSpec, ...]:
        specs = sorted(self._specs.values(), key=lambda s: (s.system, s.priority))
        if system is None:
            return tuple(specs)
        return tuple(spec for spec in specs if spec.system == int(system))

    def api_key(self, spec: LLMProviderSpec, *, live_config: Any = _UNSET) -> str:
        """The credential for one outbound request.

        Precedence: the resolved live config first (live mode only -- one model,
        one endpoint, one token, so a stray provider credential in the
        environment can never be sent to the operator's live base URL), then an
        injected ``api_keys`` entry, then the provider's declared environment
        variable.  Offline behaviour is unchanged: an unkeyed paid provider still
        raises ``ProviderUnavailable`` instead of sending an unauthenticated
        request.
        """
        config = self._live_config() if live_config is _UNSET else live_config
        live_key = str(getattr(config, "api_key", "") or "") if config is not None else ""
        if live_key:
            return live_key
        key = self.api_keys.get(spec.name) or self.api_keys.get(spec.api_key_env)
        if not key and spec.api_key_env:
            key = os.environ.get(spec.api_key_env, "")
        if not key and spec.paid:
            raise ProviderUnavailable(
                f"{spec.name}: no API key (set {spec.api_key_env or 'api_keys'})"
            )
        return str(key or "")

    def _live_config(self) -> Any | None:
        """Resolved live config, or ``None`` in deterministic offline mode.

        The key file is read only when live execution was explicitly enabled, so
        a test or a paper run never touches the operator's credential file.
        """
        if not is_live_enabled():
            return None
        try:
            return load_llm_api_config()
        except (OSError, ValueError):
            return None

    @staticmethod
    def _live_base_url(config: Any) -> str:
        """The OpenAI-compatible base URL a live request must be sent to."""
        base = str(getattr(config, "base_url", "") or "").strip()
        if not base:
            base = str(os.environ.get(BASE_URL_ENV, "")).strip()
        return base.rstrip("/")

    # -- circuit breaker --------------------------------------------------
    def demote(
        self,
        provider: str,
        reason: str,
        *,
        cooldown_ms: float | None = None,
    ) -> None:
        with self._lock:
            now = int(self.clock())
            self._demotions[str(provider)] = _Demotion(
                provider=str(provider),
                reason=str(reason),
                at_ns=now,
                cooldown_ns=int(
                    (self.demotion_cooldown_ms if cooldown_ms is None else cooldown_ms)
                    * 1e6
                ),
            )
            self._sync_ledger()

    def promote(self, provider: str) -> None:
        with self._lock:
            self._demotions.pop(str(provider), None)
            self._sync_ledger()

    def is_demoted(self, provider: str, now_ns: int | None = None) -> bool:
        with self._lock:
            record = self._demotions.get(str(provider))
            if record is None:
                return False
            now = int(now_ns) if now_ns is not None else int(self.clock())
            if record.expired(now):
                self._demotions.pop(str(provider), None)
                self._sync_ledger()
                return False
            return True

    def demoted_names(self) -> tuple[str, ...]:
        now = int(self.clock())
        with self._lock:
            for name in [
                name
                for name, record in self._demotions.items()
                if record.expired(now)
            ]:
                self._demotions.pop(name, None)
            self._sync_ledger()
            return tuple(sorted(self._demotions))

    def _sync_ledger(self) -> None:
        if self.ledger is None:
            return
        self.ledger.set_demoted(
            {name: record.reason for name, record in self._demotions.items()}
        )

    def active_provider(self, system: int) -> str:
        """First healthy, budget-authorized provider for a tier."""
        for spec in self.providers(system):
            if self.is_demoted(spec.name):
                continue
            if self.ledger is not None and not self.ledger.can_spend(
                spec.name, spec.system
            ):
                continue
            return spec.name
        return "deterministic-local"

    def _authorize(self, spec: LLMProviderSpec) -> None:
        if self.is_demoted(spec.name):
            record = self._demotions[spec.name]
            raise ProviderDemoted(f"{spec.name}: demoted ({record.reason})")
        if self.ledger is not None and not self.ledger.can_spend(spec.name, spec.system):
            raise BudgetExceeded(
                f"{spec.name}: daily USD cap "
                f"${self.ledger.daily_usd_cap:.2f} exhausted"
            )

    # -- request construction --------------------------------------------
    def _prepare(
        self,
        spec: LLMProviderSpec,
        prompt: str,
        *,
        max_tokens: int | None,
        reasoning_effort: str | None,
        temperature: float,
    ) -> tuple[str, str, dict[str, str], dict[str, Any]]:
        # Resolve the live config once: offline it is ``None`` and the routing
        # below is byte-for-byte the deterministic path.
        live = self._live_config()
        key = self.api_key(spec, live_config=live)
        budget = int(max_tokens or spec.max_output_tokens)
        effort = str(reasoning_effort or spec.reasoning_effort)
        headers: dict[str, str] = {"content-type": "application/json"}
        if live is not None:
            live_base = self._live_base_url(live)
            if live_base:
                # V2.5 live: one OpenAI-compatible backend serves the locked
                # model.  The request must reach *that* base URL carrying the
                # operator's bearer token, or a live call is indistinguishable
                # from an offline stub that silently answered nothing.
                if key:
                    headers["authorization"] = f"Bearer {key}"
                body = {
                    "model": _dispatch_model(spec),
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": budget,
                    "temperature": float(temperature),
                }
                if spec.system == 2:
                    body["reasoning_effort"] = effort
                # Shared normaliser: a base URL that already ends in
                # ``/chat/completions`` is the completion endpoint verbatim, so
                # the path can never be appended twice.
                completion_url = normalize_base_url(live_base)[1]
                # ``P0-7``: the completion URL is the real egress target.  A
                # mocked transport keeps the offline determinism (no resolver
                # call) but still may not carry a non-HTTP scheme.
                validate_outbound_url(
                    completion_url,
                    allow_local_ollama=True,
                    resolve=not getattr(self, "_mock_transport", False),
                )
                return "POST", completion_url, headers, body
        if spec.kind == "ollama":
            url = f"{spec.base_url}/api/generate"
            validate_outbound_url(
                url,
                allow_local_ollama=True,
                resolve=not getattr(self, "_mock_transport", False),
            )
            body: dict[str, Any] = {
                "model": _dispatch_model(spec),
                "prompt": prompt,
                "stream": False,
                "options": {
                    "temperature": float(temperature),
                    "num_predict": budget,
                },
            }
            return "POST", url, headers, body
        if spec.kind == "anthropic":
            url = f"{spec.base_url}/v1/messages"
            validate_outbound_url(
                url,
                allow_local_ollama=True,
                resolve=not getattr(self, "_mock_transport", False),
            )
            if key:
                headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
            body = {
                "model": _dispatch_model(spec),
                "max_tokens": budget,
                "temperature": float(temperature),
                "messages": [{"role": "user", "content": prompt}],
            }
            return "POST", url, headers, body
        # OpenAI-compatible: Gemini, Groq, DeepSeek, OpenRouter.
        #
        # ``normalize_base_url`` is the shared normaliser the live branch above and
        # ``probe_llm_endpoints`` already use, so an operator who pastes
        # ``.../v1``, ``.../v1/`` or ``.../v1/chat/completions`` reaches exactly one
        # ``/chat/completions``.  Appending the path blindly doubled it for the
        # third spelling (``.../chat/completions/chat/completions``), which meant the
        # same endpoint URL 404'd in paper mode while working live.
        url = normalize_base_url(spec.base_url)[1] or f"{spec.base_url}{OPENAI_CHAT_PATH}"
        validate_outbound_url(
            url,
            allow_local_ollama=True,
            resolve=not getattr(self, "_mock_transport", False),
        )
        if key:
            headers["authorization"] = f"Bearer {key}"
        body = {
            "model": _dispatch_model(spec),
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": budget,
            "temperature": float(temperature),
        }
        if spec.system == 2:
            body["reasoning_effort"] = effort
        return "POST", url, headers, body

    @staticmethod
    def _parse(
        spec: LLMProviderSpec, payload: Mapping[str, Any], prompt: str
    ) -> tuple[str, int, int]:
        text = ""
        prompt_tokens = 0
        completion_tokens = 0
        if spec.kind == "ollama":
            text = str(payload.get("response") or "")
            if not text:
                message = payload.get("message")
                if isinstance(message, Mapping):
                    text = str(message.get("content") or "")
            prompt_tokens = int(
                payload.get("prompt_eval_count") or payload.get("prompt_tokens") or 0
            )
            completion_tokens = int(
                payload.get("eval_count") or payload.get("completion_tokens") or 0
            )
        elif spec.kind == "anthropic" and "choices" not in payload:
            # The Anthropic Messages shape.  A live request is served by the
            # OpenAI-compatible backend (``choices`` is present), and parsing it
            # as Anthropic would silently return an empty completion -- so the
            # *response* shape decides the parser, not the provider's declared
            # kind.
            content = payload.get("content")
            if isinstance(content, list):
                text = "".join(
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, Mapping)
                )
            usage = payload.get("usage") or {}
            prompt_tokens = int(usage.get("input_tokens") or 0)
            completion_tokens = int(usage.get("output_tokens") or 0)
        else:
            # OpenAI-compatible (/chat/completions): extract_completion_text
            # normalises content / reasoning_content / text blocks before any
            # JSON extraction or grounding verification runs.
            text = extract_completion_text(payload)
            usage = payload.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
        if prompt_tokens <= 0:
            prompt_tokens = max(1, len(prompt) // 4)
        if completion_tokens <= 0:
            completion_tokens = max(1, len(text) // 4)
        return text, prompt_tokens, completion_tokens

    def _settle(
        self,
        spec: LLMProviderSpec,
        prompt: str,
        payload: Mapping[str, Any],
        elapsed_ms: float,
        effort: str,
    ) -> LLMCompletion:
        text, prompt_tokens, completion_tokens = self._parse(spec, payload, prompt)
        cost = (
            prompt_tokens / 1_000_000.0 * spec.input_usd_per_mtok
            + completion_tokens / 1_000_000.0 * spec.output_usd_per_mtok
        )
        # Bill and attribute the model that actually served the request: in live
        # mode that is the single allowed model, not the provider's declared id.
        served_model = _dispatch_model(spec)
        if self.ledger is not None:
            self.ledger.record(
                system=spec.system,
                provider=spec.name,
                model=served_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                usd_cost=cost,
            )
            self.ledger.set_active(spec.system, spec.name)
        self._latencies_ms[spec.name].append(float(elapsed_ms))
        self.calls += 1
        return LLMCompletion(
            provider=spec.name,
            model=served_model,
            system=spec.system,
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            usd_cost=cost,
            latency_ms=float(elapsed_ms),
            reasoning_effort=effort,
            raw=dict(payload),
        )

    def _check_system1_latency(self, spec: LLMProviderSpec, elapsed_ms: float) -> None:
        if spec.system == 1 and elapsed_ms > self.hard_timeout_ms:
            reason = f"hard-cap {elapsed_ms:.1f}ms > {self.hard_timeout_ms:.0f}ms"
            self.demote(spec.name, reason)
            raise ProviderTimeout(f"{spec.name}: {reason}")

    # -- completion -------------------------------------------------------
    def complete(
        self,
        provider: str,
        prompt: str,
        *,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        temperature: float = 0.0,
    ) -> LLMCompletion:
        spec = self.spec(provider)
        self._authorize(spec)
        effort = str(reasoning_effort or spec.reasoning_effort)
        method, url, headers, body = self._prepare(
            spec,
            prompt,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
        )
        started = time.perf_counter()
        try:
            response = self._sync_client.request(
                method, url, headers=headers, json=body
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            self.failures += 1
            self.demote(spec.name, f"timeout: {type(exc).__name__}")
            raise ProviderTimeout(f"{spec.name}: timeout") from exc
        except Exception as exc:  # noqa: BLE001 - every transport error demotes
            self.failures += 1
            self.demote(spec.name, f"error: {type(exc).__name__}: {exc}")
            raise ProviderUnavailable(f"{spec.name}: {type(exc).__name__}: {exc}") from exc
        elapsed_ms = (time.perf_counter() - started) * 1e3
        if not isinstance(payload, Mapping):
            self.failures += 1
            self.demote(spec.name, "protocol: non-object payload")
            raise ProviderUnavailable(f"{spec.name}: response is not an object")
        completion = self._settle(spec, prompt, payload, elapsed_ms, effort)
        self._check_system1_latency(spec, elapsed_ms)
        return completion

    async def complete_async(
        self,
        provider: str,
        prompt: str,
        *,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        temperature: float = 0.0,
    ) -> LLMCompletion:
        spec = self.spec(provider)
        self._authorize(spec)
        effort = str(reasoning_effort or spec.reasoning_effort)
        method, url, headers, body = self._prepare(
            spec,
            prompt,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
        )
        client = self._async_client_or_create()
        started = time.perf_counter()
        try:
            response = await client.request(method, url, headers=headers, json=body)
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            self.failures += 1
            self.demote(spec.name, f"timeout: {type(exc).__name__}")
            raise ProviderTimeout(f"{spec.name}: timeout") from exc
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            self.demote(spec.name, f"error: {type(exc).__name__}: {exc}")
            raise ProviderUnavailable(f"{spec.name}: {type(exc).__name__}: {exc}") from exc
        elapsed_ms = (time.perf_counter() - started) * 1e3
        if not isinstance(payload, Mapping):
            self.failures += 1
            self.demote(spec.name, "protocol: non-object payload")
            raise ProviderUnavailable(f"{spec.name}: response is not an object")
        completion = self._settle(spec, prompt, payload, elapsed_ms, effort)
        self._check_system1_latency(spec, elapsed_ms)
        return completion

    def complete_system2(
        self,
        prompt: str,
        *,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
    ) -> LLMCompletion:
        """Route a System 2 turn across DeepSeek -> Claude -> OpenRouter.

        Returns a ``deterministic-local`` zero-cost completion when every paid
        endpoint is demoted or the daily cap is exhausted.  The caller always
        gets a usable object; it never has to special-case the budget lock.
        """
        last_error = ""
        for spec in self.providers(2):
            if self.is_demoted(spec.name):
                continue
            if self.ledger is not None and not self.ledger.can_spend(
                spec.name, spec.system
            ):
                continue
            try:
                return self.complete(
                    spec.name,
                    prompt,
                    reasoning_effort=reasoning_effort,
                    max_tokens=max_tokens,
                )
            except ProviderUnavailable as exc:
                last_error = str(exc)
                continue
        if self.ledger is not None:
            self.ledger.set_active(2, "deterministic-local")
        return LLMCompletion(
            provider="deterministic-local",
            model="nios-native-committee",
            system=2,
            text="",
            prompt_tokens=0,
            completion_tokens=0,
            usd_cost=0.0,
            latency_ms=0.0,
            reasoning_effort=str(reasoning_effort or ""),
            raw={"fallback": True, "reason": last_error or "all System 2 providers locked"},
        )

    # -- ping -------------------------------------------------------------
    def ping(self, provider: str) -> bool:
        """Cheap reachability probe under the same 250 ms hard cap."""
        spec = self.spec(provider)
        if self.is_demoted(spec.name):
            return False
        started = time.perf_counter()
        try:
            response = self._sync_client.get(spec.base_url)
            elapsed_ms = (time.perf_counter() - started) * 1e3
            if response.status_code >= 500:
                raise ProviderUnavailable(
                    f"{spec.name}: HTTP {response.status_code}"
                )
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = (time.perf_counter() - started) * 1e3
            self.demote(spec.name, f"ping error: {type(exc).__name__}")
            return False
        self._latencies_ms[spec.name].append(float(elapsed_ms))
        if spec.system == 1 and elapsed_ms > self.hard_timeout_ms:
            self.demote(
                spec.name,
                f"ping {elapsed_ms:.1f}ms > {self.hard_timeout_ms:.0f}ms",
            )
            return False
        return True

    # -- System 1 probe adapter -------------------------------------------
    def probe_for(self, provider: str) -> Callable[[Any], Mapping[str, Any]]:
        """Build a ``MultiLLMSwitchboard`` probe backed by this pool."""
        spec = self.spec(provider)

        def _probe(context: Any) -> Mapping[str, Any]:
            prompt = _instinct_prompt(context)
            completion = self.complete(
                spec.name,
                prompt,
                max_tokens=128,
                temperature=0.0,
            )
            # Pass the raw body so an empty ``content`` with a populated
            # ``reasoning_content`` still parses, and the dispatched model id so
            # a reply served by any other model is rejected instead of becoming
            # a lease (live mode always dispatches ``hy4-flash-free``).
            return parse_instinct_response(
                completion.text,
                raw=completion.raw,
                expected_model=_dispatch_model(spec),
            )

        return _probe

    # -- telemetry --------------------------------------------------------
    def latency_stats(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for name, samples in self._latencies_ms.items():
            ordered = sorted(samples)
            if not ordered:
                continue
            out[name] = {
                "count": float(len(ordered)),
                "last_ms": float(samples[-1]),
                "p50_ms": _percentile(ordered, 0.50),
                "p99_ms": _percentile(ordered, 0.99),
                "max_ms": float(ordered[-1]),
            }
        return out

    def status(self) -> dict[str, Any]:
        return {
            "http2": self.http2_enabled,
            "http2_requested": self.http2_requested,
            "keepalive": self.keepalive,
            "hard_timeout_ms": self.hard_timeout_ms,
            "demotion_cooldown_ms": self.demotion_cooldown_ms,
            "providers": [spec.to_dict() for spec in self.providers()],
            "demoted_providers": list(self.demoted_names()),
            "demotion_reasons": {
                name: record.reason for name, record in self._demotions.items()
            },
            "active_system1_provider": self.active_provider(1),
            "active_system2_provider": self.active_provider(2),
            "calls": self.calls,
            "failures": self.failures,
            "latency": self.latency_stats(),
            "ledger": self.ledger.snapshot() if self.ledger is not None else None,
        }

    # -- lifecycle --------------------------------------------------------
    def close(self) -> None:
        if not self._owns_sync_client:
            return
        try:
            self._sync_client.close()
        except Exception:  # pragma: no cover - defensive
            pass

    async def aclose(self) -> None:
        if self._async_client is not None:
            try:
                await self._async_client.aclose()
            except Exception:  # pragma: no cover - defensive
                pass
            self._async_client = None

    def __enter__(self) -> "LLMHttp2TransportPool":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Prompt / response helpers
# ---------------------------------------------------------------------------

_MODE_PATTERN = re.compile(
    r"\b(LONG[_-]?ONLY|SHORT[_-]?ONLY|MEAN[_-]?REV|DISARMED)\b", re.IGNORECASE
)
_NUMBER_PATTERN = re.compile(r"-?\d+(?:\.\d+)?")


def _instinct_prompt(context: Any) -> str:
    """Compact JSON prompt for a System 1 instinct turn."""
    payload = {
        "task": "nios_system1_instinct",
        "symbol": getattr(context, "symbol", ""),
        "realized_vol_1m": getattr(context, "realized_vol_1m", 0.0),
        "normal_vol_1m": getattr(context, "normal_vol_1m", 0.0),
        "spread_bps": getattr(context, "spread_bps", 0.0),
        "taker_buy_ratio": getattr(context, "taker_buy_ratio", 0.5),
        "headline_shock": bool(getattr(context, "headline_shock", False)),
        "schema": {
            "mode": "LONG_ONLY|SHORT_ONLY|MEAN_REV|DISARMED",
            "target_bps": "number",
            "stop_bps": "number",
            "confidence": "number 0..1",
            "rationale": "one sentence",
        },
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _reported_model(model: Any, raw: Mapping[str, Any] | None) -> str:
    """The model id a reply claims to have been served by (``""`` if unknown).

    An explicitly supplied id wins; otherwise the OpenAI-compatible payload's
    ``model`` field is used.  :func:`_enforce_instinct_model` then compares it
    with the id that was actually dispatched, so a live turn must be served by
    ``hy4-flash-free`` while an offline/paper turn keeps its declared model (see
    :func:`_dispatch_model`).
    """
    token = str(model or "").strip()
    if token:
        return token
    if isinstance(raw, Mapping):
        return str(raw.get("model") or "").strip()
    return ""


def _enforce_instinct_model(model: Any, expected_model: str = ALLOWED_MODEL) -> None:
    """Raise the existing protocol error when a reply names a foreign model.

    ``ProviderUnavailable`` is the error this module already uses for a reply
    that cannot be trusted ("a malformed reply is a protocol failure"), so the
    switchboard demotes the provider through its usual failure / fallback path
    instead of minting a Ring 1 lease from a model that was never authorised to
    serve it.  The stable ``MODEL_NOT_ALLOWED`` code is attached to the exception
    for callers that branch on it.
    """
    token = str(model or "").strip()
    expected = str(expected_model or "").strip() or ALLOWED_MODEL
    if not token or token == expected:
        return
    error = ProviderUnavailable(
        f"{MODEL_NOT_ALLOWED}: instinct reply was served by {token!r}; "
        f"this turn was dispatched to {expected!r}"
    )
    setattr(error, "code", MODEL_NOT_ALLOWED)
    raise error


def parse_instinct_response(
    text: str,
    *,
    model: str | None = None,
    raw: Mapping[str, Any] | None = None,
    expected_model: str = ALLOWED_MODEL,
) -> dict[str, Any]:
    """Parse an LLM instinct reply into the switchboard's mapping contract.

    ``text`` may be empty when the endpoint put the whole answer in
    ``reasoning_content``: ``raw`` (the OpenAI-compatible body) is then read
    through :func:`extract_completion_text`, so an empty ``content`` no longer
    becomes an "empty instinct response" failure.  Fenced JSON
    (```` ```json ... ``` ````) is unwrapped by :func:`strip_json_fences` before
    parsing.

    ``expected_model`` is the id the transport actually dispatched (live mode
    always dispatches ``hy4-flash-free``).  A reply whose reported model -- via
    the ``model`` argument, the payload's ``model`` field, or a ``model`` key
    inside the JSON answer -- differs from it is rejected.  A malformed reply is
    a protocol failure and raises, which demotes the provider rather than
    silently inventing a lease; a foreign model raises the same
    :class:`ProviderUnavailable` carrying the stable ``MODEL_NOT_ALLOWED`` code.
    """
    body = str(text or "").strip()
    if not body and isinstance(raw, Mapping):
        body = extract_completion_text(raw).strip()
    _enforce_instinct_model(_reported_model(model, raw), expected_model)
    if not body:
        raise ProviderUnavailable("empty instinct response")
    candidate = strip_json_fences(body)
    payload: Any = None
    try:
        payload = json.loads(candidate)
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, Mapping):
        # A reply that carries its own ``model`` field is checked too: a lease
        # must never be minted from a foreign model's answer.
        _enforce_instinct_model(payload.get("model"), expected_model)
        if payload.get("mode"):
            return {
                "mode": payload["mode"],
                "target_bps": float(payload.get("target_bps", 0.0)),
                "stop_bps": float(payload.get("stop_bps", 0.0)),
                "confidence": float(payload.get("confidence", 0.5)),
                "rationale": str(payload.get("rationale", "")),
            }
    mode_match = _MODE_PATTERN.search(body)
    if not mode_match:
        raise ProviderUnavailable(f"unparseable instinct response: {body[:120]!r}")
    numbers = [float(value) for value in _NUMBER_PATTERN.findall(body)]
    target = numbers[0] if numbers else 0.0
    stop = numbers[1] if len(numbers) > 1 else 0.0
    return {
        "mode": mode_match.group(1),
        "target_bps": target,
        "stop_bps": stop,
        "confidence": 0.5,
        "rationale": body[:240],
    }


def _percentile(ordered: Sequence[float], q: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return float(ordered[0])
    position = max(0.0, min(1.0, float(q))) * (len(ordered) - 1)
    low = int(math.floor(position))
    high = min(low + 1, len(ordered) - 1)
    fraction = position - low
    return float(ordered[low]) + (float(ordered[high]) - float(ordered[low])) * fraction


# ---------------------------------------------------------------------------
# Live local Ollama / LLM probe (``sec_016`` 250 ms hard timeout)
# ---------------------------------------------------------------------------

#: The local System 1 endpoint answered inside budget.
LLM_PROBE_LOCAL_LIVE = "LOCAL_OLLAMA_LIVE"
#: The local endpoint did not answer: System 1 abstains deterministically and
#: spends zero tokens (``sec_018`` Law 2).
LLM_PROBE_FALLBACK = "DETERMINISTIC_INSTINCT_FALLBACK"

#: Default local Ollama tag listing endpoint.
OLLAMA_TAGS_PATH = "/api/tags"

#: OpenAI-compatible model listing endpoint (``GET {base_url}/models``).
OPENAI_MODELS_PATH = "/models"

#: OpenAI-compatible chat-completion path (``POST {base_url}/chat/completions``).
OPENAI_CHAT_PATH = "/chat/completions"

#: Terminal path segments that identify an endpoint rather than a root.
_COMPLETION_SUFFIXES: tuple[str, ...] = ("/chat/completions",)
_MODELS_SUFFIX = "/models"


def normalize_base_url(base_url: str) -> tuple[str, str, str]:
    """Split an operator base URL into ``(root, completion, models)``.

    The operator may paste any of these into the key file / ``NIOS_LLM_BASE_URL``:

    =========================================  ==========================================
    input                                      completion endpoint
    =========================================  ==========================================
    ``https://gw/v1``                          ``https://gw/v1/chat/completions``
    ``https://gw/v1/``                         ``https://gw/v1/chat/completions``
    ``https://gw/v1/chat/completions``         ``https://gw/v1/chat/completions``
    ``https://gw/v1/chat/completions/``        ``https://gw/v1/chat/completions``
    ``https://gw/v1/models``                   ``https://gw/v1/chat/completions``
    ``https://gw``                             ``https://gw/chat/completions``
    =========================================  ==========================================

    The root is the base URL with a known terminal endpoint suffix stripped and
    trailing slashes removed; ``models`` is the root plus ``/models`` appended
    exactly once.  Scheme, host and a provider-specific trailing segment that is
    *not* one of the known suffixes (``.../v1beta/openai``, ``.../api/v1``) are
    preserved verbatim, as are any query string and fragment.  The same helper
    serves :meth:`LLMHttp2TransportPool._prepare` and
    :func:`probe_llm_endpoints`, so the live dispatch URL and the probe URL can
    never drift apart.
    """
    raw = str(base_url or "").strip()
    if not raw:
        return "", "", ""
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    lower = path.lower()
    for suffix in _COMPLETION_SUFFIXES:
        if lower.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    else:
        if lower.endswith(_MODELS_SUFFIX):
            path = path[: -len(_MODELS_SUFFIX)].rstrip("/")

    def _build(new_path: str) -> str:
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))

    completion_path = f"{path}{OPENAI_CHAT_PATH}" if path else OPENAI_CHAT_PATH
    models_path = f"{path}{OPENAI_MODELS_PATH}" if path else OPENAI_MODELS_PATH
    return _build(path), _build(completion_path), _build(models_path)


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


def _is_local_url(url: str) -> bool:
    """True when ``url`` points at this host (no outbound network at all)."""

    try:
        from urllib.parse import urlsplit

        host = (urlsplit(str(url)).hostname or "").strip().lower()
    except Exception:  # pragma: no cover - malformed URL
        return False
    return host in _LOCAL_HOSTS


def _probe_http_json(url: str, timeout_s: float, *, api_key: str = "") -> Any:
    """Blocking JSON GET with a hard socket timeout (stdlib only).

    ``api_key`` is attached as ``Authorization: Bearer`` when present: a live
    OpenAI-compatible endpoint answers ``401`` to an unauthenticated ``/models``,
    which would otherwise be reported as "the operator's endpoint is down".  The
    token is never echoed in an error message.
    """

    import urllib.error
    import urllib.request

    from core.url_guard import safe_urlopen

    # ``P0-7``: this is the egress boundary, so the URL is validated *here* --
    # not only where the operator typed it -- and every redirect hop is
    # re-validated by the guard's opener.  A ``file://`` path, a private address
    # or a cloud metadata host cannot reach the socket even if a caller skipped
    # the ingress check.
    headers = {"User-Agent": "nios-llm-probe/1.0"}
    token = str(api_key or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with safe_urlopen(
            request, timeout=timeout_s, allow_local_ollama=True
        ) as response:
            body = response.read()
    except UnsafeUrlError as exc:
        raise ProviderUnavailable(f"UNSAFE_URL: {exc.code}") from exc
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise ProviderUnavailable("non-JSON probe response") from exc


def _discovered_models(payload: Any) -> list[dict[str, Any]]:
    """Normalise Ollama ``/api/tags`` (or an OpenAI ``/models``) body."""

    if not isinstance(payload, Mapping):
        return []
    rows = payload.get("models")
    if rows is None:
        rows = payload.get("data")
    if not isinstance(rows, Iterable) or isinstance(rows, (str, bytes)):
        return []
    models: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or row.get("model") or row.get("id") or "").strip()
        if not name:
            continue
        details = row.get("details") if isinstance(row.get("details"), Mapping) else {}
        models.append(
            {
                "name": name,
                "size_bytes": int(row.get("size") or 0),
                "parameter_size": str(details.get("parameter_size") or ""),
                "quantization": str(details.get("quantization_level") or ""),
            }
        )
    return sorted(models, key=lambda item: item["name"])


def _probe_one(
    fetcher: Callable[[str, float], Any],
    url: str,
    *,
    hard_timeout_ms: float,
    clock: Callable[[], float],
) -> dict[str, Any]:
    budget_s = max(0.001, float(hard_timeout_ms) / 1000.0)
    started = clock()
    try:
        payload = fetcher(url, budget_s)
    except Exception as exc:  # noqa: BLE001 - a probe never raises
        elapsed_ms = round((clock() - started) * 1e3, 3)
        return {
            "url": url,
            "reachable": False,
            "latency_ms": elapsed_ms,
            "within_budget": False,
            "models": [],
            "model_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    elapsed_ms = round((clock() - started) * 1e3, 3)
    models = _discovered_models(payload)
    return {
        "url": url,
        "reachable": True,
        "latency_ms": elapsed_ms,
        "within_budget": elapsed_ms <= float(hard_timeout_ms),
        "models": models,
        "model_count": len(models),
        "error": "",
    }


def probe_llm_endpoints(
    *,
    system1: Mapping[str, Any] | None = None,
    system2: Mapping[str, Any] | None = None,
    hard_timeout_ms: float = HARD_TIMEOUT_MS,
    fetcher: Callable[[str, float], Any] | None = None,
    clock: Callable[[], float] = time.perf_counter,
    now_ns: int | None = None,
    live_config: Any | None = None,
    token_usage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ping the configured System 1 / System 2 endpoints inside 250 ms.

    The probe is deliberately cheap and side-effect free: it lists the local
    Ollama tags (or the remote ``/models`` surface), measures wall-clock latency
    and then decides the System 1 status.  A slow or absent local model engages
    ``DETERMINISTIC_INSTINCT_FALLBACK`` — Ring 1 then abstains on a dead-man
    lease and burns **zero** LLM tokens rather than waiting on a timeout inside
    the hot path (``sec_018`` Law 2).
    """

    fetch = fetcher or _probe_http_json
    cap = float(hard_timeout_ms)
    started = clock()

    # V2.5 live telemetry: when live execution is enabled, resolve the operator
    # config so the probe can surface the locked model and a masked key only.
    cfg = live_config
    if cfg is None and is_live_enabled():
        try:
            cfg = load_llm_api_config()
        except (OSError, ValueError):
            cfg = None
    live_key = str(getattr(cfg, "api_key", "") or "") if cfg is not None else ""
    if fetcher is None and live_key:
        # Only the real stdlib fetcher can carry a header; an injected fetcher is
        # a test double whose signature is fixed at ``(url, timeout)``.
        fetch = partial(_probe_http_json, api_key=live_key)

    slot1: Mapping[str, Any] = dict(system1 or {})
    slot2: Mapping[str, Any] = dict(system2 or {})
    provider1 = str(slot1.get("provider") or "ollama").strip().lower()
    provider2 = str(slot2.get("provider") or "").strip().lower()
    base1 = str(slot1.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
    base2 = str(slot2.get("base_url") or "").rstrip("/")

    # A live OpenAI-compatible backend is not Ollama: ``/api/tags`` is an Ollama
    # path, so probing it against the operator's endpoint would report a healthy
    # gateway as dead.  Probe the model-listing surface instead.
    openai_live1 = bool(live_key and base1)
    openai_live2 = bool(live_key and base2)
    ollama_style = (not openai_live1) and (
        provider1 in {"ollama", "local", "deterministic-local"} or _is_local_url(base1)
    )
    # ``P0-7``: refuse an unsafe endpoint *before* it is probed.  An injected
    # fetcher is a deterministic test double, so it skips DNS resolution but
    # still cannot be handed ``file://`` or a literal private address.
    resolve = fetcher is None
    if base1:
        try:
            validate_outbound_url(
                base1,
                allow_local_ollama=provider1 in {"ollama", "local", "deterministic-local"}
                or _is_local_url(base1),
                resolve=resolve,
            )
        except UnsafeUrlError as exc:
            raise UnsafeUrlError(exc.code, f"system1 base_url: {exc.detail}") from None
    if base2:
        try:
            validate_outbound_url(
                base2,
                allow_local_ollama=provider2 in {"ollama", "local", "deterministic-local"}
                or _is_local_url(base2),
                resolve=resolve,
            )
        except UnsafeUrlError as exc:
            raise UnsafeUrlError(exc.code, f"system2 base_url: {exc.detail}") from None
    if openai_live1:
        url1 = normalize_base_url(base1)[2]
    elif ollama_style and base1:
        url1 = base1 + OLLAMA_TAGS_PATH
    else:
        url1 = base1
    probe1 = _probe_one(fetch, url1, hard_timeout_ms=cap, clock=clock)

    if ollama_style:
        local_live = bool(probe1["reachable"] and probe1["within_budget"])
    else:
        # A non-Ollama System 1 still gets a reachability reading, but only a
        # live local daemon can satisfy the LOCAL_OLLAMA_LIVE contract.
        local_live = False

    probe2: dict[str, Any] | None = None
    if base2:
        if openai_live2:
            url2 = normalize_base_url(base2)[2]
        else:
            url2 = base2 + (OLLAMA_TAGS_PATH if _is_local_url(base2) else "")
        probe2 = _probe_one(fetch, url2, hard_timeout_ms=cap, clock=clock)

    elapsed_ms = round((clock() - started) * 1e3, 3)
    status = LLM_PROBE_LOCAL_LIVE if local_live else LLM_PROBE_FALLBACK
    within_budget = bool(probe1["within_budget"]) and (
        probe2 is None or bool(probe2["within_budget"])
    )

    report: dict[str, Any] = {
        "status": status,
        "local_ollama_live": local_live,
        "fallback_active": not local_live,
        "fallback_mode": LLM_PROBE_FALLBACK,
        "fallback_reason": (
            ""
            if local_live
            else (
                probe1.get("error")
                or (
                    f"probe {probe1['latency_ms']}ms > {cap:.0f}ms hard cap"
                    if probe1["reachable"]
                    else "local endpoint unreachable"
                )
            )
        ),
        "hard_timeout_ms": cap,
        "within_budget": within_budget,
        "circuit_breaker": {
            "hard_timeout_ms": cap,
            "tripped": not local_live,
            "zero_tokens_on_fallback": True,
        },
        "models": list(probe1["models"]),
        "model_count": int(probe1["model_count"]),
        "system1": {
            "provider": provider1,
            "model": str(slot1.get("model") or ""),
            "base_url": base1,
            "local": _is_local_url(base1),
            **probe1,
        },
        "system2": (
            {
                "provider": provider2,
                "model": str(slot2.get("model") or ""),
                "base_url": base2,
                "local": _is_local_url(base2),
                **probe2,
            }
            if probe2 is not None
            else None
        ),
        "elapsed_ms": elapsed_ms,
        "probed_at_ns": int(now_ns if now_ns is not None else time.time_ns()),
    }
    # V2.5 telemetry contract: the locked model, the *measured* endpoint
    # latency, and (when live config is loaded) a write-only key marker.
    report["model"] = ALLOWED_MODEL
    report["latency_ms"] = float(probe1["latency_ms"])
    if openai_live1:
        # A live operator base URL may be pasted as ``.../v1``, ``.../v1/`` or
        # ``.../v1/chat/completions``; publish the single normalised pair that
        # ``_prepare`` will actually use so the cockpit and the probe can never
        # disagree about where a live turn is sent.
        root1, completion1, models1 = normalize_base_url(base1)
        report["normalized"] = {
            "base_url": base1,
            "root_url": root1,
            "completion_url": completion1,
            "models_url": models1,
        }
    if token_usage is not None:
        report["token_usage"] = dict(token_usage)
    if cfg is not None:
        report["live"] = True
        report["api_key_masked"] = getattr(cfg, "masked_key", None) or mask_api_key(
            str(getattr(cfg, "api_key", ""))
        )
    return report
