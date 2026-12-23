"""
cleanup_dead_rows.py — Delete old inactive Copy-on-Write rows.

Usage:
    python manage.py cleanup_dead_rows                          # apply cleanup
    python manage.py cleanup_dead_rows --dry-run                # preview only
    python manage.py cleanup_dead_rows --older-than-days 14 --batch-size 200
    python manage.py cleanup_dead_rows --no-keep-latest-inactive

Production note: in multi-worker deployments prefer an external scheduler
(cron, systemd timer, Windows Task Scheduler) invoking this command every 7
days (and set DEAD_ROW_CLEANUP_AUTOSTART=0). Non-blocking interprocess locking
and the JSON state file keep concurrent runs safe either way.
"""

import argparse

from django.core.management.base import BaseCommand, CommandError

from dashboard.utils.dead_row_cleanup import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_OLDER_THAN_DAYS,
    cleanup_dead_rows,
    default_state_path,
    format_model_summary,
    write_last_success,
)


def _coerce_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


class Command(BaseCommand):
    help = (
        "Delete inactive MasterCRDatabase and SelectedDateTable rows older than "
        "--older-than-days from the default database in small batches."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Report eligible rows without deleting anything.",
        )
        parser.add_argument(
            "--older-than-days",
            type=float,
            default=DEFAULT_OLDER_THAN_DAYS,
            help=(
                "Only delete inactive rows with updated_at older than this many "
                "days (default: 7)."
            ),
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help="Maximum candidate PKs processed per batch/DELETE (default: 500).",
        )
        parser.add_argument(
            "--keep-latest-inactive",
            action=argparse.BooleanOptionalAction,
            default=True,
            help=(
                "Always keep the most recent inactive version per cr_no "
                "(default: True; disable with --no-keep-latest-inactive)."
            ),
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        older_than_days = options["older_than_days"]
        if batch_size is None or batch_size < 1:
            raise CommandError("--batch-size must be a positive integer.")
        if older_than_days is None or older_than_days < 0:
            raise CommandError("--older-than-days must be >= 0.")

        dry_run = bool(options["dry_run"])
        keep_latest_inactive = _coerce_bool(options["keep_latest_inactive"])

        try:
            summary = cleanup_dead_rows(
                older_than_days=older_than_days,
                batch_size=batch_size,
                keep_latest_inactive=keep_latest_inactive,
                dry_run=dry_run,
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        if summary.get("skipped"):
            self.stdout.write(
                self.style.WARNING(
                    "Skipped: another cleanup process holds the dead-row lock."
                )
            )
            return

        for model_stats in summary["models"].values():
            self.stdout.write(format_model_summary(model_stats))

        total_line = (
            f"Total: scanned={summary['scanned']}, deleted={summary['deleted']}, "
            f"kept={summary['kept']}, elapsed={summary['elapsed']:.3f}s"
        )
        if dry_run:
            total_line += f" (dry-run: would_delete={summary['would_delete']})"
            self.stdout.write(self.style.WARNING("DRY RUN - no rows were deleted."))
        self.stdout.write(self.style.SUCCESS(total_line))

        # A successful manual (non-dry-run) run counts as the last cleanup, so
        # the background scheduler does not immediately repeat it.
        if not dry_run:
            try:
                write_last_success(default_state_path())
            except OSError as exc:
                self.stderr.write(
                    self.style.WARNING(
                        f"Cleanup succeeded but state file was not updated: {exc}"
                    )
                )
