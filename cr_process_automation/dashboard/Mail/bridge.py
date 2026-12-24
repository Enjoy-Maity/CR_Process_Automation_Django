"""Outlook client bridge downloads and status for the Mail pages.

The Outlook mail handling runs on the client PC: a browser extension relays
jobs to a native host (or the background helper on ``127.0.0.1:8765``), which
talks to Outlook over COM. These endpoints let the Mail ID Database page check
what is installed and offer the client-side files for download.
"""

from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.urls import reverse

from dashboard import access

HELPER_HEALTH_URL = "http://127.0.0.1:8765/health"


def _bridge_root() -> Path:
    """``outlook_bridge/`` lives next to the Django project directory."""
    return Path(settings.BASE_DIR).parent / "outlook_bridge"


def _collect_files(root: Path) -> list:
    if not root.exists():
        return []
    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )


def _zip_response(base: Path, subdir: str | None, filename: str) -> HttpResponse:
    root = base / subdir if subdir else base
    files = _collect_files(root)
    if not files:
        return JsonResponse(
            {"error": "The client bridge files are not available on this server."},
            status=404,
        )
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(base).as_posix())
    response = HttpResponse(buffer.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def client_bridge_downloads(request):
    """Available client bridge downloads plus the helper health URL (JSON)."""
    base = _bridge_root()
    return JsonResponse(
        {
            "extension": {
                "url": reverse("client_bridge_extension_zip"),
                "available": bool(_collect_files(base / "extension")),
            },
            "package": {
                "url": reverse("client_bridge_package_zip"),
                "available": bool(_collect_files(base)),
            },
            "helper_health_url": HELPER_HEALTH_URL,
            "loopback_only": True,
        }
    )


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def client_bridge_extension_zip(request):
    """The browser extension alone (load unpacked in Chrome/Edge)."""
    return _zip_response(_bridge_root(), "extension", "outlook-bridge-extension.zip")


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def client_bridge_package_zip(request):
    """Extension + native host + background helper + README/installer."""
    return _zip_response(_bridge_root(), None, "outlook-bridge-client.zip")
