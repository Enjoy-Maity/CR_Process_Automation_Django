#!/usr/bin/env python3
"""PostgreSQL-on-Hyper-V setup helper for the Windows app host.

This walks the VM roadmap: it checks the host, prepares the Hyper-V network,
creates the Linux VM, renders the PostgreSQL configuration for the guest,
prints the Django settings, and can dump ``sync_data.json`` or run migrations
through the app's own virtualenv.

Mutating actions (network, vm, migrate, sync) only print their commands unless
``--execute`` is passed. Read-only actions (check, db-config, env, roadmap,
backup-plan) always run/render immediately.

Examples::

    python scripts/postgres_vm_setup.py check
    python scripts/postgres_vm_setup.py network
    python scripts/postgres_vm_setup.py network --execute
    python scripts/postgres_vm_setup.py vm --iso D:\\ISO\\ubuntu-24.04.iso
    python scripts/postgres_vm_setup.py db-config --output vm-setup.sh
    python scripts/postgres_vm_setup.py env
    python scripts/postgres_vm_setup.py migrate --execute
    python scripts/postgres_vm_setup.py sync --execute
    python scripts/postgres_vm_setup.py roadmap
"""

from __future__ import annotations

import argparse
import ctypes
import os
import platform
import subprocess
import sys
import textwrap
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
APPS_DIR = REPO_ROOT / "cr_process_automation"
MANAGE_PY = APPS_DIR / "manage.py"

DEFAULTS = {
    "switch_name": "PG-Internal",
    "nat_name": "PG-NAT",
    "host_ip": "172.20.0.1",
    "prefix_length": 24,
    "vm_ip": "172.20.0.10",
    "vm_name": "PG-VM",
    "vm_root": r"D:\VMs\PG-VM",
    "vcpus": 4,
    "memory_gb": 8,
    "disk_gb": 120,
    "pg_version": "16",
    "db_name": "master_db",
    "db_user": "cr_app",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_windows() -> bool:
    return platform.system() == "Windows"


def _is_admin() -> bool:
    if not _is_windows():
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _require_windows() -> None:
    if not _is_windows():
        sys.exit("This command drives Hyper-V and must run on the Windows host.")


def _require_admin(args) -> None:
    if args.execute and not _is_admin():
        sys.exit("--execute needs an elevated (Run as administrator) shell.")


def _powershell(script: str, *, execute: bool) -> str:
    """Print a PowerShell block and optionally run it."""
    script = textwrap.dedent(script).strip()
    print("\n--- PowerShell " + ("(execute)" if execute else "(dry run)") + " ---")
    print(script)
    if not execute:
        return ""
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
    )
    if result.stdout.strip():
        print(result.stdout.rstrip())
    if result.returncode != 0:
        print(result.stderr.rstrip(), file=sys.stderr)
        sys.exit(f"PowerShell failed with exit code {result.returncode}.")
    return result.stdout


def _read_powershell(script: str) -> str:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
    )
    return (result.stdout or result.stderr).strip()


def _write_or_print(text: str, output: str | None, title: str) -> None:
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"{title} written to {path}")
    else:
        print(f"\n--- {title} ---")
        print(text)


def _common_args() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--switch-name", default=DEFAULTS["switch_name"])
    parser.add_argument("--nat-name", default=DEFAULTS["nat_name"])
    parser.add_argument("--host-ip", default=DEFAULTS["host_ip"])
    parser.add_argument("--prefix-length", type=int, default=DEFAULTS["prefix_length"])
    parser.add_argument("--vm-ip", default=DEFAULTS["vm_ip"])
    parser.add_argument("--vm-name", default=DEFAULTS["vm_name"])
    parser.add_argument("--vm-root", default=DEFAULTS["vm_root"])
    parser.add_argument("--vcpus", type=int, default=DEFAULTS["vcpus"])
    parser.add_argument("--memory-gb", type=int, default=DEFAULTS["memory_gb"])
    parser.add_argument("--disk-gb", type=int, default=DEFAULTS["disk_gb"])
    parser.add_argument("--pg-version", default=DEFAULTS["pg_version"])
    parser.add_argument("--db-name", default=DEFAULTS["db_name"])
    parser.add_argument("--db-user", default=DEFAULTS["db_user"])
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Run the commands instead of only printing them.",
    )
    return parser


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------
def cmd_check(args) -> None:
    print("Host")
    print(f"  platform     : {platform.platform()}")
    print(f"  python       : {platform.python_version()}")
    if not _is_windows():
        print("  note         : not Windows - Hyper-V commands will not run here.")
        return

    print(f"  administrator: {'yes' if _is_admin() else 'no'}")
    hardware = _read_powershell(
        "$cs = Get-CimInstance Win32_ComputerSystem; "
        "'cpus=' + $cs.NumberOfLogicalProcessors + ' "
        "ram_gb=' + [math]::Round($cs.TotalPhysicalMemory/1GB,1)"
    )
    print(f"  hardware     : {hardware}")
    hyperv = _read_powershell(
        "if (Get-Command Get-WindowsFeature -ErrorAction SilentlyContinue) { "
        "(Get-WindowsFeature Hyper-V).InstallState } "
        "else { 'n/a (Windows client or RSAT not installed)' }"
    )
    print(f"  hyper-v role : {hyperv}")
    virtualisation = _read_powershell(
        "$info = Get-ComputerInfo -Property HyperVRequirement*; "
        "$info.PSObject.Properties | Where-Object Name -like 'HyperVRequirement*' "
        "| ForEach-Object { $_.Name + '=' + $_.Value }"
    )
    for line in virtualisation.splitlines():
        if line.strip():
            print(f"  {line.strip()}")

    try:
        volumes = _read_powershell(
            "Get-Volume | Where-Object DriveLetter | ForEach-Object { "
            "'{0}: free {1:N1} GB of {2:N1} GB' -f $_.DriveLetter, "
            "($_.SizeRemaining/1GB), ($_.Size/1GB) }"
        )
        for line in volumes.splitlines():
            print(f"  volume       : {line.strip()}")
    except Exception:
        pass

    print("\nNext: enable Hyper-V if needed, then run 'network --execute'.")


# ---------------------------------------------------------------------------
# network
# ---------------------------------------------------------------------------
def cmd_network(args) -> None:
    _require_windows()
    _require_admin(args)
    host_prefix = f"{args.host_ip}/{args.prefix_length}"
    script = f"""
        if (-not (Get-VMSwitch -Name '{args.switch_name}' -ErrorAction SilentlyContinue)) {{
            New-VMSwitch -Name '{args.switch_name}' -SwitchType Internal
        }}
        $if = Get-NetAdapter -Name 'vEthernet ({args.switch_name})'
        if (-not (Get-NetIPAddress -IPAddress {args.host_ip} -ErrorAction SilentlyContinue)) {{
            New-NetIPAddress -IPAddress {args.host_ip} -PrefixLength {args.prefix_length} -InterfaceIndex $if.ifIndex
        }}
        if (-not (Get-NetNat -Name '{args.nat_name}' -ErrorAction SilentlyContinue)) {{
            New-NetNat -Name '{args.nat_name}' -InternalIPInterfaceAddressPrefix '{args.host_ip.rsplit('.', 1)[0]}.0/{args.prefix_length}'
        }}
        Get-VMSwitch -Name '{args.switch_name}' | Format-List Name, SwitchType
        Get-NetNat -Name '{args.nat_name}' | Format-List Name, InternalIPInterfaceAddressPrefix
    """
    _powershell(script, execute=args.execute)
    print(f"\nHost gateway {host_prefix}; VM should use {args.vm_ip}.")


# ---------------------------------------------------------------------------
# vm
# ---------------------------------------------------------------------------
def cmd_vm(args) -> None:
    _require_windows()
    _require_admin(args)
    vhd = Path(args.vm_root) / f"{args.vm_name}.vhdx"
    iso_block = ""
    if args.iso:
        iso_block = f"""
        Add-VMDvdDrive -VMName '{args.vm_name}' -Path '{args.iso}'
        Set-VMFirmware -VMName '{args.vm_name}' -EnableSecureBoot On `
            -SecureBootTemplate MicrosoftUEFICertificateAuthority
        """
    script = f"""
        if (-not (Get-VM -Name '{args.vm_name}' -ErrorAction SilentlyContinue)) {{
            New-Item -ItemType Directory -Force -Path '{args.vm_root}' | Out-Null
            New-VM -Name '{args.vm_name}' -MemoryStartupBytes {args.memory_gb}GB -Generation 2 `
                -NewVHDPath '{vhd}' -NewVHDSizeBytes {args.disk_gb}GB `
                -SwitchName '{args.switch_name}'
        }}
        Set-VMProcessor -VMName '{args.vm_name}' -Count {args.vcpus}
        Set-VM -VMName '{args.vm_name}' -MemoryStartupBytes {args.memory_gb}GB `
            -AutomaticStartAction Start -AutomaticStopAction ShutDown
        {iso_block}
        Get-VM -Name '{args.vm_name}' | Format-List Name, State, ProcessorCount, MemoryStartup
    """
    _powershell(script, execute=args.execute)
    print(
        "\nThen: start the VM, install Ubuntu Server LTS, give it "
        f"{args.vm_ip}/{args.prefix_length} with gateway {args.host_ip}, "
        "and run 'db-config' for the guest-side PostgreSQL steps."
    )


# ---------------------------------------------------------------------------
# db-config
# ---------------------------------------------------------------------------
def cmd_db_config(args) -> None:
    pg = args.pg_version
    script = f"""\
    #!/usr/bin/env bash
    # Run inside the Ubuntu VM as a sudo-capable user.
    set -euo pipefail

    HOST_IP="{args.host_ip}"
    VM_IP="{args.vm_ip}"
    PG_VERSION="{pg}"
    DB_NAME="{args.db_name}"
    DB_USER="{args.db_user}"
    IFACE="${{IFACE:-eth0}}"   # check with: ip -br a

    # 1) Static address on the Hyper-V internal switch.
    sudo tee /etc/netplan/01-pg.yaml >/dev/null <<NETPLAN
    network:
      version: 2
      ethernets:
        $IFACE:
          addresses: [$VM_IP/{args.prefix_length}]
          routes:
            - to: default
              via: $HOST_IP
          nameservers:
            addresses: [8.8.8.8]
    NETPLAN
    sudo netplan apply

    # 2) PostgreSQL.
    sudo apt update
    sudo apt install -y postgresql postgresql-contrib ufw

    # The application role password comes from the environment, never the file.
    : "${{PG_APP_PASSWORD:?export PG_APP_PASSWORD before running this script}}"
    sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL
    CREATE ROLE $DB_USER LOGIN PASSWORD '${{PG_APP_PASSWORD}}';
    CREATE DATABASE $DB_NAME OWNER $DB_USER;
    SQL

    # 3) Listen only on the VM address; accept the Windows host only.
    PG_CONF="/etc/postgresql/$PG_VERSION/main/postgresql.conf"
    PG_HBA="/etc/postgresql/$PG_VERSION/main/pg_hba.conf"
    sudo sed -i "s/^#\\?listen_addresses.*/listen_addresses = '$VM_IP'/" "$PG_CONF"
    echo "host $DB_NAME $DB_USER $HOST_IP/32 scram-sha-256" | sudo tee -a "$PG_HBA" >/dev/null
    sudo systemctl enable --now postgresql
    sudo systemctl restart postgresql

    # 4) Firewall: the database is reachable from the app host only.
    sudo ufw allow from $HOST_IP to any port 5432 proto tcp
    sudo ufw --force enable

    echo "PostgreSQL ready on $VM_IP:5432 ($DB_NAME as $DB_USER)."
    """
    script = textwrap.dedent(script)
    _write_or_print(script, args.output, "VM PostgreSQL setup script")


# ---------------------------------------------------------------------------
# env
# ---------------------------------------------------------------------------
def cmd_env(args) -> None:
    block = textwrap.dedent(f"""\
    # Django app host: cr_process_automation/dashboard/.env
    DB_BACKEND=postgresql
    DB_NAME={args.db_name}
    DB_USER={args.db_user}
    DB_PASSWORD=<same value as PG_APP_PASSWORD>
    DB_HOST={args.vm_ip}
    DB_PORT=5432

    # CoWRouter sends most reads to the replica alias. Point it at the same
    # instance until a real streaming replica exists.
    DB_NAME_REPLICA={args.db_name}
    DB_USER_REPLICA={args.db_user}
    DB_PASSWORD_REPLICA=<same value as PG_APP_PASSWORD>
    DB_HOST_REPLICA={args.vm_ip}
    DB_PORT_REPLICA=5432
    """)
    _write_or_print(block, args.output, "Django .env block")


# ---------------------------------------------------------------------------
# migrate
# ---------------------------------------------------------------------------
def cmd_manage(args, argv: list[str]) -> None:
    if not MANAGE_PY.exists():
        sys.exit(f"manage.py not found at {MANAGE_PY}")
    command = [sys.executable, str(MANAGE_PY), *argv]
    print(" ".join(command))
    if not args.execute:
        print("(dry run - add --execute to run it)")
        return
    env = os.environ.copy()
    env.setdefault("DB_BACKEND", "postgresql")
    subprocess.run(command, cwd=str(APPS_DIR), env=env, check=True)


def cmd_migrate(args) -> None:
    cmd_manage(args, ["migrate"])
    if args.fixture:
        cmd_manage(
            args,
            ["loaddata", args.fixture, "--ignorenonexistent"],
        )


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------
EXCLUDE_APPS = ["contenttypes", "auth.permission", "sessions.session", "admin.logentry"]


def cmd_sync(args) -> None:
    """Mirror db_stop.perform_sync: atomic dumpdata into sync_data.json."""
    if not MANAGE_PY.exists():
        sys.exit(f"manage.py not found at {MANAGE_PY}")
    fixture = Path(args.fixture)
    tmp = fixture.with_suffix(".json.tmp")
    command = [
        sys.executable,
        str(MANAGE_PY),
        "dumpdata",
        "--database",
        "default",
        "--natural-foreign",
        "--natural-primary",
        "--indent",
        "2",
    ]
    for app in EXCLUDE_APPS:
        command += ["--exclude", app]

    print(" ".join(command) + f" > {tmp}")
    if not args.execute:
        print(
            f"(dry run - add --execute; the file lands at {fixture} "
            "on this Windows host)"
        )
        return

    env = os.environ.copy()
    env.setdefault("DB_BACKEND", "postgresql")
    fixture.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as handle:
        subprocess.run(
            command, cwd=str(APPS_DIR), env=env, stdout=handle, check=True
        )
    tmp.replace(fixture)
    print(f"Wrote {fixture} ({fixture.stat().st_size:,} bytes).")


# ---------------------------------------------------------------------------
# backup-plan
# ---------------------------------------------------------------------------
def cmd_backup_plan(args) -> None:
    plan = textwrap.dedent(f"""\
    # -- Inside the Ubuntu VM: nightly dump --------------------------------
    # /usr/local/bin/pg-backup.sh
    #!/usr/bin/env bash
    set -euo pipefail
    STAMP=$(date +%Y%m%d-%H%M)
    OUT="/var/backups/postgres"
    mkdir -p "$OUT"
    sudo -u postgres pg_dump -Fc -d {args.db_name} -f "$OUT/{args.db_name}-$STAMP.dump"
    find "$OUT" -name '*.dump' -mtime +14 -delete

    # crontab -e  (VM)
    # 30 1 * * * /usr/local/bin/pg-backup.sh

    # -- On the Windows host: pull the dump to a backup share --------------
    # Copy from the VM over SSH, then keep 30 days.
    $vm = "{args.vm_ip}"
    $dest = "E:\\Backups\\CR_Automation\\Postgres"
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    scp -r "${{vm}}:/var/backups/postgres/*.dump" $dest
    Get-ChildItem $dest -Filter *.dump |
        Where-Object LastWriteTime -lt (Get-Date).AddDays(-30) | Remove-Item

    # Also export the whole VM monthly (Hyper-V):
    Export-VM -Name '{args.vm_name}' -Path 'E:\\Backups\\CR_Automation\\VM'

    # -- Restore drill ----------------------------------------------------
    # sudo -u postgres pg_restore -C -d postgres /var/backups/postgres/<dump>
    """)
    _write_or_print(plan, args.output, "Backup plan")


# ---------------------------------------------------------------------------
# roadmap
# ---------------------------------------------------------------------------
def cmd_roadmap(args) -> None:
    roadmap = textwrap.dedent(f"""\
    PostgreSQL VM roadmap
    =====================
    Target: Windows Server 2019 Standard (bare metal)
            Hyper-V internal switch {args.host_ip}/{args.prefix_length}
            Ubuntu VM {args.vm_ip} -> PostgreSQL {args.pg_version}
            Django app stays on Windows; sync_data.json stays on Windows.

    0  Feasibility   systeminfo: virtualization enabled in firmware; run 'check'.
    1  Network       New-VMSwitch (internal) + host IP + NAT  -> 'network --execute'
    2  VM            New-VM Gen2, {args.vcpus} vCPU / {args.memory_gb} GB / {args.disk_gb} GB
                     install Ubuntu LTS, static {args.vm_ip} -> 'vm --iso ...'
    3  PostgreSQL    role/db, listen_addresses, pg_hba, ufw -> 'db-config --output vm-setup.sh'
    4  Django config .env block (both aliases at the VM) -> 'env'
    5  Data move     freeze app, final dumpdata, migrate, loaddata -> 'migrate --fixture sync_data.json --execute'
    6  sync_data.json nightly dumpdata on Windows -> 'sync --execute'
    7  Operations    VM autostart, pg_dump backups, patching -> 'backup-plan'
    8  Cutover       switch .env, restart, validate; keep the SQLite snapshot for rollback.

    Safety: mutating commands only run with --execute; read-only commands
    (check, db-config, env, roadmap, backup-plan) never touch the system.
    """)
    print(roadmap)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    common = _common_args()
    parser = argparse.ArgumentParser(
        description="PostgreSQL-on-Hyper-V setup helper for the Windows app host.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="Inspect the host (read only).")

    network = sub.add_parser("network", parents=[common], help="Create the internal switch, host IP and NAT.")
    network.set_defaults(func=cmd_network)

    vm = sub.add_parser("vm", parents=[common], help="Create/configure the Hyper-V VM.")
    vm.add_argument("--iso", default="", help="Ubuntu Server ISO to mount.")
    vm.set_defaults(func=cmd_vm)

    db_config = sub.add_parser("db-config", parents=[common], help="Render the guest PostgreSQL setup script.")
    db_config.add_argument("--output", default="", help="Write the bash script to this file.")
    db_config.set_defaults(func=cmd_db_config)

    env_parser = sub.add_parser("env", parents=[common], help="Print the Django .env block.")
    env_parser.add_argument("--output", default="", help="Write the block to this file.")
    env_parser.set_defaults(func=cmd_env)

    migrate = sub.add_parser("migrate", parents=[common], help="Run manage.py migrate (and optionally loaddata).")
    migrate.add_argument("--fixture", default="", help="Optional fixture to load after migrating.")
    migrate.set_defaults(func=cmd_migrate)

    sync = sub.add_parser("sync", parents=[common], help="Dump the DB to sync_data.json (atomic).")
    sync.add_argument(
        "--fixture",
        default=str(APPS_DIR / "sync_data.json"),
        help="Target fixture path.",
    )
    sync.set_defaults(func=cmd_sync)

    backup = sub.add_parser("backup-plan", parents=[common], help="Render the backup/restore plan.")
    backup.add_argument("--output", default="")
    backup.set_defaults(func=cmd_backup_plan)

    roadmap = sub.add_parser("roadmap", parents=[common], help="Print the phased roadmap.")
    roadmap.set_defaults(func=cmd_roadmap)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        cmd_check(args)
    else:
        args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
