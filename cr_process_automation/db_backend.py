"""Shared database-backend selection for the Django app and DB scripts.

Selection rules:
    DB_BACKEND=sqlite      -> use SQLite only; never call Docker.
    DB_BACKEND=postgresql  -> use PostgreSQL (Docker Compose locally); fail clearly
                              when the Docker Engine is not reachable.
    DB_BACKEND=auto        -> PostgreSQL when the Docker Engine is reachable,
                              otherwise SQLite.

``DJANGO_DB_BACKEND`` is accepted as an alias for ``DB_BACKEND``.
"""

from __future__ import annotations

import os
import shutil
import subprocess

SQLITE = "sqlite"
POSTGRESQL = "postgresql"
AUTO = "auto"

_BACKEND_ALIASES = {
    "sqlite": SQLITE,
    "sqlite3": SQLITE,
    "postgres": POSTGRESQL,
    "postgresql": POSTGRESQL,
    "pg": POSTGRESQL,
    "auto": AUTO,
}


def normalise_backend(value: str | None) -> str:
    """Return a canonical backend name, accepting common aliases."""
    raw = (value or "").strip().lower()
    if not raw:
        return AUTO
    try:
        return _BACKEND_ALIASES[raw]
    except KeyError as exc:
        allowed = ", ".join(sorted(_BACKEND_ALIASES))
        raise ValueError(
            f"Unsupported database backend {value!r}. Use one of: {allowed}."
        ) from exc


def configured_backend() -> str:
    """Read the requested backend from the environment."""
    return normalise_backend(
        os.getenv("DB_BACKEND") or os.getenv("DJANGO_DB_BACKEND")
    )


def find_compose_command() -> list[str]:
    """Return the available Compose command, or an empty list."""
    docker = shutil.which("docker")
    if docker:
        try:
            result = subprocess.run(
                [docker, "compose", "version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            return [docker, "compose"]

    legacy = shutil.which("docker-compose")
    if legacy:
        return [legacy]

    return []


def docker_engine_running(timeout: int = 5) -> bool:
    """Return True only when a Docker daemon is actually reachable."""
    docker = shutil.which("docker")
    if docker:
        try:
            result = subprocess.run(
                [docker, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0 and bool(result.stdout.strip())

    legacy = shutil.which("docker-compose")
    if legacy:
        try:
            result = subprocess.run(
                [legacy, "ps", "--quiet"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    return False


def resolve_backend(explicit: str | None = None, *, probe_docker: bool = True) -> str:
    """Resolve the backend actually used by the app and operational scripts."""
    backend = normalise_backend(explicit) if explicit is not None else configured_backend()
    if backend == AUTO:
        if probe_docker and docker_engine_running():
            return POSTGRESQL
        return SQLITE
    return backend


def backend_label(backend: str) -> str:
    """Return a short human-readable label for logs."""
    return "PostgreSQL" if normalise_backend(backend) == POSTGRESQL else "SQLite"
