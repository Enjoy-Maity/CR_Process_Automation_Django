"""Canonical log line format shared by Django and the task runtime.

Every line reads::

    [30-Dec-2026, 11:27:00 AM] - [user] - [Admin] - [Task name] - [INFO]:- message

The timestamp is the local system time. User/role/task come from the log
record's extra attributes when present, otherwise from context variables set by
``LogContextMiddleware`` (requests) or by the task runtime.

``ContextVar`` values follow the current execution context (per thread in
synchronous code, per task in ``asyncio``). ``set_log_context`` returns reset
tokens so nested callers restore the previous values rather than blindly
clearing an outer context.

Imported via the ``LOGGING`` formatter path in ``cr_process_automation.settings``
(``BridgeFormatter``), imported by ``dashboard.middleware.LogContextMiddleware``
(context set/reset) and ``dashboard.views`` (``format_log_line``), and tested in
``Tests.dashboard.test_log_format`` and ``test_ta_exports``.
"""

from __future__ import annotations

import contextvars
import logging
from datetime import datetime

LOG_USER = contextvars.ContextVar("log_user", default="-")
LOG_ROLE = contextvars.ContextVar("log_role", default="-")
LOG_TASK = contextvars.ContextVar("log_task", default="-")

TIMESTAMP_FORMAT = "%d-%b-%Y, %I:%M:%S %p"


def set_log_context(user="-", role="-", task="-"):
    """Set the current context's log fields and return reset tokens.

    Falsy *user*, *role* or *task* values are stored as ``"-"`` (so the token
    still restores the previous value, not ``"-"``). Pass the returned tuple
    unchanged to ``clear_log_context`` in a ``finally`` block.

    Args:
        user: Username or ``"-"`` default when falsy.
        role: Role label or ``"-"`` default when falsy.
        task: Task name or ``"-"`` default when falsy.

    Returns:
        Tuple ``(user_token, role_token, task_token)`` of ``ContextVar`` tokens.
    """
    return (
        LOG_USER.set(str(user) if user else "-"),
        LOG_ROLE.set(str(role) if role else "-"),
        LOG_TASK.set(str(task) if task else "-"),
    )


def clear_log_context(tokens) -> None:
    """Restore context variables using tokens from ``set_log_context``.

    Zips ``tokens`` with ``(LOG_USER, LOG_ROLE, LOG_TASK)`` and resets each;
    ``None`` or short tuples reset only the provided entries. ``ValueError``
    and ``LookupError`` (already-used tokens or tokens from another context)
    are swallowed so cleanup in ``finally`` blocks never masks the response.

    Args:
        tokens: Token tuple returned by ``set_log_context``, or ``None``.
    """
    for variable, token in zip((LOG_USER, LOG_ROLE, LOG_TASK), tokens or ()):
        try:
            variable.reset(token)
        except (ValueError, LookupError):
            pass


def format_log_line(timestamp, user, role, task, level, message) -> str:
    """Format one canonical log line without trailing newline or traceback.

    Layout::

        [<stamp>] - [<user>] - [<role>] - [<task>] - [<LEVEL>]:- <message>

    ``timestamp`` is formatted with ``TIMESTAMP_FORMAT`` when it is a
    ``datetime`` (local time, e.g. ``30-Dec-2026, 11:27:00 AM``) and otherwise
    converted with ``str``. Falsy ``user``, ``role`` and ``task`` become
    ``"-"``; ``level`` is stringified and uppercased.

    Args:
        timestamp: ``datetime`` or preformatted timestamp value.
        user: Username field (falsy -> ``"-"``).
        role: Role field (falsy -> ``"-"``).
        task: Task field (falsy -> ``"-"``).
        level: Log level name (uppercased).
        message: Message text (interpolated into the line via ``str``).

    Returns:
        Formatted log line string (may contain embedded newlines if
        ``message`` has them).
    """
    stamp = (
        timestamp.strftime(TIMESTAMP_FORMAT)
        if isinstance(timestamp, datetime)
        else str(timestamp)
    )
    return (
        f"[{stamp}] - [{user or '-'}] - [{role or '-'}] - [{task or '-'}] - "
        f"[{str(level).upper()}]:- {message}"
    )


class BridgeFormatter(logging.Formatter):
    """Render records in the project-wide log format (local time).

    Configured in ``settings.LOGGING`` via ``()``. Field precedence per
    record is: truthy ``extra`` attribute (``record.user``, ``record.role``,
    ``record.task``), else the matching ``ContextVar`` value, else ``"-"``.
    When ``record.exc_info`` or ``record.exc_text`` is present, the formatted
    exception text is appended on a new line after the canonical line.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Render *record* as a canonical line plus any exception traceback.

        Converts ``record.created`` with ``datetime.fromtimestamp`` (local
        time), merges ``extra`` attributes with context variables, formats the
        message via ``record.getMessage()`` (args applied), and appends
        ``exc_text`` (computing and caching it on ``record`` like the stdlib
        ``Formatter`` when ``exc_info`` is set).

        Args:
            record: Log record to format.

        Returns:
            Formatted string without a trailing newline.
        """
        line = format_log_line(
            datetime.fromtimestamp(record.created),
            getattr(record, "user", None) or LOG_USER.get(),
            getattr(record, "role", None) or LOG_ROLE.get(),
            getattr(record, "task", None) or LOG_TASK.get(),
            record.levelname,
            record.getMessage(),
        )
        if record.exc_info:
            if not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            line = f"{line}\n{record.exc_text}"
        return line
