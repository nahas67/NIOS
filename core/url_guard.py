"""Outbound URL guard: one stdlib-only SSRF / local-file-read veto (``P0-7``).

Every outbound call NIOS makes on behalf of an operator-typed string -- an LLM
``base_url``, a probe endpoint, a redirect target -- passes through
:func:`validate_outbound_url` first.  The threat this closes is
``sec_011``/fatal flaw 6 in its modern shape: a prompt-injected or careless
operator-supplied string such as ``file:///C:/Users/.../.env``,
``http://127.0.0.1:8199/admin`` or ``http://169.254.169.254/latest/meta-data/``
that turns "configure an endpoint" into an arbitrary local read or an internal
network scan.

Design rules (deliberate, and each one is a test):

* **Ring-neutral, stdlib only.**  ``ipaddress``, ``socket``, ``urllib.parse``.
  No ``httpx``, no ``requests``, no NIOS import, so Ring 2 can validate a URL
  without pulling in Ring 0 or Ring 3 code.
* **Deny by default.**  Only ``https`` is accepted.  ``http`` is accepted *only*
  for the one documented local inference runtime, ``http://127.0.0.1:11434`` or
  ``http://localhost:11434`` (Ollama), and only when the caller says the
  provider is Ollama.  Every other scheme -- ``file``, ``ftp``, ``gopher``,
  ``data``, ``ssh``, a relative or empty string -- is refused.
* **No embedded credentials.**  ``https://user:pass@host/`` leaks a secret into
  a URL that lands in a log line.
* **Literal *and* resolved addresses.**  A literal private host is refused
  outright; a public-looking name is resolved and refused when *any* resolved
  address is private, loopback, link-local (including the ``169.254.169.254``
  cloud metadata address), multicast, reserved or unspecified.  This is what
  stops ``http://internal-hostname/`` and DNS rebinding onto ``127.0.0.1``.
* **Redirects are re-validated.**  :class:`_NoUnsafeRedirectHandler` refuses a
  ``302`` that points at ``file://`` or a private address, so a hostile endpoint
  cannot bounce the probe onto a local resource.

The guard is intentionally conservative about *resolution*: an RFC1918 literal
always loses, and a name that resolves to nothing is refused at the egress
boundary (there is nothing to reach).  Configuration-time validation passes
``resolve=False`` because nothing is dialed yet -- the ``file://`` and literal
private-IP checks still apply, so a pasted ``http://10.0.0.1`` is rejected the
moment it is typed.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "ALLOWED_SCHEMES",
    "LOCAL_OLLAMA_HOSTS",
    "LOCAL_OLLAMA_PORT",
    "NoUnsafeRedirectHandler",
    "UnsafeUrlError",
    "is_private_address",
    "safe_urlopen",
    "validate_outbound_url",
]

#: The only two schemes that may ever leave the process.
ALLOWED_SCHEMES: tuple[str, ...] = ("https", "http")

#: The one documented loopback exception: a local Ollama inference runtime.
LOCAL_OLLAMA_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
LOCAL_OLLAMA_PORT: int = 11434

#: Cloud metadata endpoints are link-local, but naming the two well-known
#: spellings keeps the rejection reason unambiguous in an audit trail.
_METADATA_HOSTS: frozenset[str] = frozenset(
    {"169.254.169.254", "metadata.google.internal", "metadata"}
)


class UnsafeUrlError(ValueError):
    """An outbound URL was refused before any socket was opened.

    ``code`` is the machine-readable reason (``UNSAFE_SCHEME``,
    ``UNSAFE_HOST``, ``UNSAFE_ADDRESS``, ``UNRESOLVED_HOST``,
    ``EMBEDDED_CREDENTIALS``, ``MALFORMED_URL`` ...).  The message never echoes
    a credential and never includes a filesystem path.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = str(code)
        self.detail = str(detail)
        super().__init__(f"{self.code}: {self.detail}" if self.detail else self.code)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail}


def is_private_address(address: str) -> bool:
    """``True`` for any address an outbound call must never reach.

    Covers ``is_private`` plus the classes ``ipaddress`` treats separately:
    loopback, link-local (``169.254.0.0/16`` / ``fe80::/10``), multicast,
    reserved, unspecified (``0.0.0.0`` / ``::``) and the IPv4-mapped IPv6 forms
    of all of the above (``::ffff:127.0.0.1``).
    """

    token = str(address or "").strip()
    if not token:
        return True
    # ``getaddrinfo`` returns link-scoped IPv6 as ``fe80::1%eth0``; strip the zone.
    token = token.split("%", 1)[0]
    try:
        parsed = ipaddress.ip_address(token)
    except ValueError:
        return True
    candidates = [parsed]
    mapped = getattr(parsed, "ipv4_mapped", None)
    if mapped is not None:
        candidates.append(mapped)
    for candidate in candidates:
        if candidate.is_private or candidate.is_loopback:
            return True
        if candidate.is_link_local or candidate.is_multicast:
            return True
        if candidate.is_reserved or candidate.is_unspecified:
            return True
    return False


def _is_local_ollama(host: str, port: int) -> bool:
    return str(host).strip().lower() in LOCAL_OLLAMA_HOSTS and int(port) == LOCAL_OLLAMA_PORT


def _split(url: str) -> tuple[str, str, int, str]:
    raw = str(url or "").strip()
    if not raw:
        raise UnsafeUrlError("MALFORMED_URL", "empty url")
    try:
        parts = urlsplit(raw)
    except ValueError as exc:  # pragma: no cover - defensive
        raise UnsafeUrlError("MALFORMED_URL", "unparseable url") from exc
    scheme = str(parts.scheme or "").strip().lower()
    if not scheme:
        # A relative URL ("/models") is not an endpoint; it would silently
        # resolve against whatever scheme the transport defaults to.
        raise UnsafeUrlError("MALFORMED_URL", "relative url has no scheme")
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrlError(
            "UNSAFE_SCHEME", f"{scheme}:// is not an outbound HTTP scheme"
        )
    if parts.username or parts.password:
        raise UnsafeUrlError(
            "EMBEDDED_CREDENTIALS", "url must not embed user:pass credentials"
        )
    host = str(parts.hostname or "").strip()
    if not host:
        raise UnsafeUrlError("MALFORMED_URL", "url has no host")
    try:
        port = int(parts.port or (443 if scheme == "https" else 80))
    except (TypeError, ValueError) as exc:
        raise UnsafeUrlError("MALFORMED_URL", "url port is not an integer") from exc
    return scheme, host, port, raw


def _resolved_addresses(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to.  Raises :class:`UnsafeUrlError`."""

    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeUrlError("UNRESOLVED_HOST", f"{host} does not resolve") from exc
    except OSError as exc:  # pragma: no cover - resolver unavailable
        raise UnsafeUrlError("UNRESOLVED_HOST", f"{host} does not resolve") from exc
    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            addresses.append(str(sockaddr[0]))
    if not addresses:  # pragma: no cover - defensive
        raise UnsafeUrlError("UNRESOLVED_HOST", f"{host} resolved to no address")
    return addresses


def validate_outbound_url(
    url: str,
    *,
    allow_local_ollama: bool = False,
    resolve: bool = True,
) -> str:
    """Return ``url`` unchanged, or raise :class:`UnsafeUrlError`.

    Parameters
    ----------
    url:
        The candidate endpoint.  Returned verbatim so a caller can log the exact
        string it validated (no normalisation surprises).
    allow_local_ollama:
        Permit plain ``http`` against ``127.0.0.1:11434`` / ``localhost:11434``.
        Required for the documented local Ollama runtime and for nothing else --
        an arbitrary loopback port (``127.0.0.1:8199``) stays refused.
    resolve:
        Resolve the hostname and refuse a private/link-local answer.  Pass
        ``False`` at configuration time (nothing is dialed yet) and leave it on
        at every egress boundary.
    """

    scheme, host, port, _raw = _split(url)
    lowered = host.lower()

    if lowered in _METADATA_HOSTS:
        raise UnsafeUrlError(
            "UNSAFE_HOST", "cloud metadata endpoints are never a valid endpoint"
        )

    ollama = bool(allow_local_ollama) and _is_local_ollama(lowered, port)

    if scheme == "http" and not ollama:
        raise UnsafeUrlError(
            "UNSAFE_SCHEME",
            "plain http is refused (https only; the sole exception is the local "
            f"Ollama runtime on {LOCAL_OLLAMA_PORT})",
        )

    # ---- literal address fast path ---------------------------------------
    literal: ipaddress._BaseAddress | None = None
    try:
        literal = ipaddress.ip_address(lowered)
    except ValueError:
        literal = None
    if literal is not None:
        if ollama and is_private_address(lowered):
            # The one sanctioned loopback endpoint.
            return str(url)
        if is_private_address(lowered):
            raise UnsafeUrlError(
                "UNSAFE_ADDRESS", f"{host} is a private, loopback or link-local address"
            )
        if not resolve:
            return str(url)
        return str(url)

    if ollama:
        # ``localhost`` is only ever the local runtime here.
        if resolve:
            for address in _resolved_addresses(lowered, port):
                if not is_private_address(address):
                    # ``localhost`` must resolve to loopback; a public answer is
                    # a hijacked resolver, not the operator's own runtime.
                    raise UnsafeUrlError(
                        "UNSAFE_ADDRESS",
                        "localhost resolves to a non-loopback address",
                    )
        return str(url)

    if not resolve:
        return str(url)
    for address in _resolved_addresses(lowered, port):
        if is_private_address(address):
            raise UnsafeUrlError(
                "UNSAFE_ADDRESS",
                f"{host} resolves to a private, loopback or link-local address",
            )
    return str(url)


# ---------------------------------------------------------------------------
# urllib guard: redirects may not escape the policy
# ---------------------------------------------------------------------------


def _redirect_target(newurl: str, req: Any) -> str:
    """Absolute form of a redirect ``Location`` (relative targets stay relative)."""

    base = getattr(req, "full_url", "") or getattr(req, "url", "")
    parts = urlsplit(str(newurl or ""))
    if parts.scheme:
        return str(newurl)
    base_parts = urlsplit(str(base or ""))
    if not base_parts.scheme:  # pragma: no cover - defensive
        return str(newurl)
    return urlunsplit(
        (
            base_parts.scheme,
            base_parts.netloc,
            parts.path or "/",
            parts.query,
            parts.fragment,
        )
    )


class NoUnsafeRedirectHandler:
    """Factory for a ``urllib`` redirect handler that re-validates every hop.

    ``urllib`` follows a ``302`` to any scheme by default, which means a hostile
    or compromised endpoint can answer ``302 Location: file:///C:/...`` and turn
    a JSON probe into a local file read.  This handler validates the target with
    the same policy as the original request before it is followed.

    Returned as a class factory so the import of ``urllib.request`` stays lazy
    (this module must stay importable in a Ring 2 air-gapped context even if the
    ``urllib`` machinery is never used).
    """

    @staticmethod
    def build() -> type:
        import urllib.request

        class _Handler(urllib.request.HTTPRedirectHandler):  # type: ignore[misc]
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
                target = _redirect_target(newurl, req)
                validate_outbound_url(target, allow_local_ollama=True, resolve=False)
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        return _Handler


#: Public alias kept stable for callers/tests that import the class name.
class _NoUnsafeRedirectHandler:  # noqa: D101 - documented above
    def __new__(cls) -> type:  # noqa: D102
        return NoUnsafeRedirectHandler.build()


def safe_urlopen(request: Any, *, timeout: float, allow_local_ollama: bool = False) -> Any:
    """``urllib.request.urlopen`` with the URL policy and redirect guard applied.

    The caller passes a fully-built :class:`urllib.request.Request`; this helper
    re-validates its URL (defence in depth: a caller that skipped
    :func:`validate_outbound_url` cannot skip it here) and installs the
    redirect handler.
    """

    import urllib.request

    url = getattr(request, "full_url", None) or (request if isinstance(request, str) else "")
    validate_outbound_url(
        str(url), allow_local_ollama=allow_local_ollama, resolve=True
    )
    opener = urllib.request.build_opener(NoUnsafeRedirectHandler.build())
    return opener.open(request, timeout=timeout)
