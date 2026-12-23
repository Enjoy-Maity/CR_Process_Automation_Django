"""Tests for CoW timestamps, dead-row cleanup command, and scheduler logic."""

import io
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.db import connections
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from cr_process_automation.routers import CoWRouter
from dashboard import services
from dashboard.apps import (
    _cow_timestamps_migration_applied,
    _run_scheduled_cleanup_once,
    _should_autostart_cleanup_thread,
    should_run_cleanup,
    start_dead_row_cleanup_thread,
)
from dashboard.models import MasterCRDatabase, SelectedDateTable
from dashboard.utils.cow_helpers import deactivate_record
from dashboard.utils.dead_row_cleanup import (
    cleanup_dead_rows,
    cleanup_lock_path,
    default_state_path,
    read_last_success,
    write_last_success,
)
from dashboard.utils.file_locks import file_lock


class DeadRowCleanupTests(TestCase):
    def setUp(self):
        self._sno = 0
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs_dir = Path(self.tmp.name)
        self.state_path = self.logs_dir / "dead_row_cleanup_state.json"
        self.enterContext(override_settings(LOGS_DIR=self.logs_dir))
        # Never run real sqlite backup threads against repo DB files in tests.
        self.replica_sync_mock = self.enterContext(
            mock.patch("dashboard.signals.async_sync_master_to_replica")
        )
        self.enterContext(
            mock.patch("dashboard.utils.cow_helpers.async_sync_master_to_replica")
        )

    def _seed(self, model, specs):
        """Bulk insert rows, then set exact flags/timestamps via .update()."""
        now = timezone.now()
        instances = []
        meta = []
        spec_snos = []
        for spec in specs:
            self._sno += 1
            sno = self._sno
            spec_snos.append(sno)
            created_at = spec.get("created_at")
            if created_at is None:
                created_at = now - timedelta(days=spec.get("age_days", 0))
            updated_at = spec.get("updated_at")
            if updated_at is None:
                updated_at = created_at
            is_active = spec.get("is_active", True)
            instances.append(
                model(
                    sno=sno,
                    cr_no=spec["cr_no"],
                    is_active=False,  # insert inactive first (partial unique ok)
                    version=spec.get("version", 1),
                    parent_reference_id=spec.get("parent_reference_id"),
                )
            )
            meta.append((sno, is_active, created_at, updated_at))

        model.objects.using("default").bulk_create(instances)
        meta.sort(key=lambda item: item[1])  # False before True
        pk_by_sno = {}
        for sno, is_active, created_at, updated_at in meta:
            row = model.objects.using("default").only("pk").get(sno=sno)
            model.objects.using("default").filter(pk=row.pk).update(
                is_active=is_active,
                created_at=created_at,
                updated_at=updated_at,
            )
            pk_by_sno[sno] = row.pk
        return [pk_by_sno[sno] for sno in spec_snos]

    def test_old_inactive_rows_deleted_and_active_kept(self):
        # Mix real CoW .save() rows with backdated rows.
        cow_obj = MasterCRDatabase(cr_no="M-OLD", priority="low")
        cow_obj.save()
        for prio in ("medium", "high"):
            cow_obj.priority = prio
            cow_obj.save()
        cow_versions = list(
            MasterCRDatabase.objects.using("default")
            .filter(cr_no="M-OLD")
            .order_by("version")
        )
        self.assertEqual(len(cow_versions), 3)
        self.assertEqual(
            [v.is_active for v in cow_versions], [False, False, True]
        )
        # Backdate the inactive versions so both are old dead candidates.
        MasterCRDatabase.objects.using("default").filter(
            pk=cow_versions[0].pk
        ).update(created_at=timezone.now() - timedelta(days=30),
                 updated_at=timezone.now() - timedelta(days=30))
        MasterCRDatabase.objects.using("default").filter(
            pk=cow_versions[1].pk
        ).update(created_at=timezone.now() - timedelta(days=20),
                 updated_at=timezone.now() - timedelta(days=20))

        m_solo, m_solo_active = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-ONLY", "version": 1, "is_active": False, "age_days": 40},
                {"cr_no": "M-ONLY", "version": 2, "is_active": True, "age_days": 40},
            ],
        )
        s1, s2, s_active = self._seed(
            SelectedDateTable,
            [
                {"cr_no": "S-OLD", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "S-OLD", "version": 2, "is_active": False, "age_days": 20},
                {"cr_no": "S-OLD", "version": 3, "is_active": True, "age_days": 1},
            ],
        )

        summary = cleanup_dead_rows(older_than_days=7, batch_size=500)

        remaining_m = set(
            MasterCRDatabase.objects.using("default")
            .filter(cr_no__in=["M-OLD", "M-ONLY"])
            .values_list("pk", flat=True)
        )
        # v2 (latest inactive for M-OLD) survives; active v3 and M-ONLY survive.
        self.assertEqual(
            remaining_m,
            {cow_versions[1].pk, cow_versions[2].pk, m_solo, m_solo_active},
        )
        self.assertNotIn(cow_versions[0].pk, remaining_m)

        remaining_s = set(
            SelectedDateTable.objects.using("default")
            .filter(cr_no__in=["S-OLD"])
            .values_list("pk", flat=True)
        )
        self.assertEqual(remaining_s, {s2, s_active})
        self.assertNotIn(s1, remaining_s)

        m_stats = summary["models"]["MasterCRDatabase"]
        self.assertEqual(m_stats["scanned"], 3)
        self.assertEqual(m_stats["deleted"], 1)
        self.assertEqual(m_stats["kept"], 2)
        s_stats = summary["models"]["SelectedDateTable"]
        self.assertEqual(s_stats["scanned"], 2)
        self.assertEqual(s_stats["deleted"], 1)
        self.assertEqual(s_stats["kept"], 1)

    def test_active_rows_kept_even_when_old(self):
        pks = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-ACT", "version": 1, "is_active": True, "age_days": 90},
            ],
        ) + self._seed(
            SelectedDateTable,
            [
                {"cr_no": "S-ACT", "version": 1, "is_active": True, "age_days": 90},
            ],
        )
        summary = cleanup_dead_rows(older_than_days=7, keep_latest_inactive=False)
        self.assertEqual(summary["deleted"], 0)
        for model, pk in (
            (MasterCRDatabase, pks[0]),
            (SelectedDateTable, pks[1]),
        ):
            self.assertTrue(
                model.objects.using("default").filter(pk=pk, is_active=True).exists()
            )

    def test_keep_latest_inactive_false_deletes_latest_inactive(self):
        pks = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-LI", "version": 1, "is_active": False, "age_days": 40},
                {"cr_no": "M-LI", "version": 2, "is_active": False, "age_days": 30},
                {"cr_no": "M-LI", "version": 3, "is_active": False, "age_days": 20},
            ],
        )
        out = io.StringIO()
        call_command(
            "cleanup_dead_rows",
            "--no-keep-latest-inactive",
            "--older-than-days",
            "7",
            stdout=out,
        )
        self.assertFalse(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=pks)
            .exists()
        )

    def test_dry_run_deletes_nothing(self):
        m_pks = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-DRY", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "M-DRY", "version": 2, "is_active": False, "age_days": 20},
            ],
        )
        s_pks = self._seed(
            SelectedDateTable,
            [
                {"cr_no": "S-DRY", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "S-DRY", "version": 2, "is_active": False, "age_days": 20},
            ],
        )

        out = io.StringIO()
        call_command("cleanup_dead_rows", "--dry-run", stdout=out)
        text = out.getvalue()

        self.assertEqual(
            MasterCRDatabase.objects.using("default").filter(pk__in=m_pks).count(), 2
        )
        self.assertEqual(
            SelectedDateTable.objects.using("default").filter(pk__in=s_pks).count(), 2
        )
        for token in (
            "MasterCRDatabase",
            "SelectedDateTable",
            "scanned=",
            "deleted=0",
            "kept=",
            "elapsed=",
            "DRY RUN",
        ):
            self.assertIn(token, text)
        self.assertFalse(default_state_path().exists())

        direct = cleanup_dead_rows(dry_run=True)
        self.assertEqual(direct["deleted"], 0)
        self.assertEqual(direct["would_delete"], 2)
        self.assertEqual(direct["models"]["MasterCRDatabase"]["deleted"], 0)

    def test_interleaved_groups_and_batch_boundaries_terminate(self):
        # Interleave cr_no groups across PKs so groups straddle batch boundaries.
        # Version 4 rows will be the latest inactive for each group (protected).
        specs = []
        latest_inactive_pks_per_group = {}
        for version in (1, 2, 3, 4):
            for group in range(6):
                cr_no = f"M-B{group}"
                specs.append(
                    {
                        "cr_no": cr_no,
                        "version": version,
                        "is_active": False,
                        "age_days": 30,
                    }
                )
        inserted_pks = self._seed(MasterCRDatabase, specs)
        # Map back by index: row index = (version-1)*6 + group
        for group in range(6):
            latest_inactive_pks_per_group[f"M-B{group}"] = inserted_pks[
                3 * 6 + group
            ]
        active_pks = set(
            self._seed(
                MasterCRDatabase,
                [
                    {
                        "cr_no": f"M-B{group}",
                        "version": 5,
                        "is_active": True,
                        "age_days": 1,
                    }
                    for group in range(6)
                ],
            )
        )
        all_inserted = set(inserted_pks) | active_pks

        # batch_size=5 cuts across 4-row groups.
        summary = cleanup_dead_rows(
            older_than_days=7, batch_size=5, keep_latest_inactive=True
        )
        remaining = set(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=all_inserted)
            .values_list("pk", flat=True)
        )
        expected_survivors = (
            set(latest_inactive_pks_per_group.values()) | active_pks
        )
        self.assertEqual(remaining, expected_survivors)
        self.assertEqual(summary["deleted"], 18)
        self.assertEqual(summary["scanned"], 24)
        self.assertEqual(summary["kept"], 6)

        # With keep_latest_inactive=False, only active rows survive.
        summary2 = cleanup_dead_rows(
            older_than_days=7, batch_size=4, keep_latest_inactive=False
        )
        remaining2 = set(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=all_inserted)
            .values_list("pk", flat=True)
        )
        self.assertEqual(remaining2, active_pks)
        self.assertEqual(summary2["deleted"], 6)

    def test_version_tie_breaks_by_higher_pk(self):
        v1, tie_low, tie_high = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-TIE", "version": 1, "is_active": False, "age_days": 40},
                {"cr_no": "M-TIE", "version": 2, "is_active": False, "age_days": 30},
                {"cr_no": "M-TIE", "version": 2, "is_active": False, "age_days": 20},
            ],
        )
        self.assertLess(tie_low, tie_high)
        cleanup_dead_rows(older_than_days=7, keep_latest_inactive=True)
        remaining = set(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=[v1, tie_low, tie_high])
            .values_list("pk", flat=True)
        )
        self.assertEqual(remaining, {tie_high})

    def test_rows_younger_than_threshold_kept(self):
        now = timezone.now()
        young, old, active_young = self._seed(
            MasterCRDatabase,
            [
                {
                    "cr_no": "M-YOUNG",
                    "version": 1,
                    "is_active": False,
                    "created_at": now - timedelta(days=30),
                    "updated_at": now - timedelta(days=2),
                },
                {
                    "cr_no": "M-YOUNG",
                    "version": 2,
                    "is_active": False,
                    "age_days": 10,
                },
                {
                    "cr_no": "M-YOUNG",
                    "version": 3,
                    "is_active": True,
                    "updated_at": now - timedelta(days=30),
                },
            ],
        )
        summary = cleanup_dead_rows(older_than_days=7, keep_latest_inactive=False)
        remaining = set(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=[young, old, active_young])
            .values_list("pk", flat=True)
        )
        self.assertEqual(remaining, {young, active_young})
        self.assertEqual(summary["models"]["MasterCRDatabase"]["deleted"], 1)

    def test_manual_deactivation_starts_seven_day_grace_period(self):
        now = timezone.now()
        old_dead_pks = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-DEADOLD", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "M-DEADOLD", "version": 2, "is_active": False, "age_days": 20},
            ],
        )
        # Part A: manual deactivation via deactivate_record on MasterCRDatabase.
        active_obj = MasterCRDatabase(cr_no="M-MANUAL", priority="low")
        active_obj.save()  # real CoW save path (active)
        MasterCRDatabase.objects.using("default").filter(pk=active_obj.pk).update(
            created_at=now - timedelta(days=60),
            updated_at=now - timedelta(days=60),
        )
        before = timezone.now()
        updated = deactivate_record(
            MasterCRDatabase.objects.using("default").filter(pk=active_obj.pk)
        )
        self.assertEqual(updated, 1)
        manual_row = MasterCRDatabase.objects.using("default").get(pk=active_obj.pk)
        self.assertFalse(manual_row.is_active)
        self.assertGreaterEqual(manual_row.updated_at, before - timedelta(seconds=1))

        # Part B: manual deactivation via deactivate_record on SelectedDateTable.
        s_old = self._seed(
            SelectedDateTable,
            [
                {"cr_no": "S-MANUAL", "version": 1, "is_active": True, "age_days": 60}
            ],
        )[0]
        deactivate_record(
            SelectedDateTable.objects.using("default").filter(pk=s_old)
        )

        # Cleanup with keep_latest_inactive=False isolates the age rule: only
        # genuinely old dead rows (old_dead_pks) should be purged; both freshly
        # deactivated rows must survive their 7-day grace period.
        summary = cleanup_dead_rows(older_than_days=7, keep_latest_inactive=False)
        self.assertTrue(
            MasterCRDatabase.objects.using("default")
            .filter(pk=active_obj.pk, is_active=False)
            .exists()
        )
        self.assertTrue(
            SelectedDateTable.objects.using("default")
            .filter(pk=s_old, is_active=False)
            .exists()
        )
        # v1 of M-DEADOLD had no newer inactive at that age; now latest inactive
        # M-DEADOLD v2 is kept only when keep_latest_inactive=True, so with False
        # both old_dead_pks rows were eligible & deleted.
        self.assertFalse(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=old_dead_pks)
            .exists()
        )
        self.assertEqual(summary["models"]["MasterCRDatabase"]["deleted"], 2)
        self.assertEqual(summary["models"]["SelectedDateTable"]["deleted"], 0)

    def test_revert_deactivation_also_stamps_updated_at(self):
        now = timezone.now()
        obj = MasterCRDatabase(cr_no="M-REV", priority="p1")
        obj.save()
        v1_pk = obj.pk
        obj.priority = "p2"
        obj.save()
        active_row = MasterCRDatabase.objects.using("default").filter(
            cr_no="M-REV", is_active=True
        ).first()
        v2_pk = active_row.pk
        # Both rows look old (60 days) before revert deactivates current active.
        MasterCRDatabase.objects.using("default").filter(pk=v1_pk).update(
            created_at=now - timedelta(days=60),
            updated_at=now - timedelta(days=60),
        )
        MasterCRDatabase.objects.using("default").filter(pk=v2_pk).update(
            created_at=now - timedelta(days=60),
            updated_at=now - timedelta(days=60),
        )

        # Router reads normally point to 'replica' (an unmigrated :memory: DB in
        # tests); pin router reads to default for this service call.
        with mock.patch.object(CoWRouter, "db_for_read", return_value="default"):
            result = services.revert_cr_to_version("M-REV", 1)
        self.assertTrue(result["success"])

        cleanup_dead_rows(older_than_days=7, keep_latest_inactive=False)
        # v2 was active for 60 days but only deactivated during revert -> kept.
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=v2_pk).exists()
        )
        # v1 (60-day-old inactive) was deleted.
        self.assertFalse(
            MasterCRDatabase.objects.using("default").filter(pk=v1_pk).exists()
        )

    def test_no_op_when_nothing_qualifies(self):
        pks = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-NOOP", "version": 1, "is_active": True, "age_days": 60},
            ],
        )
        out = io.StringIO()
        call_command("cleanup_dead_rows", stdout=out)
        self.assertIn("scanned=0", out.getvalue())
        self.assertIn("deleted=0", out.getvalue())
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=pks[0]).exists()
        )

    def test_parent_reference_set_null_keeps_surviving_rows_valid(self):
        p1 = self._seed(
            MasterCRDatabase,
            [{"cr_no": "M-REF", "version": 1, "is_active": False, "age_days": 30}],
        )[0]
        p2 = self._seed(
            MasterCRDatabase,
            [
                {
                    "cr_no": "M-REF",
                    "version": 2,
                    "is_active": False,
                    "age_days": 20,
                    "parent_reference_id": p1,
                }
            ],
        )[0]
        p3 = self._seed(
            MasterCRDatabase,
            [
                {
                    "cr_no": "M-REF",
                    "version": 3,
                    "is_active": True,
                    "age_days": 20,
                    "parent_reference_id": p2,
                }
            ],
        )[0]

        cleanup_dead_rows(older_than_days=7, keep_latest_inactive=False)
        survivor = MasterCRDatabase.objects.using("default").get(pk=p3)
        self.assertIsNone(survivor.parent_reference_id)
        self.assertFalse(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=[p1, p2])
            .exists()
        )

    def test_cow_save_produces_fresh_timestamps_and_deactivation_time(self):
        obj = MasterCRDatabase(cr_no="M-COW", priority="Low")
        obj.save()
        old_pk = obj.pk
        self.assertIsNotNone(obj.created_at)
        self.assertIsNotNone(obj.updated_at)

        now = timezone.now()
        MasterCRDatabase.objects.using("default").filter(pk=old_pk).update(
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=30),
        )
        reloaded = MasterCRDatabase.objects.using("default").get(pk=old_pk)
        reloaded.priority = "High"
        reloaded.save()

        new_row = MasterCRDatabase.objects.using("default").get(pk=reloaded.pk)
        old_row = MasterCRDatabase.objects.using("default").get(pk=old_pk)
        self.assertNotEqual(new_row.pk, old_row.pk)
        self.assertEqual(new_row.version, old_row.version + 1)
        self.assertTrue(new_row.is_active)
        self.assertFalse(old_row.is_active)
        self.assertEqual(new_row.parent_reference_id, old_pk)
        self.assertGreater(new_row.created_at, now - timedelta(minutes=1))
        self.assertGreater(old_row.updated_at, now - timedelta(minutes=1))
        self.assertLess(old_row.created_at, now - timedelta(days=29))

        cleanup_dead_rows(older_than_days=7)
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=old_pk).exists()
        )
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=new_row.pk).exists()
        )

    def test_skip_cow_master_save_uses_default_alias(self):
        obj = MasterCRDatabase(cr_no="M-SKIP", priority="x")
        obj.save(skip_cow=True)
        self.assertEqual(obj._state.db, "default")
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=obj.pk).exists()
        )

    def test_zero_queries_hit_replica_alias(self):
        self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-DB", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "M-DB", "version": 2, "is_active": False, "age_days": 20},
            ],
        )
        # The replica alias must never be opened or queried by the cleaner.
        replica = connections["replica"]
        with (
            mock.patch.object(
                replica, "ensure_connection",
                side_effect=AssertionError("replica must not be used"),
            ),
            mock.patch.object(
                replica, "cursor",
                side_effect=AssertionError("replica cursor must not be called"),
            ),
        ):
            summary = cleanup_dead_rows(older_than_days=7)
            call_command("cleanup_dead_rows", stdout=io.StringIO())
        self.assertEqual(summary["models"]["MasterCRDatabase"]["deleted"], 1)

    def test_should_run_cleanup_scheduling_logic(self):
        now = timezone.now()
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))

        self.assertTrue(write_last_success(self.state_path, now - timedelta(days=7)))
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))
        write_last_success(self.state_path, now - timedelta(days=8))
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))

        write_last_success(self.state_path, now - timedelta(days=6, hours=23))
        self.assertFalse(should_run_cleanup(self.state_path, now, 7))
        write_last_success(self.state_path, now - timedelta(days=1))
        self.assertFalse(should_run_cleanup(self.state_path, now, 7))
        self.assertTrue(should_run_cleanup(self.state_path, now, 1))

        self.assertIsInstance(
            should_run_cleanup(self.state_path, now.replace(tzinfo=None), 7), bool
        )

        self.state_path.write_text("{not valid json", encoding="utf-8")
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))

    def test_state_write_failure_keeps_old_state_and_is_atomic(self):
        now = timezone.now()
        self.assertTrue(write_last_success(self.state_path, now - timedelta(days=30)))
        original = self.state_path.read_text(encoding="utf-8")

        with (
            mock.patch(
                "dashboard.utils.dead_row_cleanup.os.replace",
                side_effect=PermissionError("locked by another process"),
            ) as replace_mock,
            mock.patch("dashboard.utils.dead_row_cleanup.time.sleep"),
        ):
            ok = write_last_success(self.state_path, now)

        self.assertFalse(ok)
        self.assertTrue(replace_mock.called)
        # Old state untouched, and no temp files left behind.
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), original)
        self.assertEqual(list(self.logs_dir.glob("*.tmp")), [])
        # The failed write kept the 30-day-old timestamp, so a run is still due.
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))

    def test_command_output_summary_and_state_file(self):
        self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-CMD", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "M-CMD", "version": 2, "is_active": False, "age_days": 20},
            ],
        )
        self._seed(
            SelectedDateTable,
            [
                {"cr_no": "S-CMD", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "S-CMD", "version": 2, "is_active": False, "age_days": 20},
            ],
        )

        out = io.StringIO()
        call_command("cleanup_dead_rows", stdout=out)
        text = out.getvalue()

        for model_name in ("MasterCRDatabase", "SelectedDateTable"):
            line = next(l for l in text.splitlines() if l.startswith(model_name + ":"))
            for field in ("scanned=", "deleted=1", "kept=1", "elapsed="):
                self.assertIn(field, line)

        self.assertTrue(self.state_path.exists())
        self.assertEqual(
            set(json.loads(self.state_path.read_text(encoding="utf-8")).keys()),
            {"last_success_at"},
        )
        self.assertIsNotNone(read_last_success(self.state_path))
        self.assertFalse(should_run_cleanup(self.state_path, timezone.now(), 7))

    def test_scheduled_run_once_respects_migration_state_and_dirs(self):
        self.assertTrue(_cow_timestamps_migration_applied())

        nested_logs = self.logs_dir / "nested" / "logs"
        with override_settings(LOGS_DIR=nested_logs), mock.patch.dict(
            "os.environ", {"DEAD_ROW_RETENTION_DAYS": "7"}
        ):
            pks = self._seed(
                MasterCRDatabase,
                [
                    {"cr_no": "M-SCHED", "version": 1, "is_active": False, "age_days": 30},
                    {"cr_no": "M-SCHED", "version": 2, "is_active": False, "age_days": 20},
                ],
            )

            # Migration not recorded yet -> skip without touching rows or state.
            with mock.patch(
                "dashboard.apps._cow_timestamps_migration_applied",
                return_value=False,
            ):
                self.assertFalse(_run_scheduled_cleanup_once())
            self.assertTrue(
                MasterCRDatabase.objects.using("default").filter(pk=pks[0]).exists()
            )
            self.assertFalse(
                (nested_logs / "dead_row_cleanup_state.json").exists()
            )

            # Due + migration applied -> runs and records state.
            self.assertTrue(_run_scheduled_cleanup_once())
            self.assertTrue((nested_logs / "dead_row_cleanup_state.json").exists())
            self.assertFalse(
                MasterCRDatabase.objects.using("default").filter(pk=pks[0]).exists()
            )
            self.assertTrue(
                MasterCRDatabase.objects.using("default").filter(pk=pks[1]).exists()
            )
            # Second immediate check is not due (and would skip even inside lock).
            self.assertFalse(_run_scheduled_cleanup_once())

    def test_busy_interprocess_lock_skips_cleanup_and_scheduled_run(self):
        pks = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-LOCK", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "M-LOCK", "version": 2, "is_active": False, "age_days": 20},
            ],
        )
        with file_lock(cleanup_lock_path(), timeout=1):
            summary = cleanup_dead_rows(older_than_days=7)
            self.assertTrue(summary["skipped"])
            self.assertEqual(summary["deleted"], 0)

            out = io.StringIO()
            call_command("cleanup_dead_rows", stdout=out)
            self.assertIn("Skipped", out.getvalue())

            self.assertFalse(_run_scheduled_cleanup_once())
            self.assertFalse(default_state_path().exists())

        self.assertEqual(
            MasterCRDatabase.objects.using("default").filter(pk__in=pks).count(), 2
        )

        # Lock released -> cleanup proceeds normally.
        after = cleanup_dead_rows(older_than_days=7)
        self.assertFalse(after["skipped"])
        self.assertEqual(after["models"]["MasterCRDatabase"]["deleted"], 1)

    def test_start_thread_once_per_process_guard(self):
        fake_thread = mock.MagicMock()
        with (
            mock.patch("dashboard.apps._CLEANUP_THREAD_STARTED", False),
            mock.patch(
                "dashboard.apps._should_autostart_cleanup_thread", return_value=True
            ),
            mock.patch(
                "dashboard.apps.threading.Thread", return_value=fake_thread
            ) as thread_cls,
        ):
            first = start_dead_row_cleanup_thread()
            second = start_dead_row_cleanup_thread()

        self.assertIs(first, fake_thread)
        self.assertIsNone(second)
        thread_cls.assert_called_once()
        self.assertTrue(thread_cls.call_args.kwargs["daemon"])
        fake_thread.start.assert_called_once()


class AutostartGuardTests(SimpleTestCase):
    def test_env_disable_and_test_runs_skipped(self):
        self.assertFalse(
            _should_autostart_cleanup_thread(
                ["manage.py", "runserver"],
                {"RUN_MAIN": "true", "DEAD_ROW_CLEANUP_AUTOSTART": "0"},
            )
        )
        self.assertFalse(
            _should_autostart_cleanup_thread(
                ["manage.py", "test", "dashboard.tests"], {}
            )
        )
        for launcher in (
            "pytest",
            "py.test",
            "/usr/local/bin/py.test",
            "/usr/local/bin/pytest.exe",
            "/usr/local/bin/py.test.exe",
        ):
            self.assertFalse(
                _should_autostart_cleanup_thread([launcher, "dashboard"], {})
            )
        self.assertFalse(
            _should_autostart_cleanup_thread(
                ["/venv/lib/python3.14/site-packages/pytest/__main__.py", "dashboard"],
                {},
            )
        )

    def test_python_dash_m_server_modules_and_django_module(self):
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["/venv/lib/python3.14/site-packages/waitress/__main__.py", "--listen=127.0.0.1:8080", "wsgi:app"],
                {},
            )
        )
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["/venv/lib/python3.14/site-packages/gunicorn/__main__.py", "wsgi:app"],
                {},
            )
        )
        # `python -m django ...` still follows management-command rules.
        django_main = "/venv/lib/python3.14/site-packages/django/__main__.py"
        self.assertFalse(_should_autostart_cleanup_thread([django_main, "migrate"], {}))
        self.assertFalse(_should_autostart_cleanup_thread([django_main, "test"], {}))
        self.assertTrue(
            _should_autostart_cleanup_thread(
                [django_main, "runserver"], {"RUN_MAIN": "true"}
            )
        )

    def test_runserver_autoreload_and_one_off_commands(self):
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["manage.py", "runserver"], {"RUN_MAIN": "true"}
            )
        )
        self.assertFalse(
            _should_autostart_cleanup_thread(
                ["manage.py", "runserver"], {"RUN_MAIN": "false"}
            )
        )
        self.assertFalse(
            _should_autostart_cleanup_thread(["manage.py", "runserver"], {})
        )
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["manage.py", "runserver", "--noreload"], {}
            )
        )
        for sub in ("migrate", "makemigrations", "shell", "cleanup_dead_rows", "check"):
            self.assertFalse(
                _should_autostart_cleanup_thread(["manage.py", sub], {})
            )
        self.assertFalse(
            _should_autostart_cleanup_thread(["django-admin", "migrate"], {})
        )
        self.assertTrue(_should_autostart_cleanup_thread(["wsgi.py"], {}))
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["waitress-serve", "cr_process_automation.wsgi:application"], {}
            )
        )
