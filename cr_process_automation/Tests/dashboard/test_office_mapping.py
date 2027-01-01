"""Tests for canonical EGI office/region labels and holiday office data migration."""

import importlib
from datetime import date

from django.apps import apps as global_apps
from django.db import migrations
from django.test import SimpleTestCase, TestCase

from dashboard.models import HolidayCalendar
from dashboard.utils.office_mapping import (
    CALENDAR_OFFICE_ALIASES,
    REGION_CALENDAR_ALIASES,
    canonical_office,
)


def _whitespace_variants(label):
    return [
        label,
        label.upper(),
        label.lower(),
        f"  {label}  ",
        label.replace(" ", "   "),
        label.replace(" ", "\n"),
        label.replace(" ", "\t"),
    ]


class CanonicalOfficeTests(SimpleTestCase):
    def test_every_office_alias_variant_maps_to_canonical_office(self):
        for office, labels in CALENDAR_OFFICE_ALIASES.items():
            for label in labels:
                for variant in _whitespace_variants(label):
                    with self.subTest(office=office, variant=variant):
                        self.assertEqual(canonical_office(variant), office)

    def test_every_region_alias_variant_maps_to_canonical_region(self):
        for region, labels in REGION_CALENDAR_ALIASES.items():
            self.assertEqual(canonical_office(region), region)
            for label in labels:
                for variant in _whitespace_variants(label):
                    with self.subTest(region=region, variant=variant):
                        self.assertEqual(canonical_office(variant), region)

    def test_unknown_labels_pass_through_cleaned(self):
        self.assertEqual(
            canonical_office("  Custom   Office\nLabel "), "Custom Office Label"
        )
        self.assertEqual(
            canonical_office("Sweden - Stockholm"), "Sweden - Stockholm"
        )
        self.assertEqual(
            canonical_office("India - Bengaluru"), "India - Bengaluru"
        )

    def test_empty_and_blank_labels_return_empty_string(self):
        self.assertEqual(canonical_office(""), "")
        self.assertEqual(canonical_office("  \n\t "), "")
        self.assertEqual(canonical_office(None), "")


class CanonicaliseHolidayOfficesMigrationTests(TestCase):
    @staticmethod
    def _migration_module():
        return importlib.import_module(
            "dashboard.migrations.0019_canonicalise_holiday_offices"
        )

    def _snapshot(self):
        return list(
            HolidayCalendar.objects.using("default")
            .order_by("date", "office_location")
            .values_list("date", "office_location", "name", "year", "source")
        )

    def test_migration_rekeys_merges_dedupes_and_is_idempotent(self):
        module = self._migration_module()
        self.assertIs(
            module.Migration.operations[0].reverse_code,
            migrations.RunPython.noop,
        )

        rows_to_create = [
            # Canonical row already exists with overlapping + extra names.
            (date(2026, 1, 26), "DEL/HR", "Republic Day"),
            (date(2026, 1, 26), "India - Gurugram", "Republic Day; Founders Day"),
            # Canonical row exists; distinct names are joined canonical-first.
            (date(2026, 1, 27), "UP /Noida/ Uttrakhand", "Alias Name"),
            (date(2026, 1, 27), "India - Noida", "Canonical Name"),
            # No canonical row yet: alias is re-keyed in place.
            (date(2026, 1, 28), "KK", "Ugadi"),
            # Two aliases for the same canonical office collapse to one row.
            (date(2026, 1, 29), "TN", "Pongal"),
            (date(2026, 1, 29), "Tamil Nadu", "Pongal"),
            # Region alias and unknown labels.
            (date(2026, 1, 30), "J.BK", "Region Holiday"),
            (date(2026, 1, 30), "Custom Office", "Custom Holiday"),
        ]
        for day, office, name in rows_to_create:
            HolidayCalendar.objects.using("default").create(
                date=day,
                office_location=office,
                name=name,
                year=day.year,
                source="migration-test",
            )

        module.canonicalise_holiday_offices(global_apps, None)

        self.assertEqual(HolidayCalendar.objects.using("default").count(), 6)
        stored = {
            (day, office): (name, source)
            for day, office, name, _year, source in self._snapshot()
        }
        self.assertEqual(
            stored,
            {
                (date(2026, 1, 26), "India - Gurugram"): (
                    "Republic Day; Founders Day", "migration-test",
                ),
                (date(2026, 1, 27), "India - Noida"): (
                    "Canonical Name; Alias Name", "migration-test",
                ),
                (date(2026, 1, 28), "India - Bengaluru"): (
                    "Ugadi", "migration-test",
                ),
                (date(2026, 1, 29), "India - Chennai"): (
                    "Pongal", "migration-test",
                ),
                (date(2026, 1, 30), "J&K"): (
                    "Region Holiday", "migration-test",
                ),
                (date(2026, 1, 30), "Custom Office"): (
                    "Custom Holiday", "migration-test",
                ),
            },
        )

        before = self._snapshot()
        module.canonicalise_holiday_offices(global_apps, None)
        self.assertEqual(self._snapshot(), before)
