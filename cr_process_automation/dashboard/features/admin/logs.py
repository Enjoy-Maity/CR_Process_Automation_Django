"""Admin-only log file listing, tail viewing and download endpoints.

``settings.LOGS_DIR`` is read lazily inside functions so tests can override it
and importing this module never touches the filesystem.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, JsonResponse
from django.views.decorators.http import require_GET

from dashboard import access

DEFAULT_TAIL_LINES = 500
MAX_TAIL_LINES = 2000
USER_LOGS_SUBDIR = "user_logs"


def _logs_root() -> Path:
    return Path(settings.LOGS_DIR).resolve()


def _contained_file(relative_path: str) -> Path:
    """Resolve *relative_path* under LOGS_DIR, rejecting escapes and abs paths."""
    raw = str(relative_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Log file path is required.")

    posix_form = raw.replace("\\", "/")
    if (
        raw.startswith(("/", "\\"))
        or PureWindowsPath(raw).drive
        or Path(raw).is_absolute()
        or ".." in posix_form.split("/")
    ):
        raise ValueError("Invalid log file path.")

    root = _logs_root()
    candidate = (root / Path(posix_form)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise ValueError("Invalid log file path.") from None

    if not candidate.is_file():
        raise FileNotFoundError("Log file not found.")
    return candidate


def _entry_for(candidate: Path, root: Path) -> dict | None:
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
        if not resolved.is_file():
            return None
        stat = candidate.stat()
    except (OSError, ValueError):
        return None

    rel_path = candidate.relative_to(root).as_posix()
    category = "user" if rel_path.startswith(f"{USER_LOGS_SUBDIR}/") else "app"
    return {
        "path": rel_path,
        "name": candidate.name,
        "category": category,
        "size": stat.st_size,
        "modified": datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        ).isoformat(),
    }


def list_log_files() -> list[dict]:
    """List ``*.log*`` files in LOGS_DIR and LOGS_DIR/user_logs, sorted."""
    root = _logs_root()
    if not root.is_dir():
        return []

    entries = []
    for directory in (root, root / USER_LOGS_SUBDIR):
        try:
            if not directory.is_dir():
                continue
            candidates = sorted(directory.glob("*.log*"))
        except OSError:
            continue
        for candidate in candidates:
            entry = _entry_for(candidate, root)
            if entry is not None:
                entries.append(entry)

    entries.sort(key=lambda item: (item["category"], item["path"]))
    return entries


def read_log_file(relative_path: str, max_lines: int = DEFAULT_TAIL_LINES) -> list[str]:
    """Return the last *max_lines* lines of a log file, oldest first."""
    path = _contained_file(relative_path)
    try:
        limit = int(max_lines)
    except (TypeError, ValueError):
        limit = DEFAULT_TAIL_LINES
    limit = min(max(limit, 1), MAX_TAIL_LINES)
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return [line.rstrip("\r\n") for line in deque(handle, maxlen=limit)]


def download_log_file(relative_path: str) -> FileResponse:
    """Stream a log file as a plain-text attachment download."""
    path = _contained_file(relative_path)
    handle = open(path, "rb")
    try:
        return FileResponse(
            handle,
            as_attachment=True,
            filename=path.name,
            content_type="text/plain",
        )
    except Exception:
        handle.close()
        raise


def _staff_denied() -> JsonResponse:
    return JsonResponse(
        {"ok": False, "message": "Staff access required."}, status=403
    )


def _requested_path(request) -> str:
    return (
        request.GET.get("path") or request.GET.get("file") or ""
    ).strip()


@require_GET
@login_required(login_url="login")
@access.module_access_json("admin_dashboard")
def admin_log_files(request):
    """List available application and per-user log files."""
    if not request.user.is_staff:
        return _staff_denied()
    try:
        files = list_log_files()
    except OSError as exc:
        return JsonResponse(
            {"ok": False, "message": f"Could not list log files: {exc}"},
            status=400,
        )
    return JsonResponse({"ok": True, "files": files})


@require_GET
@login_required(login_url="login")
@access.module_access_json("admin_dashboard")
def admin_log_view(request):
    """Return the tail of a single log file as JSON lines."""
    if not request.user.is_staff:
        return _staff_denied()

    relative_path = _requested_path(request)
    if not relative_path:
        return JsonResponse(
            {"ok": False, "message": "Select a log file first."}, status=400
        )

    raw_max_lines = request.GET.get(
        "max_lines", request.GET.get("limit", DEFAULT_TAIL_LINES)
    )
    try:
        max_lines = int(raw_max_lines)
    except (TypeError, ValueError):
        return JsonResponse(
            {"ok": False, "message": "max_lines must be an integer."}, status=400
        )
    if max_lines < 1:
        return JsonResponse(
            {"ok": False, "message": "max_lines must be at least 1."}, status=400
        )
    max_lines = min(max_lines, MAX_TAIL_LINES)

    try:
        lines = read_log_file(relative_path, max_lines=max_lines)
    except ValueError as exc:
        return JsonResponse(
            {"ok": False, "message": str(exc) or "Invalid log file path."},
            status=400,
        )
    except FileNotFoundError:
        return JsonResponse(
            {"ok": False, "message": "Log file not found."}, status=404
        )
    except OSError as exc:
        return JsonResponse(
            {"ok": False, "message": f"Could not read log file: {exc}"},
            status=400,
        )

    return JsonResponse({
        "ok": True,
        "path": relative_path,
        "name": PurePosixPath(relative_path.replace("\\", "/")).name,
        "lines": lines,
    })


@require_GET
@login_required(login_url="login")
@access.module_access_json("admin_dashboard")
def admin_log_download(request):
    """Download a full log file as a plain-text attachment."""
    if not request.user.is_staff:
        return _staff_denied()

    relative_path = _requested_path(request)
    if not relative_path:
        return JsonResponse(
            {"ok": False, "message": "Select a log file first."}, status=400
        )

    try:
        return download_log_file(relative_path)
    except ValueError as exc:
        return JsonResponse(
            {"ok": False, "message": str(exc) or "Invalid log file path."},
            status=400,
        )
    except FileNotFoundError:
        return JsonResponse(
            {"ok": False, "message": "Log file not found."}, status=404
        )
    except OSError as exc:
        return JsonResponse(
            {"ok": False, "message": f"Could not read log file: {exc}"},
            status=400,
        )
