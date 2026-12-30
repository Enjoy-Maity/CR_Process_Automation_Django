"""
Cross-platform advisory file locking.

Used to serialise writes to *shared* files (most importantly the shared
planning-sheet workbook that several automation tasks read and rewrite).
Two or more users may run tasks concurrently; the tasks themselves stay
independent, but access to a shared file is serialised through a lock file so
the workbook can never be read/written half-way by another process/thread.

Works on both Linux (fcntl) and Windows (msvcrt) so the same code path is used
in every deployment target. The lock is *advisory* and process-wide: it guards
against other processes/threads in this application, which is exactly the
multi-user scenario. Within a single process the OS lock is complemented by a
per-path threading lock so concurrent threads in the same process are also
serialised (fcntl locks are per-process on POSIX and would otherwise not block
sibling threads). Lock files are named ``<abspath>.lock`` and are never deleted
so their filesystem identity stays stable across processes.

Imported by the task modules that rewrite shared artefacts
(``raw_report_to_template``, ``cr_hygiene_checks``, ``bpms_cr_hygiene_checks``,
``final_email_package``, ``niam_ticket_generation``), by
``dashboard.utils.dead_row_cleanup`` and by ``dashboard.apps`` (background
scheduling lock).
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Dict

if os.name == "nt":  # pragma: no cover - exercised on Windows only
    import msvcrt
else:  # pragma: no cover - exercised on POSIX only
    import fcntl


# Per-process registry of locks keyed by the resolved lock-file path, so two
# threads in the same worker cannot both hold the same advisory lock.
_PATH_LOCKS: Dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(lock_path: str) -> threading.Lock:
    """Return the process-wide non-reentrant ``Lock`` for *lock_path*.

    Creates the lock lazily under ``_PATH_LOCKS_GUARD``; entries are kept for
    the lifetime of the process so two threads never hold distinct ``Lock``
    objects for the same lock file.
    """
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[lock_path] = lock
        return lock


def _acquire_os_lock(handle, timeout: float, poll: float) -> None:
    """Try to take the OS-level exclusive lock until *timeout* elapses.

    Uses non-blocking ``msvcrt.locking`` (1 byte at the current position) on
    Windows and non-blocking ``fcntl.flock`` (``LOCK_EX | LOCK_NB``) elsewhere.
    Always makes at least one acquisition attempt, so ``timeout=0`` means
    "try once, never wait" (modulo lock attempt time). Uses ``time.monotonic``
    for the deadline and sleeps *poll* seconds between retries.

    Args:
        handle: Open, seekable binary/text file object with a valid fileno.
        timeout: Maximum seconds to wait (values < 0 treated as 0).
        poll: Sleep interval between failed attempts, in seconds.

    Raises:
        TimeoutError: If the lock cannot be acquired before the deadline.
    """
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        try:
            if os.name == "nt":  # pragma: no cover - Windows only
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out after {timeout}s waiting for file lock: {handle.name}"
                )
            time.sleep(poll)


def _release_os_lock(handle) -> None:
    """Release the OS-level lock on *handle*, ignoring ``OSError`` failures.

    On Windows seeks back to offset 0 before unlocking so the same 1-byte range
    is released. Never raises: best-effort cleanup must not mask an exception
    propagating out of a ``with file_lock(...)`` block.
    """
    try:
        if os.name == "nt":  # pragma: no cover - Windows only
            # Rewind to byte 0 so LK_UNLCK releases the locked byte range.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def file_lock(path, timeout: float = 300.0, poll: float = 0.1):
    """Hold an exclusive advisory lock associated with *path*.

    The lock file is ``<abspath(path)>.lock`` (created if needed, never
    unlinked). ``path`` itself does not have to exist. Serialises threads in
    this process via a per-path ``threading.Lock`` first, then serialises
    processes via the OS lock on ``<path>.lock``.

    Each stage gets up to *timeout* seconds independently (so worst-case wait
    is bounded by roughly ``2 * timeout``). The lock is not reentrant: the
    same thread must not enter ``file_lock`` twice for the same *path*.

    Args:
        path: Protected target file path (or lock base path).
        timeout: Maximum seconds to wait for each lock stage (>= 0 sensible).
        poll: Poll interval in seconds for the OS-level lock attempt loop.

    Yields:
        The absolute path string (``os.path.abspath``) of *path*.

    Raises:
        TimeoutError: If either the thread lock or the OS lock cannot be
            acquired within *timeout* seconds.
        OSError: If the lock directory or lock file cannot be created/opened.
    """
    resolved = os.path.abspath(str(path))
    lock_path = resolved + ".lock"
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    thread_lock = _thread_lock_for(lock_path)
    if not thread_lock.acquire(timeout=timeout):
        raise TimeoutError(
            f"Timed out after {timeout}s waiting for file lock: {lock_path}"
        )
    handle = None
    try:
        # Never unlink lock_path: another process may still hold its old inode.
        handle = open(lock_path, "a+")
        try:
            handle.seek(0)
            if handle.read(1) == "":
                # msvcrt.locking locks 1 byte from the current position; ensure byte 0 exists.
                handle.write("0")
                handle.flush()
        except OSError:
            pass
        _acquire_os_lock(handle, timeout=timeout, poll=poll)
        yield resolved
    finally:
        if handle is not None:
            _release_os_lock(handle)
            handle.close()
        thread_lock.release()
