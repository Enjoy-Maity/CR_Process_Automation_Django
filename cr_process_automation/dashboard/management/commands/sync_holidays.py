"""Download or import the Ericsson holiday calendar into the database.

Examples
--------
    python manage.py sync_holidays --file Holidays.xlsx --office India
    python manage.py sync_holidays --file "EGI Holiday Calendar.pdf" --office India
    python manage.py sync_holidays --url "<ERIlink URL>" --cookie "<session>" --office India
    python manage.py sync_holidays --file Holidays.xlsx --office India --year 2026 --dry-run
"""

import os
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from dashboard.utils import holiday_import


class Command(BaseCommand):
    help = (
        "Download (or read) the Ericsson holiday calendar and store it for an "
        "office location. Weekends are derived automatically and need no import."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--file",
            default="",
            help="Local holiday calendar file (.xlsx/.xlsm/.csv/.pdf).",
        )
        parser.add_argument(
            "--url",
            default=os.getenv("ERICSSON_HOLIDAY_URL", ""),
            help="ERIlink URL to download (default: ERICSSON_HOLIDAY_URL).",
        )
        parser.add_argument(
            "--cookie",
            default=os.getenv("ERLINK_COOKIE", ""),
            help="Cookie header from a logged-in ERIlink session (default: ERLINK_COOKIE).",
        )
        parser.add_argument(
            "--cookie-file",
            default="",
            help="Netscape cookies.txt export, used when --cookie is empty.",
        )
        parser.add_argument(
            "--office",
            required=True,
            help="Office location label the holidays apply to (e.g. India).",
        )
        parser.add_argument(
            "--year",
            type=int,
            default=date.today().year,
            help="Only keep holidays of this year (default: current year).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse and report without writing to the database.",
        )

    def handle(self, *args, **options):
        office = (options["office"] or "").strip()
        if not office:
            raise CommandError("--office must not be empty.")

        cookie = options["cookie"] or ""
        if not cookie and options["cookie_file"]:
            cookie = holiday_import.cookie_header_from_file(options["cookie_file"])

        source = ""
        if options["file"]:
            path = options["file"]
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
            except OSError as exc:
                raise CommandError(f"Cannot read {path}: {exc}") from exc
            filename = os.path.basename(path)
            source = path
        elif options["url"]:
            self.stdout.write(f"Downloading {options['url']} ...")
            try:
                data, filename = holiday_import.download_holiday_calendar(
                    options["url"], cookie=cookie
                )
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
            source = options["url"]
        else:
            raise CommandError(
                "Nothing to import: pass --file or --url "
                "(ERICSSON_HOLIDAY_URL can provide the URL)."
            )

        try:
            summary = holiday_import.import_holiday_data(
                data,
                filename,
                office=office,
                year=options["year"],
                source=source,
                dry_run=options["dry_run"],
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        prefix = "[dry-run] " if summary["dry_run"] else ""
        self.stdout.write(
            f"{prefix}Office {summary['office']}: {summary['parsed']} holiday(s) "
            f"parsed, {summary['created']} created, {summary['updated']} updated."
        )
        for day, name in summary["sample"]:
            self.stdout.write(f"  {day}  {name}")
        if not summary["parsed"]:
            self.stdout.write(
                self.style.WARNING(
                    "No holiday rows were recognised - check the file layout/--year."
                )
            )
