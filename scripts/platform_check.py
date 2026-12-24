#!/usr/bin/env python3
"""Host platform readiness check for CR Process Automation (stdlib only).

Checks OS release/build, 64-bit architecture, Python >= 3.13, and informational
runtime prerequisites (psycopg2, sqlite3, Playwright + Chromium folder, DISPLAY).

Exit code: 0 when the host is SUPPORTED or SUPPORTED-WITH-NOTES, 1 when UNSUPPORTED.

Usage (from anywhere):
    python scripts/platform_check.py
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import platform
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECT_DIR = REPO_ROOT / "cr_process_automation"
BROWSERS_DIR = PROJECT_DIR / "pw-browsers"

MIN_PYTHON = (3, 13, 0)
MIN_WINDOWS_BUILD = 17763  # Windows 10 1809 / Windows Server 2019
MIN_MACOS_MAJOR = 11

SUPPORTED = "SUPPORTED"
UNSUPPORTED = "UNSUPPORTED"
SUPPORTED_WITH_NOTES = "SUPPORTED-WITH-NOTES"

KNOWN_LINUX_LTS = {
    "ubuntu": {"20.04", "22.04", "24.04"},
    "rhel": {"8", "9"},
    "rocky": {"8", "9"},
}


# ---------------------------------------------------------------------------
# Pure, unit-testable helpers


def parse_os_release(text: str | None) -> dict[str, str]:
    """Parse the contents of ``/etc/os-release`` into a dict of lowercase keys.

    Handles comments, blank lines, optional ``export `` prefixes, and single or
    double quoted values (with double-quote backslash escapes).
    """
    result: dict[str, str] = {}
    if not text:
        return result
    for raw_line in str(text).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip().lower()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            quote = value[0]
            value = value[1:-1]
            if quote == '"':
                for esc, repl in (('\\"', '"'), ("\\\\", "\\"), ("\\$", "$"), ("\\`", "`")):
                    value = value.replace(esc, repl)
        result[key] = value
    return result


def parse_windows_version(major, minor, build) -> dict:
    """Classify a Windows major/minor/build triple into a label and support flag."""
    try:
        major_i = int(major)
    except (TypeError, ValueError):
        major_i = 0
    try:
        minor_i = int(minor)
    except (TypeError, ValueError):
        minor_i = 0
    try:
        build_i = int(str(build).split(".")[0])
    except (TypeError, ValueError):
        build_i = 0

    if major_i < 10:
        legacy = {
            (6, 3): "Windows 8.1 / Server 2012 R2",
            (6, 2): "Windows 8 / Server 2012",
            (6, 1): "Windows 7 / Server 2008 R2",
            (6, 0): "Windows Vista / Server 2008",
        }
        label = legacy.get((major_i, minor_i), "Legacy Windows")
    elif build_i >= 26100:
        label = "Windows 11 24H2+ / Windows Server 2025"
    elif build_i >= 22000:
        label = "Windows 11"
    elif build_i == 20348:
        label = "Windows Server 2022"
    elif build_i == 17763:
        label = "Windows 10 1809 / Windows Server 2019"
    elif build_i >= MIN_WINDOWS_BUILD:
        label = "Windows 10 (post-1809) / Server"
    elif major_i >= 10:
        label = "Windows 10 (pre-1809) / Server (pre-2019)"
    else:
        label = "Windows (build unknown)"

    supported = major_i >= 10 and build_i >= MIN_WINDOWS_BUILD
    return {
        "major": major_i,
        "minor": minor_i,
        "build": build_i,
        "label": label,
        "name": f"{label} (build {build_i})",
        "supported": supported,
    }


def _normalize_os(os_name) -> str:
    name = str(os_name or "").strip().lower()
    if name in ("nt", "win32", "win", "windows"):
        return "windows"
    if name in ("darwin", "mac", "macos", "macosx"):
        return "darwin"
    if name in ("posix", "linux", "linux2"):
        return "linux"
    return name


def _version_tuple(value) -> tuple[int, ...]:
    """Extract a tuple of ints from a tuple/list, version object, or dotted string."""
    if value is None:
        return ()
    parts = None
    if hasattr(value, "major") and hasattr(value, "minor"):
        parts = [
            getattr(value, "major"),
            getattr(value, "minor"),
            getattr(value, "build", 0),
        ]
    elif isinstance(value, (tuple, list)):
        parts = list(value)
    elif isinstance(value, str):
        pieces = value.strip().lstrip("v").split(".")
        parts = []
        for piece in pieces:
            digits = ""
            for ch in piece:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            if not digits:
                break
            parts.append(digits)
    if parts is None:
        return ()
    out: list[int] = []
    for item in parts[:4]:
        try:
            out.append(int(str(item).split(".")[0]))
        except (TypeError, ValueError):
            break
    return tuple(out)


def _python_tuple(python_version) -> tuple[int, int, int]:
    vt = _version_tuple(python_version)
    padded = (vt + (0, 0, 0))[:3]
    return padded  # type: ignore[return-value]


def _build_number(build, version_info) -> int:
    if build is not None and str(build).strip() != "":
        try:
            return int(str(build).strip().split(".")[0])
        except (TypeError, ValueError):
            pass
    vt = _version_tuple(version_info)
    if len(vt) >= 3:
        return vt[2]
    return 0


def _evaluate_rules(os_name, version_info, build, python_version, is_64bit) -> tuple[list[str], list[str]]:
    """Return (errors, notes) for the hard/soft platform rules. Pure: no I/O."""
    errors: list[str] = []
    notes: list[str] = []

    if not is_64bit:
        errors.append("64-bit OS and 64-bit Python are required (32-bit is unsupported).")

    py = _python_tuple(python_version)
    if py < MIN_PYTHON:
        errors.append(
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ (64-bit) is required; "
            f"found {py[0]}.{py[1]}.{py[2]}."
        )

    kind = _normalize_os(os_name)
    if kind == "windows":
        vt = _version_tuple(version_info)
        major = vt[0] if len(vt) >= 1 else 0
        minor = vt[1] if len(vt) >= 2 else 0
        bnum = _build_number(build, version_info)
        win = parse_windows_version(major, minor, bnum)
        if not win["supported"]:
            errors.append(
                f"Windows 10 1809 / Windows Server 2019 (build {MIN_WINDOWS_BUILD}) "
                f"or newer is required; found {win['name']}."
            )
    elif kind == "darwin":
        vt = _version_tuple(version_info)
        mac_major = vt[0] if vt else 0
        notes.append(
            "macOS 11+ is supported on a best-effort basis; desktop automation "
            "(Outlook bridge, Windows browser path layout) targets Windows/Linux."
        )
        if mac_major and mac_major < MIN_MACOS_MAJOR:
            notes.append(
                f"macOS {mac_major} is older than macOS {MIN_MACOS_MAJOR}; upgrade to macOS 11+."
            )
    elif kind == "linux":
        # Kernel and glibc versions are intentionally NOT hard-failed.
        pass
    else:
        errors.append(
            f"Unsupported operating system {os_name!r}; expected Windows, Linux, or macOS."
        )

    return errors, notes


def is_supported_platform(os_name, version_info, build, python_version, is_64bit) -> bool:
    """Return True when the host meets hard platform requirements (64-bit, Python>=3.13, OS).

    Accepts ``sys.platform``/``os.name``/``platform.system()`` style ``os_name``
    (e.g. ``'win32'``, ``'nt'``, ``'Windows'``, ``'linux'``, ``'darwin'``).
    Linux kernel/glibc differences and macOS best-effort caveats never hard-fail.
    """
    errors, _notes = _evaluate_rules(os_name, version_info, build, python_version, is_64bit)
    return not errors


# ---------------------------------------------------------------------------
# Runtime host inspection (I/O isolated from the pure functions above)


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _linux_os_release() -> dict[str, str]:
    path = Path("/etc/os-release")
    try:
        if path.is_file():
            return parse_os_release(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass
    return {}


def _is_known_linux_lts(osr: dict[str, str]) -> bool:
    distro_id = osr.get("id", "").strip().lower()
    version_id = osr.get("version_id", "").strip()
    major_only = version_id.split(".")[0] if version_id else ""
    allowed = KNOWN_LINUX_LTS.get(distro_id)
    if not allowed:
        return False
    return version_id in allowed or major_only in allowed


def gather_host_info() -> dict:
    system = platform.system()
    sys_platform = sys.platform
    is_64bit = struct.calcsize("P") * 8 == 64
    arch = platform.machine() or "unknown"
    py_ver = tuple(sys.version_info[:3])

    build = None
    version_info = py_ver  # unused for non-Windows, replaced below
    os_label = f"{system} {platform.release()}".strip()

    if sys_platform == "win32" or os.name == "nt":
        wv = sys.getwindowsversion()
        build = wv.build
        version_info = (wv.major, wv.minor, wv.build)
        win = parse_windows_version(wv.major, wv.minor, wv.build)
        # sys.getwindowsversion().product_type: 1 = workstation, 2/3 = server.
        is_server = getattr(wv, "product_type", 1) != 1
        if is_server and wv.build in (17763, 20348, 26100):
            server_names = {
                17763: "Windows Server 2019",
                20348: "Windows Server 2022",
                26100: "Windows Server 2025",
            }
            win_label = f"{server_names[wv.build]} (build {wv.build})"
        elif not is_server and wv.build >= 22000:
            win_label = f"Windows 11 (build {wv.build})"
        else:
            win_label = win["name"]
        os_label = win_label
    elif sys_platform == "darwin":
        mac_ver = platform.mac_ver()
        version_info = mac_ver[0] if mac_ver and mac_ver[0] else platform.release()
        os_label = f"macOS {version_info} ({platform.machine()})"
    else:
        version_info = platform.release()
        osr = _linux_os_release()
        if osr:
            os_label = osr.get("pretty_name") or f"Linux {platform.release()}"
        build = platform.release()

    checks: list[dict[str, str]] = []
    hints: list[str] = []
    env_notes: list[str] = []

    has_psycopg2 = _module_available("psycopg2")
    checks.append({
        "name": "psycopg2 (PostgreSQL driver)",
        "status": "OK" if has_psycopg2 else "MISSING",
        "detail": "importable - PostgreSQL available" if has_psycopg2 else "not installed (required for DB_BACKEND=postgresql; SQLite works without it)",
    })
    if not has_psycopg2:
        hints.append("Install psycopg2-binary (included in requirements.txt) to use PostgreSQL.")

    try:
        sqlite3_mod = importlib.import_module("sqlite3")
        sqlite_ver = getattr(sqlite3_mod, "sqlite_version", "unknown")
        checks.append({
            "name": "sqlite3 (stdlib)",
            "status": "OK",
            "detail": f"stdlib available (SQLite {sqlite_ver})",
        })
    except ImportError:
        checks.append({
            "name": "sqlite3 (stdlib)",
            "status": "MISSING",
            "detail": "Python was built without sqlite3 - default SQLite database will not work",
        })
        hints.append("Rebuild/install Python with SQLite support (python3-dev / libsqlite3-dev on Linux).")

    has_playwright = _module_available("playwright")
    checks.append({
        "name": "playwright package",
        "status": "OK" if has_playwright else "MISSING",
        "detail": "installed" if has_playwright else "not importable in this Python environment",
    })
    if not has_playwright:
        hints.append("Install runtime dependencies: python -m pip install -r requirements.txt")

    chromium_dirs: list[str] = []
    try:
        if BROWSERS_DIR.is_dir():
            chromium_dirs = sorted(p.name for p in BROWSERS_DIR.glob("chromium-*") if p.is_dir())
    except OSError:
        chromium_dirs = []
    checks.append({
        "name": "pw-browsers/chromium-*",
        "status": "OK" if chromium_dirs else "MISSING",
        "detail": (
            f"found {', '.join(chromium_dirs)} in {BROWSERS_DIR}"
            if chromium_dirs
            else f"no chromium-* folder in {BROWSERS_DIR} (app import requires it)"
        ),
    })
    if not chromium_dirs:
        hints.append("Run 'python setup_browsers.py' to install Chromium into cr_process_automation/pw-browsers.")

    if sys_platform.startswith("linux"):
        display = os.environ.get("DISPLAY", "").strip()
        checks.append({
            "name": "DISPLAY (X11 for headed Chromium)",
            "status": "OK" if display else "NOT SET",
            "detail": f"DISPLAY={display}" if display else "DISPLAY is not set - headed Chromium needs Xvfb",
        })
        if not display:
            env_notes.append(
                "DISPLAY is not set: automation launches a headed browser. Install Xvfb "
                "('sudo apt-get install -y xvfb' on Ubuntu) and start via './start.sh' "
                "(wraps xvfb-run -a automatically) or 'xvfb-run -a python wsgi_app.py ...'."
            )
        osr = _linux_os_release()
        if osr and not _is_known_linux_lts(osr):
            env_notes.append(
                f"Distro {osr.get('pretty_name', osr.get('id', 'unknown'))} is outside the primary LTS matrix "
                "(Ubuntu 20.04/22.04/24.04, RHEL/Rocky 8/9); kernel/glibc not hard-failed, verify manually."
            )
        libc_name, libc_ver = platform.libc_ver()
        checks.append({
            "name": "kernel / glibc (informational)",
            "status": "INFO",
            "detail": f"kernel {platform.release()}, {libc_name or 'libc'} {libc_ver or 'unknown'}",
        })

    return {
        "os": os_label,
        "os_version_detail": platform.version(),
        "kernel_build": str(build) if build is not None else platform.release(),
        "architecture": f"{arch} ({'64-bit' if is_64bit else '32-bit'} Python)",
        "is_64bit": is_64bit,
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "sys_platform": sys_platform,
        "version_info": version_info,
        "build": build,
        "checks": checks,
        "hints": hints,
        "env_notes": env_notes,
    }


def main() -> int:
    host = gather_host_info()
    errors, rule_notes = _evaluate_rules(
        host["sys_platform"],
        host["version_info"],
        host["build"],
        sys.version_info[:3],
        host["is_64bit"],
    )
    notes = rule_notes + host["env_notes"]
    hints = host["hints"] + list(notes)

    if errors:
        verdict = UNSUPPORTED
    elif notes:
        verdict = SUPPORTED_WITH_NOTES
    else:
        verdict = SUPPORTED

    print("CR Process Automation - Platform Check")
    print("=" * 60)
    print(f"OS:             {host['os']}")
    print(f"OS version:     {host['os_version_detail']}")
    print(f"Kernel/Build:   {host['kernel_build']}")
    print(f"Architecture:   {host['architecture']}")
    print(f"Python:         {host['python_version']} ({host['python_executable']})")
    print()
    print("Informational checks:")
    for item in host["checks"]:
        print(f"  [{item['status']:<7}] {item['name']}: {item['detail']}")
    print()

    if errors:
        print("Blocking issues:")
        for err in errors:
            print(f"  - {err}")
        print()
    if notes:
        print("Notes:")
        for note in notes:
            print(f"  - {note}")
        print()
    if hints:
        print("Hints:")
        seen = set()
        for hint in hints:
            if hint not in seen:
                seen.add(hint)
                print(f"  - {hint}")
        print()

    print(f"Verdict: {verdict}")
    return 1 if verdict == UNSUPPORTED else 0


if __name__ == "__main__":
    raise SystemExit(main())
