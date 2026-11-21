"""Windows-safe reclamation of scratch directories this process owns.

Every NIOS component that mints a temporary working directory (the launcher's
runtime/smoke scratch dirs, the TigerBeetle provisioner's throwaway replica,
the orchestrator's own ``workspace=None`` fallback) must be able to delete it
again deterministically.  On Windows a plain :func:`shutil.rmtree` is not
enough: a file that a child process, an antivirus scanner or a memory-mapped
reader still holds open makes the unlink fail with ``WinError 32`` ("the file
is being used by another process"), and read-only entries abort the walk.  A
failed delete is not an error the caller can act on, so the retries live here,
are bounded, and never raise.

Public surface (deliberately small):

``remove_tree(path)``
    Best-effort but bounded delete.  Clears read-only attributes, retries the
    offending entry, retries the whole tree with a short exponential backoff,
    and reports whether the path is gone.  Safe on a missing path; never
    raises.
``register`` / ``unregister`` / ``cleanup_registered``
    A process-wide registry drained by an :mod:`atexit` hook, so a run that is
    interrupted (or that forgets a ``finally``) still reclaims its dirs.
``mint_temp_dir`` / ``spawn_temp_dir``
    ``mkdtemp`` that is registered on creation, and a context manager that
    always removes the directory on exit.

Import cost matters: this module is imported on hot-ish paths (the launcher's
``--smoke-test`` boot, a closing orchestrator), so ``shutil`` -- and through it
``tempfile`` -- are imported lazily, only once something is actually created or
deleted.  Nothing here allocates a lock, a thread or a type at import time
beyond a set and one ``atexit`` slot.
"""

from __future__ import annotations

import atexit
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

__all__ = [
    "cleanup_registered",
    "mint_temp_dir",
    "register",
    "remove_tree",
    "spawn_temp_dir",
    "unregister",
]

#: Absolute paths this process minted and therefore owns.  ``str`` keys keep
#: the set hashable and case-stable across ``Path``/``str`` call sites.
_REGISTERED: set[str] = set()

#: The longest single backoff nap (seconds), so a hopeless delete cannot stall
#: interpreter shutdown or a request handler for more than a few seconds.
MAX_BACKOFF_S = 0.5


def _key(path: "str | Path | bytes | os.PathLike[str]") -> str:
    """Canonical registry key for ``path`` (never raises on odd input)."""

    try:
        return os.path.abspath(os.fspath(path))
    except (TypeError, ValueError):  # pragma: no cover - exotic input
        return str(path)


# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------


def _force_writable(path: str) -> None:
    """Best-effort clear of the DOS read-only bit on ``path``."""

    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass


def _on_error(function, path, exc_info):  # pragma: no cover - exercised by tests
    """``shutil.rmtree(onerror=...)`` handler for Python < 3.12."""

    _force_writable(path)
    try:
        function(path)
    except Exception:
        pass


def _on_exc(function, path, exc_value):  # pragma: no cover - exercised by tests
    """``shutil.rmtree(onexc=...)`` handler for Python >= 3.12."""

    del exc_value
    _force_writable(path)
    try:
        function(path)
    except Exception:
        pass


def _rmtree(path: Path) -> None:
    """One unlink pass over ``path`` with a read-only-clearing handler.

    ``onexc``/``onerror`` are chosen by version so neither a ``TypeError`` nor a
    ``DeprecationWarning`` can leak into a caller that runs warnings as errors.
    """

    import shutil

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_exc)
    else:  # pragma: no cover - the release interpreter is 3.12+
        shutil.rmtree(path, onerror=_on_error)


def remove_tree(
    path: "str | Path",
    *,
    attempts: int = 6,
    base_delay: float = 0.05,
) -> bool:
    """Delete ``path`` (file or tree), retrying briefly; never raise.

    ``shutil.rmtree`` is attempted up to ``attempts`` times.  Each pass runs a
    handler that clears the read-only attribute and retries the offending
    entry, which is what a Windows ``PermissionError``/``WinError 5`` needs.
    Between passes the whole tree is retried after
    ``min(base_delay * 2 ** i, MAX_BACKOFF_S)`` seconds, which is what a
    ``WinError 32`` lock held by a dying child process needs.

    Returns ``True`` only when ``path`` no longer exists -- the caller's
    contract, rather than "no exception was raised".
    """

    target: Path
    try:
        target = Path(path)
    except (TypeError, ValueError):  # pragma: no cover - exotic input
        return False

    try:
        if not target.exists() and not target.is_symlink():
            return True
    except OSError:  # pragma: no cover - unreadable parent
        return False

    tries = max(1, int(attempts))
    delay = max(0.0, float(base_delay))

    for attempt in range(tries):
        try:
            if target.is_dir() and not target.is_symlink():
                _rmtree(target)
            else:
                target.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # A locked entry lands here; the next pass (after the backoff) is
            # the retry.  Anything else is equally non-actionable for a
            # best-effort scratch cleanup, so it is swallowed by contract.
            pass
        except Exception:  # pragma: no cover - defensive, must never raise
            pass

        try:
            if not target.exists() and not target.is_symlink():
                return True
        except OSError:  # pragma: no cover - unreadable parent
            return False

        if attempt + 1 < tries:
            try:
                time.sleep(min(delay * (2**attempt), MAX_BACKOFF_S))
            except Exception:  # pragma: no cover - interrupted sleep
                pass

    try:
        return not target.exists() and not target.is_symlink()
    except OSError:  # pragma: no cover - unreadable parent
        return False


# ---------------------------------------------------------------------------
# Process-wide registry (atexit safety net)
# ---------------------------------------------------------------------------


def register(path: "str | Path") -> Path:
    """Remember ``path`` as owned by this process and return it as a ``Path``."""

    resolved = Path(path)
    _REGISTERED.add(_key(resolved))
    return resolved


def unregister(path: "str | Path") -> None:
    """Forget ``path`` (call after a successful, explicit removal)."""

    _REGISTERED.discard(_key(path))


def cleanup_registered() -> int:
    """Remove every still-registered path; return how many are gone.

    Called by :mod:`atexit`, so it must stay fast, silent and non-raising: a
    path that is still locked is simply left behind for the OS temp cleaner.
    """

    removed = 0
    for key in tuple(_REGISTERED):
        try:
            gone = remove_tree(key)
        except Exception:  # pragma: no cover - remove_tree already guards
            gone = False
        if gone:
            _REGISTERED.discard(key)
            removed += 1
    return removed


atexit.register(cleanup_registered)


# ---------------------------------------------------------------------------
# Minting
# ---------------------------------------------------------------------------


def mint_temp_dir(prefix: str) -> Path:
    """``mkdtemp(prefix=...)`` registered for ``atexit`` reclamation."""

    import tempfile

    return register(Path(tempfile.mkdtemp(prefix=prefix)))


@contextmanager
def spawn_temp_dir(prefix: str) -> Iterator[Path]:
    """Bound scratch dir: removed and unregistered on every exit path."""

    path = mint_temp_dir(prefix)
    try:
        yield path
    finally:
        remove_tree(path)
        unregister(path)
