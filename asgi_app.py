#!/usr/bin/env python3
"""Cross-platform ASGI launcher for CR Process Automation.

Serves the Django ASGI application (HTTP + WebSockets via Channels) on
Windows and Linux with a single command. The ASGI server is selected
automatically:

    * Daphne (the reference Channels server, installed with this project)
    * Uvicorn (fallback when Daphne is not importable)

Use this launcher instead of ``wsgi_app.py`` when live updates are needed
(team availability, mail queue). Plain HTTP works on both launchers, so
``wsgi_app.py`` remains the default for deployments without WebSockets.

Static files are served by WhiteNoise (see settings.py), so the app is
self-contained - an external reverse proxy (nginx) is optional. When nginx
is used we recommend binding to 127.0.0.1 (``--host 127.0.0.1``); otherwise
bind to 0.0.0.0 (the default) so clients on the network can connect.

Examples
--------
    python asgi_app.py                      # auto server, 0.0.0.0:9001
    python asgi_app.py --migrate --collectstatic
    python asgi_app.py --host 127.0.0.1 --port 9002   # behind nginx
    python asgi_app.py --server daphne                # force a server

Environment variables (used as defaults): ASGI_HOST, ASGI_PORT,
ASGI_SERVER, ASGI_RUN_MIGRATE, ASGI_RUN_COLLECTSTATIC, ASGI_LOG_LEVEL.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
PROJECT_DIR = REPO_ROOT / "cr_process_automation"

# Make the Django project importable no matter the current working directory.
for _path in (str(REPO_ROOT), str(PROJECT_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cr_process_automation.settings")

ASGI_APPLICATION = "cr_process_automation.asgi:application"


def _env_bool(name: str, default: str = "False") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _lan_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _print_banner(host: str, port: int, server: str) -> None:
    urls = []
    if host in ("0.0.0.0", "::", ""):
        urls.append(f"http://127.0.0.1:{port}/")
        lan = _lan_ip()
        if lan != "127.0.0.1":
            urls.append(f"http://{lan}:{port}/")
    else:
        urls.append(f"http://{host}:{port}/")

    print("=" * 68)
    print(f"  CR Process Automation  |  ASGI server: {server}")
    print(f"  Bind address: {host}:{port}")
    for url in urls:
        print(f"  Reachable at: {url}")
    print("  WebSockets: enabled (Channels)")
    print("=" * 68, flush=True)


def _prepare(migrate: bool, collectstatic: bool) -> None:
    """Run optional one-off management commands before serving."""
    import django

    django.setup()

    if migrate:
        from django.core.management import call_command

        print("[init] Applying database migrations (default)...", flush=True)
        call_command("migrate", interactive=False)
        # The replica is optional; never block startup on it.
        try:
            print("[init] Applying database migrations (replica)...", flush=True)
            call_command("migrate", database="replica", interactive=False)
        except Exception as exc:  # pragma: no cover - best effort
            print(f"[init] Skipped replica migration: {exc}", flush=True)

    if collectstatic:
        from django.core.management import call_command

        print("[init] Collecting static files...", flush=True)
        call_command("collectstatic", interactive=False, verbosity=0)


def _serve_daphne(host: str, port: int) -> None:
    # Daphne runs one Twisted reactor process with async handling: the same
    # single-process constraint as wsgi_app.py applies (RUN_REGISTRY is
    # process-local), and it satisfies it by design.
    from daphne.cli import CommandLineInterface

    CommandLineInterface().run(
        ["-b", host, "-p", str(port), ASGI_APPLICATION]
    )


def _serve_uvicorn(host: str, port: int) -> None:
    import uvicorn

    uvicorn.run(
        ASGI_APPLICATION,
        host=host,
        port=port,
        log_level=os.getenv("ASGI_LOG_LEVEL", "info").lower(),
    )


def _select_server(requested: str) -> str:
    requested = (requested or "auto").strip().lower()
    if requested in ("daphne", "uvicorn"):
        _ensure_server_available(requested)
        return requested
    try:
        import daphne  # noqa: F401

        return "daphne"
    except ImportError:
        pass
    try:
        import uvicorn  # noqa: F401

        return "uvicorn"
    except ImportError:
        raise SystemExit(
            "No ASGI server available. Install one with:\n"
            "    uv pip install daphne        (or: uv pip install uvicorn)"
        )


def _ensure_server_available(server: str) -> None:
    try:
        __import__(server)
    except ImportError:
        raise SystemExit(
            f"ASGI server '{server}' is not installed. Install it with:\n"
            f"    uv pip install {server}"
        )


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cross-platform ASGI launcher for CR Process Automation.",
    )
    parser.add_argument("--host", default=os.getenv("ASGI_HOST", "0.0.0.0"),
                        help="Interface to bind (default: 0.0.0.0, or ASGI_HOST).")
    parser.add_argument("--port", type=int, default=_env_int("ASGI_PORT", 9001),
                        help="Port to bind (default: 9001, or ASGI_PORT).")
    parser.add_argument("--server", default=os.getenv("ASGI_SERVER", "auto"),
                        choices=["auto", "daphne", "uvicorn"],
                        help="ASGI server to use (default: auto - daphne, then uvicorn).")
    parser.add_argument("--migrate", action="store_true",
                        default=_env_bool("ASGI_RUN_MIGRATE"),
                        help="Run 'manage.py migrate' before serving.")
    parser.add_argument("--collectstatic", action="store_true",
                        default=_env_bool("ASGI_RUN_COLLECTSTATIC"),
                        help="Run 'manage.py collectstatic' before serving.")
    parser.add_argument("--no-collectstatic", dest="collectstatic", action="store_false",
                        help="Do not collect static files before serving.")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)

    _prepare(migrate=args.migrate, collectstatic=args.collectstatic)

    server = _select_server(args.server)
    _print_banner(args.host, args.port, server)

    try:
        if server == "uvicorn":
            _serve_uvicorn(args.host, args.port)
        else:
            _serve_daphne(args.host, args.port)
    except KeyboardInterrupt:
        print("\n[shutdown] Server stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
