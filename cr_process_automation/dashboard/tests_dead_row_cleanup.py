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

from dashboard.apps import (
    _run_scheduled_cleanup_once,
    _should_autostart_cleanup_thread,
    should_run_cleanup,
    start_dead_row_cleanup_thread,
)
from dashboard.models import MasterCRDatabase, SelectedDateTable
from dashboard.utils.dead_row_cleanup import (
    cleanup_dead_rows,
    default_state_path,
    read_last_success,
    write_last_success,
)


class DeadRowCleanupTests(TestCase):
    def setUp(self):
        self._sno = 0
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs_dir = Path(self.tmp.name)
        self.state_path = self.logs_dir / "dead_row_cleanup_state.json"
        self._override = override_settings(LOGS_DIR=self.logs_dir)
        self._override.enable()
        self.addCleanup(self._override.disable)

    def _seed(self, model, specs):
        """Insert rows without CoW save hooks, then set exact flags/timestamps.

        Each spec supports: cr_no, version (default 1), is_active (default True),
        age_days (default 0, for both created_at and updated_at), and optional
        created_at / updated_at / parent_reference_id overrides.
        Returns PKs in the same order as ``specs``.
        """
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
                    # Insert inactive first to avoid partial unique conflicts.
                    is_active=False,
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
        m1, m2, m3, m_active, m_solo, m_solo_active = self._seed(
            MasterCRDatabase,
            [
                {"cr_no": "M-OLD", "version": 1, "is_active": False, "age_days": 30},
                {"cr_no": "M-OLD", "version": 2, "is_active": False, "age_days": 20},
                {"cr_no": "M-OLD", "version": 3, "is_active": False, "age_days": 15},
                {"cr_no": "M-OLD", "version": 4, "is_active": True, "age_days": 15},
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
        self.assertNotIn(m1, remaining_m)
        self.assertNotIn(m2, remaining_m)
        self.assertTrue({m3, m_active, m_solo, m_solo_active}.issubset(remaining_m))

        remaining_s = set(
            SelectedDateTable.objects.using("default")
            .filter(cr_no__in=["S-OLD"])
            .values_list("pk", flat=True)
        )
        self.assertEqual(remaining_s, {s2, s_active})
        self.assertNotIn(s1, remaining_s)

        m_stats = summary["models"]["MasterCRDatabase"]
        self.assertEqual(m_stats["scanned"], 4)
        self.assertEqual(m_stats["deleted"], 2)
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

    def test_batch_size_respected(self):
        pks = self._seed(
            MasterCRDatabase,
            [
                {
                    "cr_no": "M-BATCH",
                    "version": i + 1,
                    "is_active": False,
                    "age_days": 30,
                }
                for i in range(8)
            ],
        )
        # 8 candidates, latest inactive (v8) protected -> 7 eligible, batch_size=2
        # -> DELETE batches of [2, 2, 2, 1] = exactly 4 DELETE statements.
        with CaptureQueriesContext(connections["default"]) as ctx:
            summary = cleanup_dead_rows(
                older_than_days=7, batch_size=2, keep_latest_inactive=True
            )

        deletes = [
            q["sql"]
            for q in ctx.captured_queries
            if q["sql"].lstrip().upper().startswith("DELETE")
        ]
        self.assertEqual(len(deletes), 4)
        self.assertEqual(summary["models"]["MasterCRDatabase"]["deleted"], 7)
        remaining = set(
            MasterCRDatabase.objects.using("default")
            .filter(pk__in=pks)
            .values_list("pk", flat=True)
        )
        self.assertEqual(remaining, {pks[-1]})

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
        # updated_at (age since last update / deactivation), not created_at, governs age.
        self.assertEqual(remaining, {young, active_young})
        self.assertEqual(summary["models"]["MasterCRDatabase"]["deleted"], 1)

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
        # New version gets fresh timestamps; old row's updated_at marks deactivation.
        self.assertGreater(new_row.created_at, now - timedelta(minutes=1))
        self.assertGreater(old_row.updated_at, now - timedelta(minutes=1))
        self.assertLess(old_row.created_at, now - timedelta(days=29))

        # Just-deactivated row is younger than 7 days by updated_at -> not deleted.
        cleanup_dead_rows(older_than_days=7)
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=old_pk).exists()
        )
        self.assertTrue(
            MasterCRDatabase.objects.using("default").filter(pk=new_row.pk).exists()
        )

    def test_should_run_cleanup_scheduling_logic(self):
        now = timezone.now()
        # Never run before (missing file) -> due.
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))

        # Exactly 7 days ago and after 7 days -> due (>= retention_days).
        write_last_success(self.state_path, now - timedelta(days=7))
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))
        write_last_success(self.state_path, now - timedelta(days=8))
        self.assertTrue(should_run_cleanup(self.state_path, now, 7))

        # Before 7 days -> not due.
        write_last_success(self.state_path, now - timedelta(days=6, hours=23))
        self.assertFalse(should_run_cleanup(self.state_path, now, 7))
        write_last_success(self.state_path, now - timedelta(days=1))
        self.assertFalse(should_run_cleanup(self.state_path, now, 7))
        self.assertTrue(should_run_cleanup(self.state_path, now, 1))

        # Naive datetime input never raises when stored value is aware.
        self.assertIsInstance(should_run_cleanup(self.state_path, now.replace(tzinfo=None), 7), bool)

        # Corrupt JSON treated as never run (due), never raises.
        self.state_path.write_text("{not valid json", encoding="utf-8")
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
            json.loads(self.state_path.read_text(encoding="utf-8")).keys(),
            {"last_success_at"},
        )
        self.assertIsNotNone(read_last_success(self.state_path))
        # Recent successful run means scheduled cleanup is no longer due.
        self.assertFalse(should_run_cleanup(self.state_path, timezone.now(), 7))

    def test_scheduled_run_once_respects_state_and_creates_dirs(self):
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
            self.assertTrue(_run_scheduled_cleanup_once())
            self.assertTrue((nested_logs / "dead_row_cleanup_state.json").exists())
            self.assertFalse(
                MasterCRDatabase.objects.using("default").filter(pk=pks[0]).exists()
            )
            self.assertTrue(
                MasterCRDatabase.objects.using("default").filter(pk=pks[1]).exists()
            )
            # Second immediate check is not due because last success < 7 days ago.
            self.assertFalse(_run_scheduled_cleanup_once())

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
        self.assertFalse(
            _should_autostart_cleanup_thread(["pytest", "dashboard"], {})
        )

    def test_runserver_autoreload_and_one_off_commands(self):
        # Child (RUN_MAIN=true) starts; reloader parent does not.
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
        # Explicit --noreload runs a single server process.
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["manage.py", "runserver", "--noreload"], {}
            )
        )
        # Schema / shell / ad-hoc commands never spawn the daemon.
        for sub in ("migrate", "makemigrations", "shell", "cleanup_dead_rows", "check"):
            self.assertFalse(
                _should_autostart_cleanup_thread(["manage.py", sub], {})
            )
        # Production WSGI / waitress entrypoint defaults to enabled.
        self.assertTrue(_should_autostart_cleanup_thread(["wsgi.py"], {}))
        self.assertTrue(
            _should_autostart_cleanup_thread(
                ["waitress-serve", "cr_process_automation.wsgi:application"], {}
            )
        )
