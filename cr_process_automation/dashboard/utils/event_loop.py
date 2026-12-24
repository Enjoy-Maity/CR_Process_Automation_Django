"""Windows asyncio policy guard for the Playwright task threads.

Playwright's sync API creates its own event loop inside the worker thread
(``asyncio.new_event_loop()`` -> the *current policy*). On Windows only the
Proactor loop implements subprocess creation, which Playwright needs to spawn
its driver process. Importing daphne (the ASGI server) switches the global
policy to ``WindowsSelectorEventLoopPolicy``, so every Playwright task thread
started afterwards would fail with ``NotImplementedError`` in
``asyncio.create_subprocess_exec``.

Twisted's reactor loop is created once at daphne startup, so it keeps working
after the policy is switched back: the policy is only consulted when a *new*
loop is created. Task threads therefore reset it to the Proactor policy before
running automation.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import warnings

_POLICY_LOCK = threading.Lock()


def ensure_windows_proactor_event_loop_policy() -> bool:
    """Reset the Windows asyncio policy to the Proactor loop if needed.

    Returns ``True`` when the policy was changed, ``False`` when nothing had
    to be done (non-Windows host or already Proactor).
    """
    if sys.platform != "win32":
        return False
    with _POLICY_LOCK:
        try:
            policy = asyncio.get_event_loop_policy()
        except Exception:  # pragma: no cover - defensive; policy API is stdlib
            return False
        if isinstance(policy, asyncio.WindowsProactorEventLoopPolicy):
            return False
        # The policy API is deprecated in Python 3.14 (removal in 3.16); until
        # then it is the only way to change the loop type created by libraries.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        return True
