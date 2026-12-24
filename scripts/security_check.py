#!/usr/bin/env python3
"""Cross-platform security checks for CR Process Automation.

Runs from the repository root (uses paths relative to this script's repo):
  1. Django deploy check (`manage.py check --deploy`) with production-like env.
  2. Dependency audit (`pip-audit -f json`), skipped gracefully when missing.
  3. Bandit SAST on `cr_process_automation/dashboard`, skipped when missing.
  4. Secret scan of git-tracked text files (matches are masked, never printed).

Exit code: 1 when any HIGH or CRITICAL finding exists, otherwise 0.

Examples:
    python scripts/security_check.py
    python scripts/security_check.py --skip-audit --skip-bandit
    python scripts/security_check.py --json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECT_DIR = REPO_ROOT / "cr_process_automation"

SEVERITY_ORDER = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")

STEP_LABELS = {
    "deploy_check": "Django deploy check",
    "dependency_audit": "Dependency audit",
    "bandit": "Bandit SAST",
    "secret_scan": "Secret scan",
}

BINARY_EXTENSIONS = {
    ".sqlite3", ".png", ".ico", ".jpg", ".pdf", ".xlsx",
    ".zip", ".pyc", ".woff", ".gif", ".webp",
}

EXCLUDE_LINE_SUBSTRINGS = (
    "forms.charfield",
    "forms.passwordinput",
    "models.charfield",
    "input type",
    "placeholder",
    "label",
    "help_text",
    "env.get",
    "getenv",
    "os.environ",
    "example",
    "dummy",
    "changeme",
    "your-",
)

SECRET_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")),
    ("aws_access_key_id", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github_token", re.compile(r"(?:ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})")),
    ("slack_token", re.compile(r"xox[abp]-[A-Za-z0-9-]{8,}")),
    ("discord_token", re.compile(r"\b[MN][A-Za-z0-9]{23}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27}\b")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("generic_credential", re.compile(r"(?i)(secret_key|api_key|access_token|password)\s*[:=]\s*['\"]([^'\"]{12,})['\"]")),
)

DJANGO_CHECK_LINE_RE = re.compile(r"^\s*(\S+):\s*\(([^)]+)\)\s*(.*)$")


# ---------------------------------------------------------------------------
# Generic helpers


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 600):
    run_env = dict(env) if env is not None else dict(os.environ)
    run_env.setdefault("PYTHONIOENCODING", "utf-8")
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=run_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _empty_counts() -> dict[str, int]:
    return {sev: 0 for sev in SEVERITY_ORDER}


def _counts_for(findings: list[dict]) -> dict[str, int]:
    counts = _empty_counts()
    for f in findings:
        sev = str(f.get("severity", "INFO")).upper()
        counts[sev] = counts.get(sev, 0) + 1
    return counts


def _make_step(status: str, findings: list[dict] | None = None, **extra) -> dict:
    findings = findings or []
    step = {
        "status": status,
        "counts": _counts_for(findings),
        "findings": findings,
    }
    step.update(extra)
    return step


def _extract_json(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for idx, ch in enumerate(text):
        if ch in ("{", "["):
            try:
                return json.loads(text[idx:])
            except json.JSONDecodeError:
                continue
    return None


def mask_secret(value: str) -> str:
    """Mask a secret so only its first four characters are ever shown."""
    if not value:
        return "..."
    return value[:4] + "..."


# ---------------------------------------------------------------------------
# a. Django deploy check


def parse_deploy_output(output: str) -> list[dict]:
    """Parse Django system check warnings/errors from stdout/stderr text."""
    findings: list[dict] = []
    section = "WARNING"
    current: dict | None = None

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        upper = stripped.upper()
        if upper in ("WARNINGS:", "ERRORS:", "CRITICALS:"):
            section = "WARNING" if upper == "WARNINGS:" else "ERROR"
            current = None
            continue
        if upper.startswith("SYSTEM CHECK IDENTIFIED"):
            current = None
            continue

        m = DJANGO_CHECK_LINE_RE.match(line)
        if m:
            location, code, message = m.group(1), m.group(2), m.group(3).strip()
            is_error = section == "ERROR" or bool(re.search(r"\.E\d+$", code)) or code.endswith(".E")
            severity = "HIGH" if is_error else "MEDIUM"
            current = {
                "id": code,
                "severity": severity,
                "django_level": "ERROR" if is_error else "WARNING",
                "location": location,
                "message": message,
                "hint": "",
            }
            findings.append(current)
            continue

        if current is not None and stripped:
            if stripped.upper().startswith("HINT:"):
                hint = stripped.split(":", 1)[1].strip()
                current["hint"] = f"{current['hint']} {hint}".strip()
            elif line.startswith((" ", "\t")):
                target = "hint" if current["hint"] else "message"
                current[target] = f"{current[target]} {stripped}".strip()
    return findings


def run_deploy_check(skip: bool) -> dict:
    if skip:
        return _make_step("SKIP", [], reason="skipped via --skip-deploy-check")

    env = dict(os.environ)
    env.update({
        "DJANGO_DEBUG": "False",
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(48),
        "DJANGO_ALLOWED_HOSTS": "example.com",
        "DJANGO_SECURE_COOKIES": "True",
        "DJANGO_HSTS_SECONDS": "31536000",
        "DJANGO_SSL_REDIRECT": "True",
    })
    env.setdefault("DB_BACKEND", "sqlite")

    try:
        proc = _run(
            [sys.executable, "manage.py", "check", "--deploy"],
            cwd=PROJECT_DIR,
            env=env,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _make_step(
            "FAIL",
            [{
                "id": "deploy.execution_error",
                "severity": "HIGH",
                "message": f"Could not run manage.py check --deploy: {exc}",
                "hint": "Run with the project virtualenv Python and install requirements.txt.",
            }],
        )

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    findings = parse_deploy_output(combined)
    extra_hint = ""
    if "pw-browsers" in combined or "chromium-" in combined:
        extra_hint = (
            "Chromium browser folder missing under cr_process_automation/pw-browsers; "
            "run 'python setup_browsers.py' (or create cr_process_automation/pw-browsers/chromium-1228)."
        )

    groups: dict[str, dict] = {}
    for f in findings:
        entry = groups.setdefault(f["id"], {
            "id": f["id"],
            "severity": f["severity"],
            "count": 0,
            "message": f["message"],
            "hint": f["hint"],
        })
        entry["count"] += 1
        if f["hint"] and f["hint"] not in entry["hint"]:
            entry["hint"] = f"{entry['hint']} {f['hint']}".strip()

    if extra_hint:
        for entry in groups.values():
            if "pw-browsers" not in entry["hint"]:
                entry["hint"] = f"{entry['hint']} {extra_hint}".strip()

    if not findings and proc.returncode != 0:
        tail = combined.strip()[-2000:] or f"exit code {proc.returncode}"
        hint = extra_hint or "See 'error' for the manage.py output tail."
        findings.append({
            "id": "deploy.runtime_error",
            "severity": "HIGH",
            "location": "manage.py",
            "message": f"Django deploy check failed to complete (exit code {proc.returncode}).",
            "hint": hint,
            "error": tail,
        })
        groups["deploy.runtime_error"] = {
            "id": "deploy.runtime_error",
            "severity": "HIGH",
            "count": 1,
            "message": findings[-1]["message"],
            "hint": hint,
        }

    counts = _counts_for(findings)
    if counts.get("HIGH", 0) or counts.get("CRITICAL", 0):
        status = "FAIL"
    elif findings:
        status = "WARN"
    else:
        status = "PASS"

    return _make_step(
        status,
        findings,
        groups=[groups[k] for k in sorted(groups)],
        returncode=proc.returncode,
        hint=extra_hint,
        output_tail=combined.strip()[-1500:],
    )


# ---------------------------------------------------------------------------
# b. Dependency audit (pip-audit)


def _extract_cvss(vuln: dict):
    for key in ("cvss_score", "cvss", "cvss_v3_score", "cvss3"):
        if key in vuln and vuln[key] is not None:
            val = vuln[key]
            if isinstance(val, dict):
                val = val.get("score")
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def run_dependency_audit(skip: bool) -> dict:
    if skip:
        return _make_step("SKIP", [], reason="skipped via --skip-audit")

    install_hint = "install with: uv pip install pip-audit (or: python -m pip install -r requirements-dev.txt)"
    if not _module_available("pip_audit"):
        return _make_step(
            "SKIP",
            [],
            reason="pip-audit is not installed in this Python environment",
            hint=f"{install_hint}",
        )

    try:
        proc = _run([sys.executable, "-m", "pip_audit", "-f", "json"], cwd=REPO_ROOT, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return _make_step("WARN", [], reason=f"pip-audit execution failed: {exc}", hint=install_hint)

    data = _extract_json(proc.stdout)
    if data is None:
        stderr = (proc.stderr or "").strip()
        if "No module named" in stderr or "ModuleNotFoundError" in stderr:
            return _make_step("SKIP", [], reason="pip-audit module could not be imported", hint=install_hint)
        return _make_step(
            "WARN",
            [],
            reason="pip-audit did not return parseable JSON (network/advisory DB issue?)",
            error=stderr[-1500:],
            hint=install_hint,
        )

    deps = data.get("dependencies", []) if isinstance(data, dict) else data
    if not isinstance(deps, list):
        deps = []

    findings: list[dict] = []
    for dep in deps:
        if not isinstance(dep, dict):
            continue
        pkg = dep.get("name", "unknown")
        ver = dep.get("version", "unknown")
        for vuln in dep.get("vulns") or []:
            if not isinstance(vuln, dict):
                continue
            vid = str(vuln.get("id") or "UNKNOWN")
            aliases = [str(a) for a in (vuln.get("aliases") or [])]
            fix_versions = [str(fv) for fv in (vuln.get("fix_versions") or [])]
            description = str(vuln.get("description") or "").strip()
            cvss = _extract_cvss(vuln)
            sev_field = str(vuln.get("severity") or "").strip().upper()

            # Severity-ish estimation: pip-audit's JSON often omits CVSS scores;
            # treat fix-available / CVSS-known issues as HIGH, explicit CRITICAL as CRITICAL.
            if sev_field == "CRITICAL":
                sev = "CRITICAL"
            elif cvss is not None or fix_versions or sev_field == "HIGH":
                sev = "HIGH"
            elif sev_field == "LOW":
                sev = "LOW"
            elif "critical" in " ".join(aliases).lower() or "critical" in description.lower():
                sev = "HIGH"
            else:
                sev = "MEDIUM"

            findings.append({
                "severity": sev,
                "id": vid,
                "package": pkg,
                "version": ver,
                "aliases": aliases,
                "fix_versions": fix_versions,
                "cvss": cvss,
                "description": description[:400],
            })

    counts = _counts_for(findings)
    if counts.get("HIGH", 0) or counts.get("CRITICAL", 0):
        status = "FAIL"
    elif findings:
        status = "WARN"
    else:
        status = "PASS"
    return _make_step(status, findings, audited_packages=len(deps))


# ---------------------------------------------------------------------------
# c. Bandit


def run_bandit(skip: bool) -> dict:
    if skip:
        return _make_step("SKIP", [], reason="skipped via --skip-bandit")

    install_hint = "install with: uv pip install bandit (or: python -m pip install -r requirements-dev.txt)"
    if not _module_available("bandit"):
        return _make_step(
            "SKIP",
            [],
            reason="bandit is not installed in this Python environment",
            hint=install_hint,
        )

    cmd = [
        sys.executable, "-m", "bandit",
        "-r", "cr_process_automation/dashboard",
        "-q", "-f", "json",
        "-x", "*/migrations/*,*/tests*.py,*/static/*",
    ]
    try:
        proc = _run(cmd, cwd=REPO_ROOT, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return _make_step("WARN", [], reason=f"bandit execution failed: {exc}", hint=install_hint)

    data = _extract_json(proc.stdout)
    if data is None or not isinstance(data, dict):
        stderr = (proc.stderr or "").strip()
        if "No module named" in stderr or "ModuleNotFoundError" in stderr:
            return _make_step("SKIP", [], reason="bandit module could not be imported", hint=install_hint)
        return _make_step(
            "WARN",
            [],
            reason="bandit did not return parseable JSON",
            error=stderr[-1500:],
            hint=install_hint,
        )

    results = data.get("results") or []
    findings: list[dict] = []
    low_count = 0
    for item in results:
        sev_raw = str(item.get("issue_severity") or "LOW").upper()
        if sev_raw == "LOW":
            low_count += 1
            continue
        if sev_raw not in ("CRITICAL", "HIGH", "MEDIUM"):
            sev_raw = "MEDIUM"
        test_id = str(item.get("test_id") or "B000")
        test_name = str(item.get("test_name") or "unknown")
        findings.append({
            "severity": sev_raw,
            "id": test_id,
            "test": test_name,
            "file": str(item.get("filename") or ""),
            "line": item.get("line_number"),
            "confidence": item.get("issue_confidence"),
            "message": str(item.get("issue_text") or ""),
        })

    counts = _counts_for(findings)
    if counts.get("HIGH", 0) or counts.get("CRITICAL", 0):
        status = "FAIL"
    elif findings:
        status = "WARN"
    else:
        status = "PASS"

    errors = data.get("errors") or []
    return _make_step(
        status,
        findings,
        low_count=low_count,
        bandit_errors=errors[:20],
        hint=(f"{low_count} LOW-severity issue(s) omitted from findings" if low_count else ""),
    )


# ---------------------------------------------------------------------------
# d. Secret scan


def scan_text_lines(rel_path: str, lines) -> list[dict]:
    """Scan lines of one file for secret patterns; never include raw secrets."""
    findings: list[dict] = []
    for lineno, line in enumerate(lines, start=1):
        line_lower = line.lower()
        if any(token in line_lower for token in EXCLUDE_LINE_SUBSTRINGS):
            continue
        for pattern_name, regex in SECRET_PATTERNS:
            for match in regex.finditer(line):
                secret_value = match.group(2) if pattern_name == "generic_credential" else match.group(0)
                masked = mask_secret(secret_value)
                findings.append({
                    "severity": "HIGH",
                    "id": pattern_name,
                    "pattern": pattern_name,
                    "file": rel_path,
                    "line": lineno,
                    "masked": masked,
                    "message": f"{pattern_name} in {rel_path}:{lineno} ({masked})",
                })
    return findings


def run_secret_scan() -> dict:
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _make_step("SKIP", [], reason=f"could not run git ls-files: {exc}")

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")[-500:]
        return _make_step("SKIP", [], reason=f"git ls-files exited {proc.returncode}: {err}")

    raw_paths = proc.stdout.decode("utf-8", errors="replace").split("\x00")
    scanned_files = 0
    skipped_files = 0
    findings: list[dict] = []

    for rel in raw_paths:
        rel = rel.strip()
        if not rel:
            continue
        if Path(rel).suffix.lower() in BINARY_EXTENSIONS:
            skipped_files += 1
            continue
        full_path = REPO_ROOT / Path(rel)
        try:
            data = full_path.read_bytes()
        except OSError:
            skipped_files += 1
            continue
        if b"\x00" in data[:8192]:
            skipped_files += 1
            continue
        text = data.decode("utf-8", errors="replace")
        scanned_files += 1
        findings.extend(scan_text_lines(rel.replace("\\", "/"), text.splitlines()))

    status = "FAIL" if findings else "PASS"
    return _make_step(
        status,
        findings,
        scanned_files=scanned_files,
        skipped_binary_files=skipped_files,
    )


# ---------------------------------------------------------------------------
# Reporting


def build_report(args: argparse.Namespace) -> dict:
    steps = {
        "deploy_check": run_deploy_check(args.skip_deploy_check),
        "dependency_audit": run_dependency_audit(args.skip_audit),
        "bandit": run_bandit(args.skip_bandit),
        "secret_scan": run_secret_scan(),
    }

    totals = _empty_counts()
    for step in steps.values():
        for sev, count in step["counts"].items():
            totals[sev] = totals.get(sev, 0) + count

    exit_code = 1 if (totals.get("HIGH", 0) or totals.get("CRITICAL", 0)) else 0
    return {
        "repo_root": str(REPO_ROOT),
        "python": sys.executable,
        "steps": steps,
        "severity_counts": totals,
        "exit_code": exit_code,
    }


def _print_human(report: dict) -> None:
    print("CR Process Automation - Security Check")
    print("=" * 78)

    headers = ("STEP", "STATUS", "FINDINGS")
    rows = []
    for key, label in STEP_LABELS.items():
        step = report["steps"][key]
        total_findings = sum(step["counts"].values())
        extra = ""
        if key == "bandit" and step.get("low_count"):
            extra = f" (+{step['low_count']} low)"
        rows.append((label, step["status"], f"{total_findings}{extra}"))

    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(3)
    ]
    sep = "-+-".join("-" * w for w in widths)
    print(f"{headers[0]:<{widths[0]}} | {headers[1]:<{widths[1]}} | {headers[2]:<{widths[2]}}")
    print(sep)
    for label, status, fcount in rows:
        print(f"{label:<{widths[0]}} | {status:<{widths[1]}} | {fcount:<{widths[2]}}")

    print()
    print("Step notes (SKIP hints / WARN context):")
    for key, label in STEP_LABELS.items():
        step = report["steps"][key]
        bits = []
        if step.get("reason"):
            bits.append(str(step["reason"]))
        if step.get("hint"):
            bits.append(str(step["hint"]))
        if step.get("error"):
            bits.append(f"error: {str(step['error'])[:300]}")
        if key == "secret_scan" and "scanned_files" in step:
            bits.append(f"scanned {step['scanned_files']} text file(s), skipped {step.get('skipped_binary_files', 0)} binary/unreadable")
        if bits:
            print(f"  - {label}: {' | '.join(bits)}")
        else:
            print(f"  - {label}: no notes")

    totals = report["severity_counts"]
    print()
    print("Findings by severity:")
    print("  " + "  ".join(f"{sev}={totals.get(sev, 0)}" for sev in SEVERITY_ORDER))
    print()

    # Grouped deploy check warnings/errors
    deploy = report["steps"]["deploy_check"]
    print(f"Django deploy check ({deploy['status']}):")
    if deploy["status"] == "SKIP":
        print("  (skipped)")
    elif deploy.get("groups"):
        for grp in deploy["groups"]:
            line = f"  [{grp['severity']}] {grp['id']} (x{grp['count']}): {grp['message']}"
            print(line)
            if grp.get("hint"):
                print(f"      Hint: {grp['hint']}")
    elif deploy["status"] == "PASS":
        print("  No warnings or errors from manage.py check --deploy.")
    print()

    audit = report["steps"]["dependency_audit"]
    if audit["findings"]:
        print(f"Dependency vulnerabilities ({len(audit['findings'])}):")
        for f in audit["findings"][:40]:
            fix = ", ".join(f.get("fix_versions") or []) or "no fix listed"
            print(f"  [{f['severity']}] {f['package']} {f['version']}: {f['id']} (fix: {fix}) aliases={','.join(f.get('aliases') or [])}")
        if len(audit["findings"]) > 40:
            print(f"  ... and {len(audit['findings']) - 40} more (use --json for the full list)")
        print()

    bandit = report["steps"]["bandit"]
    if bandit["findings"]:
        print(f"Bandit findings ({len(bandit['findings'])} MEDIUM/HIGH/CRITICAL):")
        for f in bandit["findings"][:30]:
            print(f"  [{f['severity']}] {f['file']}:{f['line']} {f['id']} ({f['test']}): {f['message']}")
        if len(bandit["findings"]) > 30:
            print(f"  ... and {len(bandit['findings']) - 30} more (use --json for the full list)")
        print()

    secret = report["steps"]["secret_scan"]
    if secret["findings"]:
        print(f"Potential hardcoded secrets ({len(secret['findings'])}; values masked):")
        for f in secret["findings"][:50]:
            print(f"  [{f['severity']}] {f['file']}:{f['line']} {f['pattern']} -> {f['masked']}")
        if len(secret["findings"]) > 50:
            print(f"  ... and {len(secret['findings']) - 50} more (use --json for the full list)")
        print()

    if report["exit_code"] == 0:
        print("RESULT: OK (exit 0 - no HIGH or CRITICAL findings)")
    else:
        print("RESULT: ACTION REQUIRED (exit 1 - HIGH or CRITICAL findings present)")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-audit", action="store_true", help="Skip the pip-audit dependency audit step.")
    parser.add_argument("--skip-bandit", action="store_true", help="Skip the Bandit static analysis step.")
    parser.add_argument("--skip-deploy-check", action="store_true", help="Skip 'manage.py check --deploy'.")
    parser.add_argument("--json", action="store_true", help="Print the raw report dictionary as JSON.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_report(args)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_human(report)
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
