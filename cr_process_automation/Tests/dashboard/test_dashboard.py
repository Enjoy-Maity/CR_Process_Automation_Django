import json
import os
import threading
import tempfile
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZipFile, is_zipfile

import pandas as pd

from db_backend import POSTGRESQL, SQLITE, normalise_backend, resolve_backend
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from dashboard import views
from dashboard.apps import reconcile_stale_task_runs
from dashboard.Night_Execution import views as night_views
from dashboard.Region_CRs import views as region_views
from dashboard.exceptions import CustomException
from dashboard.forms import PasswordAuthForm, TwoFactorAuthForm, ChangePasswordForm
from dashboard.middleware import SessionIdleTimeoutMiddleware
from dashboard.task_modules.cr_hygiene_checks import tasks as task2
from dashboard.task_modules.dependencies import playwright_common_methods_ as pcm
from dashboard.utils import consolidated_downloads, region_paths, region_status
from dashboard.utils.niam_region import region_from_node_text
from dashboard.utils.selected_regions import (
    effective_regions,
    get_selected_regions,
    region_is_selected,
    set_selected_regions,
)
from dashboard.utils.task_runtime import RUN_REGISTRY


class AuthRoutingTests(SimpleTestCase):
    """Regression tests for concurrent ITSM password/OTP handling."""

    def tearDown(self):
        RUN_REGISTRY.clear("auth-test-user-1", 991)
        RUN_REGISTRY.clear("auth-test-user-2", 991)

    def test_run_key_routes_submission_to_exact_run(self):
        first = RUN_REGISTRY.begin("auth-test-user-1", 991)
        second = RUN_REGISTRY.begin("auth-test-user-2", 991)

        self.assertIs(
            RUN_REGISTRY.get("auth-test-user-1", 991, first["run_key"]), first
        )
        self.assertIsNone(
            RUN_REGISTRY.get("auth-test-user-1", 991, second["run_key"])
        )
        self.assertIsNone(
            RUN_REGISTRY.get("auth-test-user-2", 991, first["run_key"])
        )

    def test_each_run_gets_its_own_events(self):
        first = RUN_REGISTRY.begin("auth-test-user-1", 991)
        second = RUN_REGISTRY.begin("auth-test-user-1", 991)

        self.assertNotEqual(first["run_key"], second["run_key"])
        self.assertIsNot(first["pwd_event"], second["pwd_event"])
        self.assertIsNot(first["otp_event"], second["otp_event"])

    def test_auth_forms_require_run_key(self):
        self.assertFalse(TwoFactorAuthForm({
            "task_id": "1", "two_factor_code": "123456"
        }).is_valid())
        self.assertTrue(TwoFactorAuthForm({
            "task_id": "1", "two_factor_code": "123456", "run_key": "abc"
        }).is_valid())
        self.assertFalse(PasswordAuthForm({
            "task_id": "1", "password": "secret"
        }).is_valid())

    def test_itsm_session_file_is_scoped_to_run_key(self):
        with tempfile.TemporaryDirectory() as root:
            legacy = os.path.join(root, "itsm_session_file.json")
            with patch.dict(
                os.environ,
                {"PROJECT_ROOT": root, "ITSM_SESSION_FILE": legacy},
            ):
                self.assertEqual(pcm.get_itsm_session_file_path({}), legacy)
                self.assertEqual(
                    pcm.get_itsm_session_file_path("abc-123"),
                    os.path.join(root, "itsm_session_abc-123.json"),
                )
                self.assertEqual(
                    pcm.get_itsm_session_file_path({"run_key": "bad/key!123"}),
                    os.path.join(root, "itsm_session_badkey123.json"),
                )


class ItsmAccountLockTests(SimpleTestCase):
    """One BMC Remedy session may only be used by one run at a time."""

    def test_same_account_is_serialised(self):
        order = []
        first_has_lock = threading.Event()
        second_attempting = threading.Event()
        release_first = threading.Event()

        def first():
            with pcm.itsm_account_lock("Shared.User@Example.com"):
                order.append("first-enter")
                first_has_lock.set()
                release_first.wait(5)
                order.append("first-exit")

        def second():
            first_has_lock.wait(5)
            second_attempting.set()
            with pcm.itsm_account_lock("shared.user@example.com"):
                order.append("second-enter")

        first_thread = threading.Thread(target=first)
        second_thread = threading.Thread(target=second)
        first_thread.start()
        second_thread.start()

        self.assertTrue(second_attempting.wait(5))
        time.sleep(0.1)
        self.assertEqual(order, ["first-enter"])

        release_first.set()
        first_thread.join(5)
        second_thread.join(5)
        self.assertEqual(order, ["first-enter", "first-exit", "second-enter"])

    def test_itsm_session_lost_detects_closed_page_and_microsoft_redirect(self):
        page = MagicMock()
        page.is_closed.return_value = True
        self.assertTrue(pcm.itsm_session_lost(page))

        page.is_closed.return_value = False
        page.url = "https://login.microsoftonline.com/common/oauth2/authorize"
        self.assertTrue(pcm.itsm_session_lost(page))

        page.url = "https://ticketing-in.example.com/arsys/forms/change"
        self.assertFalse(pcm.itsm_session_lost(page))

    def test_different_accounts_do_not_block_each_other(self):
        barrier = threading.Barrier(2)
        errors = []

        def worker(email):
            try:
                with pcm.itsm_account_lock(email):
                    barrier.wait(5)
            except Exception as exc:  # BrokenBarrierError means the lock blocked
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(email,))
            for email in ("first@example.com", "second@example.com")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual(errors, [])


class RunRegistryAtomicityTests(SimpleTestCase):
    """Starting the same (user, task) twice must not replace the live run."""

    USER_ID = 9941
    TASK_ID = 2

    def tearDown(self):
        RUN_REGISTRY.clear(self.USER_ID, self.TASK_ID)

    def test_begin_if_idle_rejects_second_active_run(self):
        first = RUN_REGISTRY.begin_if_idle(self.USER_ID, self.TASK_ID, {"Running"})
        self.assertIsNotNone(first)
        self.assertEqual(first["status"], "Running")

        self.assertIsNone(
            RUN_REGISTRY.begin_if_idle(self.USER_ID, self.TASK_ID, {"Running"})
        )

        first["status"] = "Completed"
        second = RUN_REGISTRY.begin_if_idle(self.USER_ID, self.TASK_ID, {"Running"})
        self.assertIsNotNone(second)
        self.assertIsNot(first, second)


class SummaryWorkbookRecoveryTests(SimpleTestCase):
    """A crashed run must not poison the next run's status workbook."""

    def test_corrupt_summary_is_moved_aside_and_recreated(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "status.xlsx")
            with open(path, "wb") as handle:
                handle.write(b"not an xlsx")

            writer = task2._open_summary_writer(path)
            try:
                pd.DataFrame({"A": [1]}).to_excel(
                    writer, sheet_name="Sheet1", index=False
                )
            finally:
                writer.close()

            self.assertTrue(os.path.isfile(path))
            self.assertTrue(is_zipfile(path))
            backups = [
                name for name in os.listdir(root) if ".corrupt-" in name
            ]
            self.assertEqual(len(backups), 1)


class Task2BatchIsolationTests(SimpleTestCase):
    """A failed ITSM batch must not skip the remaining batches or leak login."""

    def test_batches_run_sequentially_and_continue_after_failure(self):
        calls = []
        worker_threads = set()

        def fake_batch_worker(batch, session_file=None):
            worker_threads.add(threading.get_ident())
            calls.append(("start", tuple(batch)))
            if batch[0] == "CRQ-1":
                raise RuntimeError("read-only search box")
            calls.append(("done", tuple(batch)))

        logs = []
        runtime = {"run_key": "task2-test-run", "status": "Running"}
        task = {"name": "CR Hygiene Checks (Non-BPMS)"}
        df = pd.DataFrame({"CR No": ["CRQ-1", "CRQ-2", "CRQ-3"]})

        task2.glogs = Queue()
        try:
            with (
                patch.object(
                    task2.pcm,
                    "get_itsm_session_file_path",
                    return_value=os.path.join(
                        tempfile.gettempdir(), "task2-test-session.json"
                    ),
                ),
                patch.object(
                    task2.pcm,
                    "session_maker",
                    side_effect=lambda logs, *args, **kwargs: (True, logs),
                ),
                patch.object(task2.pcm, "session_breaker") as breaker,
                patch.object(
                    task2, "itsm_thread_task", side_effect=fake_batch_worker
                ),
                patch.object(
                    task2.bm,
                    "main_method",
                    return_value=(
                        True,
                        [["CRQ-1"], ["CRQ-2"], ["CRQ-3"]],
                        logs,
                    ),
                ),
            ):
                with self.assertRaises(CustomException) as raised:
                    task2.itsm_job_starter(
                        df, runtime, logs, lambda: "now", "user@example.com", task
                    )
        finally:
            task2.glogs = None

        self.assertEqual(raised.exception.title, "ITSM Batch Failed")
        self.assertEqual(
            calls,
            [
                ("start", ("CRQ-1",)),
                ("start", ("CRQ-2",)),
                ("done", ("CRQ-2",)),
                ("start", ("CRQ-3",)),
                ("done", ("CRQ-3",)),
            ],
        )
        self.assertEqual(len(worker_threads), 1)
        breaker.assert_called_once_with(runtime=runtime)


class ConcurrentAuthSubmissionTests(SimpleTestCase):
    """Two simultaneous users must never cross-submit password/OTP secrets."""

    TASK_ID = 1
    FIRST_USER_ID = 9911
    SECOND_USER_ID = 9912

    def setUp(self):
        self.factory = RequestFactory()
        self.first_run = RUN_REGISTRY.begin(self.FIRST_USER_ID, self.TASK_ID)
        self.second_run = RUN_REGISTRY.begin(self.SECOND_USER_ID, self.TASK_ID)
        for runtime in (self.first_run, self.second_run):
            runtime["otp_required"] = True
            runtime["password_required"] = True

    def tearDown(self):
        RUN_REGISTRY.clear(self.FIRST_USER_ID, self.TASK_ID)
        RUN_REGISTRY.clear(self.SECOND_USER_ID, self.TASK_ID)

    def _post(self, view, user_id, path, data):
        request = self.factory.post(path, data)
        request.user = SimpleNamespace(id=user_id, is_authenticated=True)
        return view(request, self.TASK_ID)

    def test_two_users_can_submit_their_own_otp(self):
        path = f"/api/task/submit-otp/{self.TASK_ID}/"
        first = self._post(views.submit_otp, self.FIRST_USER_ID, path, {
            "otp": "111111", "run_key": self.first_run["run_key"]
        })
        second = self._post(views.submit_otp, self.SECOND_USER_ID, path, {
            "otp": "222222", "run_key": self.second_run["run_key"]
        })

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.first_run["otp"], "111111")
        self.assertEqual(self.second_run["otp"], "222222")
        self.assertTrue(self.first_run["otp_event"].is_set())
        self.assertTrue(self.second_run["otp_event"].is_set())

    def test_two_users_can_submit_their_own_password(self):
        path = f"/api/task/submit-password/{self.TASK_ID}/"
        first = self._post(views.submit_password, self.FIRST_USER_ID, path, {
            "password": "first-secret", "run_key": self.first_run["run_key"]
        })
        second = self._post(views.submit_password, self.SECOND_USER_ID, path, {
            "password": "second-secret", "run_key": self.second_run["run_key"]
        })

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.first_run["password"], "first-secret")
        self.assertEqual(self.second_run["password"], "second-secret")
        self.assertTrue(self.first_run["pwd_event"].is_set())
        self.assertTrue(self.second_run["pwd_event"].is_set())

    def test_other_users_run_key_is_rejected(self):
        path = f"/api/task/submit-otp/{self.TASK_ID}/"
        response = self._post(views.submit_otp, self.FIRST_USER_ID, path, {
            "otp": "333333", "run_key": self.second_run["run_key"]
        })

        self.assertEqual(response.status_code, 404)
        self.assertIsNone(self.first_run["otp"])
        self.assertFalse(self.first_run["otp_event"].is_set())


class NightAuthOwnershipTests(SimpleTestCase):
    """Night Execution auth jobs must only be changed by their owner."""

    JOB_ID = "night-auth-test-job"

    def setUp(self):
        self.runtime = {
            "run_key": self.JOB_ID,
            "user_id": 8001,
            "otp_required": True,
            "otp": None,
            "otp_event": Event(),
        }
        with night_views._JOBS_LOCK:
            night_views._JOBS[self.JOB_ID] = {
                "runtime": self.runtime,
                "logs": [],
                "payload": None,
                "done": False,
            }

    def tearDown(self):
        with night_views._JOBS_LOCK:
            night_views._JOBS.pop(self.JOB_ID, None)

    def test_other_user_cannot_submit_night_otp(self):
        request = RequestFactory().post(
            "/night-execution/submit-otp/",
            data=json.dumps({"job_id": self.JOB_ID, "otp": "123456"}),
            content_type="application/json",
        )
        request.user = SimpleNamespace(id=8002, is_authenticated=True)

        response = night_views.submit_night_otp(request)

        self.assertEqual(response.status_code, 404)
        self.assertIsNone(self.runtime["otp"])
        self.assertFalse(self.runtime["otp_event"].is_set())


class SelectedRegionTests(SimpleTestCase):
    """Persistent selection is a session fact, not a lock or browser cache."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(id=9101, is_authenticated=True, role="Validator")

    def _request(self, method, data=None, content_type=None):
        request = self.factory.generic(
            method, "/api/region-selection/", data=data, content_type=content_type
        )
        request.user = self.user
        request.session = {"selected_regions": ["north"]}
        return request

    def test_post_replaces_exact_selection(self):
        request = self._request(
            "POST",
            data=json.dumps({"regions": ["west", "east", "invalid"]}),
            content_type="application/json",
        )

        response = views.region_selection(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content)["regions"], ["west", "east"]
        )
        self.assertEqual(request.session["selected_regions"], ["west", "east"])

    def test_unchecking_every_region_clears_selection(self):
        request = self._request(
            "POST",
            data=json.dumps({"regions": []}),
            content_type="application/json",
        )

        views.region_selection(request)

        self.assertEqual(request.session["selected_regions"], [])

    def test_effective_regions_cannot_be_widened_by_query_string(self):
        request = self._request("GET")
        set_selected_regions(request, ["north", "west"])

        self.assertEqual(
            effective_regions(request, "north,south"), ["north"]
        )
        self.assertEqual(get_selected_regions(request), ["north", "west"])
        self.assertTrue(region_is_selected(request, "west"))
        self.assertFalse(region_is_selected(request, "south"))

    def test_idle_timeout_clears_locks_and_flushes_session(self):
        request = self.factory.get("/cr-planning/")
        request.user = SimpleNamespace(id=9102, is_authenticated=True)
        request.session = {
            "last_activity": (
                timezone.now() - timedelta(hours=2)
            ).isoformat(),
            "selected_regions": ["north"],
        }
        middleware = SessionIdleTimeoutMiddleware(lambda req: None)

        def fake_logout(req):
            req.user = SimpleNamespace(is_authenticated=False)
            req.session = {}

        with patch("dashboard.middleware.logout", side_effect=fake_logout), \
                patch("dashboard.middleware.RUN_REGISTRY.clear_all_for_user") as clear, \
                patch("dashboard.models.RegionLock") as lock_model:
            middleware(request)

        clear.assert_called_once_with(9102)
        lock_model.objects.using.assert_called_once_with("default")
        lock_model.objects.using.return_value.filter.return_value.delete\
            .assert_called_once_with()
        self.assertEqual(request.session, {})
        self.assertFalse(request.user.is_authenticated)


class NiamRegionDerivationTests(SimpleTestCase):
    def test_node_prefixes_map_to_expected_regions(self):
        self.assertEqual(region_from_node_text("MAH/MHNA2/MUM/MUC"), "west")
        self.assertEqual(region_from_node_text("AP/TNS/KER/KK/CH"), "south")
        self.assertEqual(region_from_node_text("WB/KO/NE"), "east")
        self.assertEqual(region_from_node_text("UWN/UPW/UPE/DL/GGN"), "north")

    def test_mixed_or_unknown_nodes_are_not_guessed(self):
        self.assertEqual(region_from_node_text("MAH/KOL"), "")
        self.assertEqual(region_from_node_text("UNKNOWN-123"), "")

    def test_cr_region_is_used_when_node_text_is_missing(self):
        row = SimpleNamespace(
            node_details="", sr_or_change_number="CR0001"
        )
        with patch("dashboard.models.MasterCRDatabase") as master, \
                patch("dashboard.models.SelectedDateTable"):
            master.objects.using.return_value.filter.return_value\
                .values_list.return_value.first.return_value = "North"

            from dashboard.utils.niam_region import region_for_niam_row

            self.assertEqual(region_for_niam_row(row), "north")


class RegionReadOnlyEnforcementTests(SimpleTestCase):
    """Server-side gates reject edits even if the browser is bypassed."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(id=9201, is_authenticated=True, role="Validator")

    def test_region_cr_save_rejects_unselected_row(self):
        request = self.factory.post(
            "/region-crs/save/",
            data=json.dumps({
                "changes": [{"id": 7, "fields": {"activity_status": "Completed"}}]
            }),
            content_type="application/json",
        )
        request.user = self.user
        request.session = {"selected_regions": ["north"]}
        active_row = SimpleNamespace(pk=7, region="east", circle="WB")

        with patch.object(region_views, "_user_can_edit_region_crs", return_value=True), \
                patch.object(region_views.transaction, "atomic", return_value=nullcontext()), \
                patch("dashboard.views._locked_by_others", return_value=[]), \
                patch.object(region_views.MasterCRDatabase, "objects") as objects:
            objects.using.return_value.select_for_update.return_value\
                .filter.return_value.first.return_value = active_row
            response = region_views.save_region_cr_details(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("unselected region", body["errors"][0]["message"])

    def test_region_cr_save_rejects_row_locked_by_another_user(self):
        request = self.factory.post(
            "/region-crs/save/",
            data=json.dumps({
                "changes": [{"id": 8, "fields": {"activity_status": "Completed"}}]
            }),
            content_type="application/json",
        )
        request.user = self.user
        request.session = {"selected_regions": ["north"]}
        active_row = SimpleNamespace(pk=8, region="north", circle="DL")

        with patch.object(region_views, "_user_can_edit_region_crs", return_value=True), \
                patch.object(region_views.transaction, "atomic", return_value=nullcontext()), \
                patch(
                    "dashboard.views._locked_by_others",
                    return_value=[{"region": "north", "locked_by": "Karan"}],
                ), \
                patch.object(region_views.MasterCRDatabase, "objects") as objects:
            objects.using.return_value.select_for_update.return_value\
                .filter.return_value.first.return_value = active_row
            response = region_views.save_region_cr_details(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("locked by Karan", body["errors"][0]["message"])

    def test_region_cr_save_allows_unassigned_row_without_selection(self):
        request = self.factory.post(
            "/region-crs/save/",
            data=json.dumps({
                "changes": [{
                    "id": 9,
                    "fields": {"region": "north", "circle": "DL"},
                }]
            }),
            content_type="application/json",
        )
        request.user = SimpleNamespace(
            id=9202, is_authenticated=True, role="Validator"
        )
        request.session = {}
        active_row = SimpleNamespace(
            pk=9,
            region="",
            circle="",
            cr_no="CR0009",
            niam_ticket_required="No",
            execution_date=None,
        )
        new_row = SimpleNamespace(
            pk=None,
            id=None,
            is_active=True,
            cr_no="CR0009",
            niam_ticket_required="No",
            execution_date=None,
            save=MagicMock(),
        )

        with patch.object(
            region_views, "_user_can_edit_region_crs", return_value=False
        ), patch.object(
            region_views.transaction, "atomic", return_value=nullcontext()
        ), patch(
            "dashboard.views._locked_by_others", return_value=[]
        ), patch(
            "dashboard.Region_CRs.views.copy.deepcopy", return_value=new_row
        ), patch.object(
            region_views, "_trigger_replica_sync_on_commit"
        ) as sync, patch.object(region_views.MasterCRDatabase, "objects") as objects:
            objects.using.return_value.select_for_update.return_value\
                .filter.return_value.first.return_value = active_row
            objects.using.return_value.filter.return_value.update\
                .return_value = 1
            response = region_views.save_region_cr_details(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        new_row.save.assert_called_once()
        sync.assert_called_once()

    def test_region_cr_save_allows_partially_assigned_row_for_any_user(self):
        request = self.factory.post(
            "/region-crs/save/",
            data=json.dumps({
                "changes": [{"id": 10, "fields": {"circle": "DL"}}]
            }),
            content_type="application/json",
        )
        request.user = SimpleNamespace(
            id=9203, is_authenticated=True, role="Validator"
        )
        request.session = {}
        active_row = SimpleNamespace(
            pk=10,
            region="north",
            circle="",
            cr_no="CR0010",
            niam_ticket_required="No",
            execution_date=None,
        )
        new_row = SimpleNamespace(
            pk=None,
            id=None,
            is_active=True,
            cr_no="CR0010",
            niam_ticket_required="No",
            execution_date=None,
            save=MagicMock(),
        )

        with patch.object(
            region_views, "_user_can_edit_region_crs", return_value=False
        ), patch.object(
            region_views.transaction, "atomic", return_value=nullcontext()
        ), patch(
            "dashboard.views._locked_by_others",
            return_value=[{"region": "north", "locked_by": "Karan"}],
        ), patch(
            "dashboard.Region_CRs.views.copy.deepcopy", return_value=new_row
        ), patch.object(
            region_views, "_trigger_replica_sync_on_commit"
        ), patch.object(region_views.MasterCRDatabase, "objects") as objects:
            objects.using.return_value.select_for_update.return_value\
                .filter.return_value.first.return_value = active_row
            objects.using.return_value.filter.return_value.update\
                .return_value = 1
            response = region_views.save_region_cr_details(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(body["ok"])
        new_row.save.assert_called_once()

    def test_region_cr_save_rejects_assigned_row_for_non_role_user(self):
        request = self.factory.post(
            "/region-crs/save/",
            data=json.dumps({
                "changes": [{"id": 11, "fields": {"activity_status": "Completed"}}]
            }),
            content_type="application/json",
        )
        request.user = SimpleNamespace(
            id=9204, is_authenticated=True, role="Validator"
        )
        request.session = {}
        active_row = SimpleNamespace(pk=11, region="north", circle="DL")

        with patch.object(
            region_views, "_user_can_edit_region_crs", return_value=False
        ), patch.object(
            region_views.transaction, "atomic", return_value=nullcontext()
        ), patch(
            "dashboard.views._locked_by_others", return_value=[]
        ), patch.object(region_views.MasterCRDatabase, "objects") as objects:
            objects.using.return_value.select_for_update.return_value\
                .filter.return_value.first.return_value = active_row
            response = region_views.save_region_cr_details(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("region and circle", body["errors"][0]["message"])

    def test_niam_save_rejects_unselected_row(self):
        request = self.factory.post(
            "/niam/save/",
            data=json.dumps({
                "date": "2026-11-27",
                "rows": [{"id": 12, "access_type": "READWRITE"}],
            }),
            content_type="application/json",
        )
        request.user = self.user
        request.session = {"selected_regions": ["north"]}

        with patch(
            "dashboard.Region_CRs.views._user_can_edit_region_crs",
            return_value=True,
        ), patch(
            "dashboard.task_modules.dependencies.extra_dependencies.niam_dropdown_options",
            return_value={},
        ), patch(
            "dashboard.views.region_for_niam_row", return_value="east"
        ), patch(
            "dashboard.views._locked_by_others", return_value=[]
        ), patch("dashboard.models.NIAMTicketGenerationTable.objects") as objects:
            objects.filter.return_value = [
                SimpleNamespace(pk=12, sr_or_change_number="CR0001")
            ]
            response = views.save_niam_template_changes(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("unselected region", body["errors"][0]["message"])

    def test_niam_save_rejects_row_locked_by_another_user(self):
        request = self.factory.post(
            "/niam/save/",
            data=json.dumps({
                "date": "2026-11-27",
                "rows": [{"id": 13, "access_type": "READWRITE"}],
            }),
            content_type="application/json",
        )
        request.user = self.user
        request.session = {"selected_regions": ["north"]}
        stored_row = SimpleNamespace(
            pk=13,
            sr_or_change_number="CR0001",
            request_ip="",
            requested_for_email="",
            activity_name="",
            project_name="",
            request_for="",
            domain="",
            access_type="",
        )

        with patch(
            "dashboard.Region_CRs.views._user_can_edit_region_crs",
            return_value=True,
        ), patch(
            "dashboard.task_modules.dependencies.extra_dependencies.niam_dropdown_options",
            return_value={},
        ), patch(
            "dashboard.views.region_for_niam_row", return_value="north"
        ), patch(
            "dashboard.views._locked_by_others",
            return_value=[{"region": "north", "locked_by": "Karan"}],
        ), patch("dashboard.models.NIAMTicketGenerationTable.objects") as objects:
            objects.using.return_value.filter.return_value = [stored_row]
            response = views.save_niam_template_changes(request)

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("locked by Karan", body["errors"][0]["message"])


class DatabaseBackendSelectionTests(SimpleTestCase):
    def test_backend_aliases_are_normalised(self):
        self.assertEqual(normalise_backend("sqlite3"), SQLITE)
        self.assertEqual(normalise_backend("PG"), POSTGRESQL)
        self.assertEqual(normalise_backend(""), "auto")

    @patch.dict(os.environ, {"DB_BACKEND": "sqlite"}, clear=False)
    def test_explicit_sqlite_never_probes_docker(self):
        with patch("db_backend.docker_engine_running") as probe:
            self.assertEqual(resolve_backend(), SQLITE)
        probe.assert_not_called()

    @patch.dict(os.environ, {"DB_BACKEND": "postgresql"}, clear=False)
    def test_explicit_postgresql_never_probes_docker(self):
        with patch("db_backend.docker_engine_running") as probe:
            self.assertEqual(resolve_backend(), POSTGRESQL)
        probe.assert_not_called()

    @patch.dict(os.environ, {"DB_BACKEND": "auto"}, clear=False)
    def test_auto_follows_docker_engine_probe(self):
        with patch("db_backend.docker_engine_running", return_value=True):
            self.assertEqual(resolve_backend(), POSTGRESQL)
        with patch("db_backend.docker_engine_running", return_value=False):
            self.assertEqual(resolve_backend(), SQLITE)


class TaskLogAsyncSafetyTests(SimpleTestCase):
    def test_log_write_runs_outside_the_calling_thread(self):
        writer_threads = []

        with patch.object(views.TaskLog.objects, "using") as using:
            using.return_value.create.side_effect = (
                lambda **kwargs: writer_threads.append(threading.get_ident())
            )
            views._persist_user_log({"task_run_id": 42}, "worker log")

        self.assertEqual(len(writer_threads), 1)
        self.assertNotEqual(writer_threads[0], threading.get_ident())


class DownloadTaskOutputTests(SimpleTestCase):
    """Shared region artefacts must not depend on the downloader's TaskRun."""

    TASK_ID = 1
    USER_ID = 9921

    def setUp(self):
        self.factory = RequestFactory()
        self.runtime = RUN_REGISTRY.begin(self.USER_ID, self.TASK_ID)

    def tearDown(self):
        RUN_REGISTRY.clear(self.USER_ID, self.TASK_ID)

    def _request(self, query=""):
        request = self.factory.get(f"/download/task/{self.TASK_ID}/{query}")
        request.user = SimpleNamespace(
            id=self.USER_ID,
            is_authenticated=True,
            username="download-tester",
        )
        request.session = SimpleNamespace(
            session_key="another-session",
            get=lambda key, default=None: {
                "selected_regions": ["north"]
            }.get(key, default),
        )
        return request

    def test_shared_region_file_download_ignores_stale_run_ownership(self):
        with tempfile.TemporaryDirectory() as root:
            shared_file = os.path.join(root, "shared.csv")
            with open(shared_file, "w", encoding="utf-8") as handle:
                handle.write("cr_no,region\nCR-1,North\n")

            task_runs = MagicMock()
            task_runs.objects.using.return_value.filter.return_value.exists.return_value = False

            with (
                patch("dashboard.views.settings.HOST_DOWNLOAD_FOLDER", root),
                patch("dashboard.views.TaskRun", task_runs),
                patch(
                    "dashboard.views.region_paths.task_output_path",
                    return_value=shared_file,
                ),
                patch(
                    "dashboard.views.region_paths.all_region_files_ready",
                    return_value=True,
                ),
            ):
                response = views.download_task_output(
                    self._request("?date=2026-12-01&regions=north"), self.TASK_ID
                )

            self.assertEqual(response.status_code, 200)
            task_runs.objects.using.assert_not_called()
            response.close()

    def test_private_run_still_requires_matching_task_run(self):
        with tempfile.TemporaryDirectory() as root:
            run_dir = os.path.join(root, "task_runs", self.runtime["run_key"])
            os.makedirs(run_dir, exist_ok=True)
            private_file = os.path.join(run_dir, "private.csv")
            with open(private_file, "w", encoding="utf-8") as handle:
                handle.write("cr_no\nCR-1\n")

            self.runtime.update({
                "download_ready": True,
                "download_name": private_file,
                "regions": ["north"],
                "selected_date": "2026-12-01",
            })

            task_runs = MagicMock()
            task_runs.objects.using.return_value.filter.return_value.exists.return_value = False

            with (
                patch("dashboard.views.settings.MEDIA_ROOT", root),
                patch("dashboard.views.TaskRun", task_runs),
            ):
                response = views.download_task_output(self._request(), self.TASK_ID)

            self.assertEqual(response.status_code, 404)
            self.assertEqual(json.loads(response.content)["title"], "Access Denied")


class StaleTaskRunRecoveryTests(SimpleTestCase):
    """Active TaskRun rows with no live worker must not stay 'Running'."""

    USER_ID = 9931
    TASK_ID = 1

    def tearDown(self):
        RUN_REGISTRY.clear(self.USER_ID, self.TASK_ID)

    def test_closes_abandoned_rows_but_keeps_live_runs(self):
        live = RUN_REGISTRY.begin(self.USER_ID, self.TASK_ID)
        live["status"] = "Running"

        task_runs = MagicMock()
        queryset = task_runs.objects.using.return_value.filter.return_value
        queryset.exclude.return_value.update.return_value = 3

        with patch("dashboard.models.TaskRun", task_runs):
            count = reconcile_stale_task_runs()

        self.assertEqual(count, 3)
        queryset.exclude.assert_called_once()
        self.assertEqual(
            list(queryset.exclude.call_args.kwargs["run_key__in"]),
            [live["run_key"]],
        )
        update_kwargs = queryset.exclude.return_value.update.call_args.kwargs
        self.assertEqual(update_kwargs["status"], "Unsuccessful")
        self.assertIn("restart", update_kwargs["message"].lower())
        self.assertIsNotNone(update_kwargs["completed_at"])

    def test_no_live_runs_excludes_nothing(self):
        task_runs = MagicMock()
        queryset = task_runs.objects.using.return_value.filter.return_value
        queryset.update.return_value = 2

        with patch("dashboard.models.TaskRun", task_runs):
            count = reconcile_stale_task_runs()

        self.assertEqual(count, 2)
        queryset.exclude.assert_not_called()


class CrHistoryDownloadTests(SimpleTestCase):
    """CR History download drops CoW metadata and reuses the red rules."""

    def test_download_drops_cow_metadata_and_highlights_empties(self):
        import io

        from openpyxl import load_workbook

        row = {field: "" for field in region_views.CR_HISTORY_EXPORT_FIELDS}
        row.update({
            "cr_no": "CRQ1",
            "region": "north",
            "planning_status": "Planned",
            "priority": "",
            "risk": "NA",
            "activity_status": "",
            "additional_info": "",
            "execution_date": datetime(2026, 12, 9).date(),
        })
        qs = MagicMock()
        qs.values.return_value = [row]

        request = RequestFactory().get(
            "/download-cr-history/", {"date": "2026-12-08"}
        )
        request.user = SimpleNamespace(is_authenticated=True, username="tester", role="Validator")
        request.session = {"selected_regions": ["north"]}

        with patch.object(
            region_views,
            "_get_cr_history_queryset",
            return_value=(
                qs,
                datetime(2026, 12, 8).date(),
                datetime(2026, 12, 8).date(),
                None,
            ),
        ):
            response = region_views.download_cr_history(request)
            content = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "CR_History_08-Dec-26.xlsx", response["Content-Disposition"]
        )
        ws = load_workbook(io.BytesIO(content))["CR History"]
        headers = [cell.value for cell in ws[1]]
        for removed in (
            "Version", "Parent Reference ID", "version", "parent_reference_id"
        ):
            self.assertNotIn(removed, headers)

        priority_col = headers.index("Priority") + 1
        risk_col = headers.index("Risk") + 1
        status_col = headers.index("Activity Status") + 1
        info_col = headers.index("Additional Info") + 1
        self.assertEqual(
            ws.cell(row=2, column=priority_col).fill.fgColor.rgb, "00FF0000"
        )
        self.assertEqual(
            ws.cell(row=2, column=risk_col).fill.fgColor.rgb, "00FF0000"
        )
        self.assertNotEqual(
            ws.cell(row=2, column=status_col).fill.fgColor.rgb, "00FF0000"
        )
        self.assertNotEqual(
            ws.cell(row=2, column=info_col).fill.fgColor.rgb, "00FF0000"
        )
        response.close()

    def test_range_download_name_lists_the_queried_period(self):
        qs = MagicMock()
        qs.values.return_value = []
        request = RequestFactory().get(
            "/download-cr-history/", {"range": "3m"}
        )
        request.user = SimpleNamespace(is_authenticated=True, username="tester", role="Validator")
        request.session = {"selected_regions": ["north"]}

        with patch.object(
            region_views,
            "_get_cr_history_queryset",
            return_value=(
                qs,
                datetime(2026, 9, 10).date(),
                datetime(2026, 12, 10).date(),
                None,
            ),
        ):
            response = region_views.download_cr_history(request)

        self.assertIn(
            "CR_History_last_3_months_10-Sep-26_to_10-Dec-26.xlsx",
            response["Content-Disposition"],
        )
        response.close()


class ContactUsTests(SimpleTestCase):
    """The Contact Us page lists the PS-CORE team."""

    def test_contact_page_lists_the_team(self):
        request = RequestFactory().get("/contact-us/")
        request.user = SimpleNamespace(is_authenticated=True, username="tester")
        request.session = {"selected_regions": []}
        with patch("dashboard.views._common_context", return_value={}):
            response = views.contact_us_view(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enjoy Maity")
        self.assertContains(response, "enjoy.maity@ericsson.com")
        self.assertContains(response, "Karan Loomba")
        self.assertContains(response, "karan.k.loomba@ericsson.com")


class ChangePasswordTests(SimpleTestCase):
    """Self-service password change validates and persists safely."""

    OLD = "oldpass123"
    NEW = "Newpass456"

    def _user(self):
        return SimpleNamespace(
            is_authenticated=True,
            username="tester",
            email="tester@example.com",
            check_password=lambda value: value == self.OLD,
            set_password=MagicMock(),
            save=MagicMock(),
        )

    def _request(self, payload):
        request = RequestFactory().post(
            "/api/user/update-password/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        request.user = self._user()
        request.session = {}
        return request

    def _data(self, **overrides):
        data = {
            "current_password": self.OLD,
            "new_password": self.NEW,
            "confirm_password": self.NEW,
        }
        data.update(overrides)
        return data

    def test_form_rejects_wrong_current_password(self):
        with patch("dashboard.forms.validate_password"):
            form = ChangePasswordForm(
                data=self._data(current_password="wrong"),
                user=self._user(),
            )
            self.assertFalse(form.is_valid())
            self.assertIn("current_password", form.errors)

    def test_form_rejects_mismatch_and_reused_password(self):
        with patch("dashboard.forms.validate_password"):
            mismatch = ChangePasswordForm(
                data=self._data(confirm_password="Different789"),
                user=self._user(),
            )
            self.assertFalse(mismatch.is_valid())
            self.assertIn("confirm_password", mismatch.errors)

            reused = ChangePasswordForm(
                data=self._data(new_password=self.OLD, confirm_password=self.OLD),
                user=self._user(),
            )
            self.assertFalse(reused.is_valid())
            self.assertIn("new_password", reused.errors)

    def test_form_accepts_a_valid_change(self):
        with patch("dashboard.forms.validate_password") as validator:
            form = ChangePasswordForm(data=self._data(), user=self._user())
            self.assertTrue(form.is_valid(), form.errors)
            validator.assert_called_once()

    def test_view_rejects_wrong_current_password(self):
        request = self._request(self._data(current_password="wrong"))
        with patch("dashboard.forms.validate_password"):
            response = views.update_password(request)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(json.loads(response.content)["ok"])
        request.user.set_password.assert_not_called()

    def test_view_saves_password_and_keeps_the_session(self):
        request = self._request(self._data())
        with (
            patch("dashboard.forms.validate_password"),
            patch("dashboard.views.update_session_auth_hash") as keep_session,
        ):
            response = views.update_password(request)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        request.user.set_password.assert_called_once_with(self.NEW)
        request.user.save.assert_called_once_with(update_fields=["password"])
        keep_session.assert_called_once_with(request, request.user)

    def test_page_renders(self):
        request = RequestFactory().get("/change-password/")
        request.user = SimpleNamespace(is_authenticated=True, username="tester")
        request.session = {"selected_regions": []}
        with patch("dashboard.views._common_context", return_value={}):
            response = views.change_password_view(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Change Password")


class AlertAcknowledgementTests(SimpleTestCase):
    """Dismissing an ITSM alert must clear it for the run, not just the page."""

    USER_ID = 9951
    TASK_ID = 2

    def tearDown(self):
        RUN_REGISTRY.clear(self.USER_ID, self.TASK_ID)

    def test_acknowledging_alert_clears_the_runtime(self):
        runtime = RUN_REGISTRY.begin(self.USER_ID, self.TASK_ID)
        runtime.update({
            "alert_required": True,
            "alert_title": "ITSM sign-in failed",
            "alert_text": "Microsoft rejected the ITSM password",
            "alert_seq": 1,
        })
        request = RequestFactory().post(
            f"/api/task/acknowledge-alert/{self.TASK_ID}/",
            {"run_key": runtime["run_key"]},
        )
        request.user = SimpleNamespace(
            id=self.USER_ID, is_authenticated=True, username="tester"
        )

        response = views.acknowledge_alert(request, self.TASK_ID)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(runtime["alert_required"])
        self.assertEqual(runtime["alert_title"], "")
        self.assertEqual(runtime["alert_text"], "")


class NightExecutionPromptTests(SimpleTestCase):
    """Night Execution jobs expose notice/alert prompts to the iframe layer."""

    USER_ID = 9952

    def setUp(self):
        from dashboard.Night_Execution import views as night_views

        self.night_views = night_views
        self.job_id = night_views._new_job(user_id=self.USER_ID)
        self.job = night_views._get_job(self.job_id)

    def tearDown(self):
        with self.night_views._JOBS_LOCK:
            self.night_views._JOBS.pop(self.job_id, None)

    def _request(self, path, method="get", data=None):
        factory = RequestFactory()
        request = (
            factory.post(path, data or {})
            if method == "post"
            else factory.get(path)
        )
        request.user = SimpleNamespace(
            id=self.USER_ID, is_authenticated=True, username="tester"
        )
        return request

    def test_result_exposes_notice_and_alert_fields(self):
        self.job["runtime"].update({
            "notice_required": True,
            "notice_text": "123456",
            "alert_required": True,
            "alert_title": "ITSM sign-in failed",
            "alert_text": "Microsoft rejected the ITSM password",
            "alert_seq": 2,
        })

        response = self.night_views.night_cr_status_result(
            self._request(f"/night-execution/status-result/?job_id={self.job_id}")
        )

        body = json.loads(response.content)
        self.assertTrue(body["notice_required"])
        self.assertEqual(body["notice_text"], "123456")
        self.assertTrue(body["alert_required"])
        self.assertEqual(body["alert_title"], "ITSM sign-in failed")
        self.assertEqual(body["alert_seq"], 2)

    def test_acknowledging_alert_clears_the_job(self):
        self.job["runtime"].update({
            "alert_required": True,
            "alert_title": "ITSM sign-in failed",
            "alert_text": "wrong password",
        })
        request = self._request(
            "/night-execution/acknowledge-alert/",
            "post",
            {"job_id": self.job_id},
        )

        response = self.night_views.night_acknowledge_alert(request)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.job["runtime"]["alert_required"])
        self.assertEqual(self.job["runtime"]["alert_text"], "")


class RunningTaskStackTests(SimpleTestCase):
    """The Running Task panel stacks live runs and the Start button follows."""

    USER_ID = 9931

    def tearDown(self):
        RUN_REGISTRY.clear_all_for_user(self.USER_ID)

    def test_running_tasks_are_stacked_oldest_first(self):
        first = RUN_REGISTRY.begin(self.USER_ID, 2)
        first["status"] = "Running"
        first["started_at"] = 100.0
        second = RUN_REGISTRY.begin(self.USER_ID, 4)
        second["status"] = "Waiting for Password"
        second["started_at"] = 200.0
        finished = RUN_REGISTRY.begin(self.USER_ID, 5)
        finished["status"] = "Completed"
        finished["started_at"] = 300.0

        items = views._running_tasks_for(self.USER_ID)

        self.assertEqual([item["task_id"] for item in items], [2, 4])
        self.assertEqual(items[0]["name"], "CR Hygiene Checks (Non-BPMS)")
        self.assertEqual(items[1]["status"], "Waiting for Password")

    def test_task_is_active_only_while_running(self):
        runtime = RUN_REGISTRY.begin(self.USER_ID, 2)

        runtime["status"] = "Running"
        self.assertTrue(
            views._merge_runtime_for_request(self.USER_ID, 2)["is_active"]
        )

        runtime["status"] = "Completed"
        self.assertFalse(
            views._merge_runtime_for_request(self.USER_ID, 2)["is_active"]
        )

        runtime["status"] = "Failed"
        self.assertFalse(
            views._merge_runtime_for_request(self.USER_ID, 2)["is_active"]
        )


class RegionPathAndConsolidationTests(SimpleTestCase):
    """Per-region outputs and the consolidated user downloads."""

    def test_task_output_paths_are_per_region(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "CR_HYGIENE_CHECKS_FILE": os.path.join(
                        root, "{date}", "CR_Hygiene_Checks", "{region}",
                        "CR_Hygiene_Checks_{region}.xlsx"
                    ),
                }):
                    path = region_paths.task_output_path(2, "2026-12-01", "North")
        self.assertTrue(
            str(path).endswith(
                os.path.join(
                    "01-Dec-26", "CR_Hygiene_Checks", "north",
                    "CR_Hygiene_Checks_north.xlsx",
                )
            )
        )
        self.assertEqual(path.parent.name, "north")
        self.assertEqual(path.parent.parent.name, "CR_Hygiene_Checks")

    def test_consolidated_names_join_regions_with_and(self):
        self.assertEqual(region_paths.regions_joined_with_and(["north", "west"]), "north_and_west")
        self.assertEqual(
            region_paths.consolidated_output_name(2, ["north", "west"]),
            "CR_Hygiene_Checks_north_and_west.xlsx",
        )
        self.assertEqual(
            region_paths.consolidated_output_name(4, ["south"]),
            "BPMS_CR_Hygiene_Checks_south.xlsx",
        )
        self.assertEqual(
            region_paths.consolidated_output_name(3, ["east", "south"]),
            "Plan_Files_Download_east_and_south.zip",
        )
        self.assertEqual(
            region_paths.consolidated_output_name(5, ["north"]),
            "MOP_Attachment_Approval_status_north.xlsx",
        )

    def test_all_region_files_ready_uses_region_folders_for_task3(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "PLAN_FILES_DOWNLOAD_FOLDER": os.path.join(
                        root, "{date}", "Plan_Files_Download", "{region}"
                    ),
                }):
                    folder = region_paths.task_output_path(3, "2026-12-01", "north")
                    self.assertFalse(region_paths.all_region_files_ready(3, "2026-12-01", ["north"]))
                    # The task creates every selected region folder up front;
                    # an empty folder is valid for a region with no CRs and
                    # must not hide the Download button.
                    folder.mkdir(parents=True)
                    self.assertTrue(region_paths.all_region_files_ready(3, "2026-12-01", ["north"]))
                    (folder / "CR-1_WB").mkdir()
                    self.assertTrue(region_paths.all_region_files_ready(3, "2026-12-01", ["north"]))

    def test_combined_status_does_not_override_a_running_marker(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "PLAN_FILES_DOWNLOAD_FOLDER": os.path.join(
                        root, "{date}", "Plan_Files_Download", "{region}"
                    ),
                }):
                    date = "2026-12-01"
                    region_paths.task_output_path(3, date, "north").mkdir(
                        parents=True
                    )
                    region_status.publish(
                        3, date, ["north"], region_status.RUNNING
                    )
                    self.assertEqual(
                        region_status.combined_status(3, date, ["north"]),
                        region_status.PENDING,
                    )
                    region_status.publish(
                        3, date, ["north"], region_status.COMPLETED
                    )
                    self.assertEqual(
                        region_status.combined_status(3, date, ["north"]),
                        region_status.COMPLETED,
                    )

    def test_user_output_dir_places_files_under_users_tree(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                target = region_paths.user_output_dir("tester@corp", 2, "2026-12-01")
        self.assertEqual(
            target,
            Path(root) / "Users" / "tester_corp" / "01-Dec-26" / "CR Hygiene Checks",
        )

    def test_status_consolidation_merges_per_region_files(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "CR_HYGIENE_CHECKS_FILE": os.path.join(
                        root, "{date}", "CR_Hygiene_Checks", "{region}",
                        "CR_Hygiene_Checks_{region}.xlsx"
                    ),
                }):
                    date = "2026-12-01"
                    for region, cr in (("north", "CR-1"), ("west", "CR-2")):
                        path = region_paths.task_output_path(2, date, region)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        pd.DataFrame({"CR No": [cr], "Circle": ["WB"]}).to_excel(
                            path, index=False
                        )
                    target = consolidated_downloads.build_status_consolidated(
                        2, date, ["north", "west"], "tester"
                    )
                    self.assertIsNotNone(target)
                    self.assertTrue(target.exists())
                    self.assertEqual(target.name, "CR_Hygiene_Checks_north_and_west.xlsx")
                    with pd.ExcelFile(target) as merged_excel:
                        self.assertEqual(
                            merged_excel.sheet_names,
                            ["Non_BPMS_CR_Hygiene_Checks"],
                        )
                    merged = pd.read_excel(target, engine="openpyxl")
                    self.assertEqual(set(merged["CR No"].astype(str)), {"CR-1", "CR-2"})

    def test_status_consolidation_preserves_cell_formatting(self):
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "CR_HYGIENE_CHECKS_FILE": os.path.join(
                        root, "{date}", "CR_Hygiene_Checks", "{region}",
                        "CR_Hygiene_Checks_{region}.xlsx"
                    ),
                }):
                    date = "2026-12-01"
                    header_fill = PatternFill("solid", fgColor="0000FF")
                    region_fills = {
                        "north": PatternFill("solid", fgColor="FF0000"),
                        "west": PatternFill("solid", fgColor="00FF00"),
                    }
                    for region, cr in (("north", "CR-1"), ("west", "CR-2")):
                        path = region_paths.task_output_path(2, date, region)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        workbook = Workbook()
                        sheet = workbook.active
                        sheet.title = "Non_BPMS_CR_Hygiene_Checks"
                        sheet.append(["CR No", "Install Plan Attached"])
                        sheet.append([cr, "No"])
                        for cell in sheet[1]:
                            cell.fill = header_fill
                            cell.font = Font(bold=True, color="FFFFFF")
                        sheet["B2"].fill = region_fills[region]
                        sheet["A2"].alignment = Alignment(wrap_text=True)
                        sheet.column_dimensions["A"].width = 28
                        workbook.save(path)

                    target = consolidated_downloads.build_status_consolidated(
                        2, date, ["north", "west"], "tester"
                    )

                    self.assertIsNotNone(target)
                    sheet = load_workbook(target)["Non_BPMS_CR_Hygiene_Checks"]
                    self.assertEqual(sheet.max_row, 3)
                    self.assertEqual(sheet["A1"].fill.fgColor.rgb, "000000FF")
                    self.assertTrue(sheet["A1"].font.bold)
                    self.assertEqual(sheet.column_dimensions["A"].width, 28)
                    # Each region's own fill must survive the merge, not be
                    # remapped through the first workbook's style table.
                    self.assertEqual(sheet["B2"].fill.fgColor.rgb, "00FF0000")
                    self.assertEqual(sheet["B3"].fill.fgColor.rgb, "0000FF00")
                    self.assertTrue(sheet["A3"].alignment.wrap_text)

    def test_plan_files_zip_preserves_cr_folder_hierarchy(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "PLAN_FILES_DOWNLOAD_FOLDER": os.path.join(
                        root, "{date}", "Plan_Files_Download", "{region}"
                    ),
                }):
                    date = "2026-12-01"
                    cr_dir = (
                        region_paths.task_output_path(3, date, "north")
                        / "CR-9_WB"
                        / "Install Plans"
                    )
                    cr_dir.mkdir(parents=True)
                    (cr_dir / "install.pdf").write_text("data", encoding="utf-8")
                    target = consolidated_downloads.build_plan_files_zip(
                        date, ["north"], "tester"
                    )
                    self.assertIsNotNone(target)
                    names = ZipFile(target).namelist()
                    self.assertIn("CR-9_WB/Install Plans/install.pdf", names)
                    self.assertIn("CR-9_WB/Install Plans/", names)

    def test_status_consolidation_refuses_missing_region_file(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.utils.region_paths.settings.HOST_DOWNLOAD_FOLDER", root):
                with patch.dict(os.environ, {
                    "CR_HYGIENE_CHECKS_FILE": os.path.join(
                        root, "{date}", "CR_Hygiene_Checks", "{region}",
                        "CR_Hygiene_Checks_{region}.xlsx"
                    ),
                }):
                    target = consolidated_downloads.build_status_consolidated(
                        2, "2026-12-01", ["north", "west"], "tester"
                    )
        self.assertIsNone(target)


class ConsolidatedDownloadViewTests(SimpleTestCase):
    """The Download endpoint builds the per-user consolidated artefact."""

    TASK_ID = 2
    USER_ID = 9941

    def setUp(self):
        self.factory = RequestFactory()
        RUN_REGISTRY.clear(self.USER_ID, self.TASK_ID)

    def _request(self):
        request = self.factory.get(
            f"/download/task/{self.TASK_ID}/?date=2026-12-01&regions=north"
        )
        request.user = SimpleNamespace(
            id=self.USER_ID, is_authenticated=True, username="consolidated-tester"
        )
        request.session = SimpleNamespace(
            session_key="session-1",
            get=lambda key, default=None: {"selected_regions": ["north"]}.get(
                key, default
            ),
        )
        return request

    def test_consolidated_file_is_built_and_served(self):
        with tempfile.TemporaryDirectory() as root:
            consolidated = Path(root) / "CR_Hygiene_Checks_north.xlsx"
            pd.DataFrame({"CR No": ["CR-1"]}).to_excel(consolidated, index=False)
            with (
                patch("dashboard.views.settings.HOST_DOWNLOAD_FOLDER", root),
                patch(
                    "dashboard.views.region_paths.all_region_files_ready",
                    return_value=True,
                ),
                patch(
                    "dashboard.views.consolidated_downloads.build_consolidated_output",
                    return_value=consolidated,
                ),
            ):
                response = views.download_task_output(self._request(), self.TASK_ID)
            self.assertEqual(response.status_code, 200)
            self.assertIn(
                "CR_Hygiene_Checks_north.xlsx",
                response.headers["Content-Disposition"],
            )
            response.close()

    def test_consolidated_download_fails_when_build_returns_none(self):
        with patch(
            "dashboard.views.region_paths.all_region_files_ready",
            return_value=True,
        ), patch(
            "dashboard.views.consolidated_downloads.build_consolidated_output",
            return_value=None,
        ):
            response = views.download_task_output(self._request(), self.TASK_ID)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["title"], "File Not Ready")


class UserLogFileTests(SimpleTestCase):
    """Per-user log file lines carry username + datetime."""

    def test_local_time_converts_utc_to_the_app_timezone(self):
        value = datetime(2026, 12, 4, 16, 0, 0, tzinfo=dt_timezone.utc)
        self.assertEqual(views._local_time(value, "%H:%M:%S"), "21:30:00")
        # Naive values are already local and must not be shifted.
        self.assertEqual(
            views._local_time(datetime(2026, 12, 4, 16, 0, 0), "%H:%M:%S"),
            "16:00:00",
        )

    def test_write_user_log_file_includes_username_and_timestamp(self):
        with tempfile.TemporaryDirectory() as root:
            with patch("dashboard.views.settings.LOGS_DIR", Path(root)):
                views._write_user_log_file("tester", "hello world")
                log_file = Path(root) / "user_logs" / "tester.log"
                self.assertTrue(log_file.exists())
                line = log_file.read_text(encoding="utf-8").strip()
        self.assertRegex(
            line,
            r"^\[\d{2}-[A-Z][a-z]{2}-\d{4}, \d{2}:\d{2}:\d{2} [AP]M\] - "
            r"\[tester\] - \[-\] - \[-\] - \[INFO\]:- hello world$",
        )

    def test_user_logs_are_prefixed_with_username(self):
        entry = SimpleNamespace(
            message="task started",
            level="INFO",
            created_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
            run_id=1,
            run=SimpleNamespace(task_id=1, task=SimpleNamespace(name="Task A")),
        )
        ordered = MagicMock()
        ordered.__getitem__.return_value = [entry]
        with patch.object(views.TaskLog.objects, "using") as using:
            using.return_value.select_related.return_value.filter.return_value.order_by.return_value = ordered
            request = SimpleNamespace(
                user=SimpleNamespace(
                    is_authenticated=True, username="tester", role="Validator"
                ),
                session=SimpleNamespace(session_key="s1"),
            )
            logs = views._user_logs(request)
        self.assertRegex(
            logs[0],
            r"^\[\d{2}-[A-Z][a-z]{2}-\d{4}, \d{2}:\d{2}:\d{2} [AP]M\] - "
            r"\[tester\] - \[Validator\] - \[Task A\] - \[INFO\]:- task started$",
        )


class NiamExcelFormattingTests(SimpleTestCase):
    """NIAM downloads keep their columns but gain the reference formatting."""

    def _styled_workbook(self, dataframe, styler_name, sheet_name="Sheet1"):
        import io

        from openpyxl import load_workbook

        from dashboard.utils import niam_excel_formatting

        buffer = io.BytesIO()
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            dataframe.to_excel(writer, index=False, sheet_name=sheet_name)
            getattr(niam_excel_formatting, styler_name)(
                writer.sheets[sheet_name], dataframe
            )
        buffer.seek(0)
        return load_workbook(buffer)

    def test_template_header_is_blue_and_columns_are_kept(self):
        df = pd.DataFrame(
            {"sno": [1], "request_type": ["NIAM"], "node_details": ["N1"]}
        )
        ws = self._styled_workbook(df, "style_niam_template_sheet")["Sheet1"]
        self.assertEqual(ws.max_column, 3)
        self.assertEqual(ws["A1"].fill.fgColor.rgb, "004472C4")
        self.assertEqual(ws["A1"].font.color.rgb, "00FFFFFF")
        self.assertTrue(ws["A1"].font.bold)
        self.assertEqual(ws.freeze_panes, "A2")

    def test_output_marks_failed_status_red(self):
        df = pd.DataFrame({
            "SR OR CHANGE NO": ["CRQ1", "CRQ2"],
            "NIAM Ticket Status": ["Failure", "Success"],
            "Failure Reason": ["not found", ""],
        })
        ws = self._styled_workbook(df, "style_niam_output_sheet")["Sheet1"]
        self.assertEqual(ws.max_column, 3)
        self.assertEqual(ws["A1"].fill.fgColor.rgb, "00FFD966")
        self.assertEqual(ws["B2"].fill.fgColor.rgb, "00C00000")
        self.assertEqual(ws["B2"].font.color.rgb, "00FFFFFF")
        self.assertEqual(ws["B3"].fill.fgColor.rgb, "0000B050")

    def test_output_niam_file_maker_writes_a_styled_workbook(self):
        from openpyxl import load_workbook

        from dashboard.task_modules.niam_ticket_generation import (
            niam_ticket_generation_tasks as niam,
        )

        df = pd.DataFrame({
            "SR OR CHANGE NO": ["CRQ1"],
            "NIAM Ticket Status": ["Failure"],
            "Failure Reason": ["not found"],
        })
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "RITM Output_PS_Core_01_Dec_2026.xlsx"
            with (
                patch.object(niam, "output_df_maker", return_value=df),
                patch.object(
                    niam, "get_niam_output_path_for", return_value=target
                ),
            ):
                logs = niam.output_niam_file_maker(datetime(2026, 12, 1), [])

            self.assertTrue(target.exists())
            self.assertTrue(logs)
            ws = load_workbook(target)["RITM Data Table"]
            self.assertEqual(ws["B1"].fill.fgColor.rgb, "00FFD966")
            self.assertEqual(ws["B2"].fill.fgColor.rgb, "00C00000")
            self.assertEqual(ws["B2"].font.color.rgb, "00FFFFFF")

    def test_download_niam_template_returns_a_formatted_workbook(self):
        import io

        from openpyxl import load_workbook

        from dashboard.models import NIAMTicketGenerationTable

        request = RequestFactory().get(
            "/download-niam-template/", {"date": "2026-12-01"}
        )
        request.user = SimpleNamespace(is_authenticated=True, username="tester", role="Validator")
        row = NIAMTicketGenerationTable(sno=1, request_type="NIAM")

        with patch("dashboard.views._niam_period_query", return_value=[row]):
            response = views.download_niam_template(request)
            content = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        ws = load_workbook(io.BytesIO(content)).active
        self.assertEqual(ws.max_column, len(views._niam_template_columns()))
        self.assertEqual(ws["A1"].fill.fgColor.rgb, "004472C4")
        response.close()


class NiamRowMaintenanceTests(SimpleTestCase):
    """Fetch prunes No CRs and the input workbook exists for every region."""

    def test_prune_removes_unraised_rows_and_keeps_raised(self):
        from dashboard.task_modules.niam_ticket_generation import (
            tasks as niam_tasks,
        )

        selected = MagicMock()
        selected.using.return_value.filter.return_value.values_list.return_value = [
            ("CRQ1", "Yes"),
            ("CRQ2", "No"),
        ]
        master = MagicMock()
        master.using.return_value.filter.return_value.values_list.return_value = [
            ("CRQ3", "Yes"),
        ]
        niam = MagicMock()
        niam.using.return_value.filter.return_value.values.return_value = [
            {"id": 1, "sr_or_change_number": "CRQ1", "niam_ticket_status": ""},
            {"id": 2, "sr_or_change_number": "CRQ2", "niam_ticket_status": "Success"},
            {"id": 3, "sr_or_change_number": "CRQ2", "niam_ticket_status": "Failure"},
            {"id": 4, "sr_or_change_number": "CRQ3", "niam_ticket_status": ""},
            {"id": 5, "sr_or_change_number": "CRQ4", "niam_ticket_status": ""},
        ]
        niam.using.return_value.filter.return_value.delete.return_value = (2, {})
        transaction_mock = MagicMock()
        transaction_mock.atomic.return_value = nullcontext()

        with (
            patch.object(niam_tasks.SelectedDateTable, "objects", selected),
            patch.object(niam_tasks.MasterCRDatabase, "objects", master),
            patch.object(niam_tasks.NIAMTicketGenerationTable, "objects", niam),
            patch.object(niam_tasks, "transaction", transaction_mock),
            patch.object(niam_tasks, "renumber_niam_sno") as renumber,
        ):
            removed, kept = niam_tasks._prune_niam_rows_not_required(
                datetime(2026, 12, 9).date()
            )

        self.assertEqual(removed, 2)
        self.assertEqual(kept, 1)
        niam.using.return_value.filter.assert_called_with(id__in=[3, 5])
        renumber.assert_called_once()

    def test_publish_copies_workbook_to_every_selected_region(self):
        from dashboard.task_modules.niam_ticket_generation import (
            tasks as niam_tasks,
        )

        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / "north" / "RITM Input.xlsx"
            source.parent.mkdir(parents=True)
            source.write_text("data", encoding="utf-8")

            def path_for(date_, region=None):
                return root / str(region) / "RITM Input.xlsx"

            with (
                patch.object(
                    niam_tasks, "niam_template_path_for", side_effect=path_for
                ),
                patch.object(niam_tasks, "file_lock", lambda path: nullcontext()),
            ):
                niam_tasks._publish_niam_workbook(
                    str(source), datetime(2026, 12, 8), ["north", "west"]
                )

            target = root / "west" / "RITM Input.xlsx"
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_text(encoding="utf-8"), "data")

    def test_missing_region_workbook_is_copied_from_a_sibling(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            north = root / "north" / "RITM Input.xlsx"
            north.parent.mkdir(parents=True)
            north.write_text("data", encoding="utf-8")

            def path_for(date_, region=None):
                return root / str(region) / "RITM Input.xlsx"

            with patch(
                "dashboard.views.niam_template_path_for", side_effect=path_for
            ):
                target = views._niam_workbook_for_region(
                    datetime(2026, 12, 8), "south"
                )

            self.assertEqual(Path(target), root / "south" / "RITM Input.xlsx")
            self.assertEqual(Path(target).read_text(encoding="utf-8"), "data")


class SelectedDateRebuildTests(SimpleTestCase):
    """A CR that moves to another execution date must not break the rebuild."""

    def test_rebuild_releases_stale_active_rows_and_dedupes_master_drift(self):
        from dashboard.task_modules.niam_ticket_generation import tasks as niam_tasks

        selected = MagicMock()
        transaction_mock = MagicMock()
        transaction_mock.atomic.return_value = nullcontext()
        execution_date = datetime(2026, 12, 12).date()
        source = [
            {"id": 11, "cr_no": "CRQ1", "version": 1, "is_active": True},
            {"id": 12, "cr_no": "CRQ1", "version": 3, "is_active": True},
            {"id": 13, "cr_no": "CRQ2", "version": 2, "is_active": True},
        ]

        with (
            patch.object(niam_tasks.SelectedDateTable, "objects", selected),
            patch.object(niam_tasks, "transaction", transaction_mock),
        ):
            written = niam_tasks._rebuild_selected_date_rows(
                execution_date, source
            )

        self.assertEqual(written, 2)
        created = selected.using.return_value.bulk_create.call_args.args[0]
        self.assertEqual([row.cr_no for row in created], ["CRQ1", "CRQ2"])
        # Newest master version wins when the master has drift.
        self.assertEqual(created[0].version, 3)
        # The stale rows on other dates are released before the insert.
        selected.using.return_value.filter.assert_any_call(
            cr_no__in=["CRQ1", "CRQ2"], is_active=True
        )
        selected.using.return_value.filter.return_value.delete.assert_called()

    def test_rebuild_without_master_rows_only_clears_the_date(self):
        from dashboard.task_modules.niam_ticket_generation import tasks as niam_tasks

        selected = MagicMock()
        transaction_mock = MagicMock()
        transaction_mock.atomic.return_value = nullcontext()

        with (
            patch.object(niam_tasks.SelectedDateTable, "objects", selected),
            patch.object(niam_tasks, "transaction", transaction_mock),
        ):
            written = niam_tasks._rebuild_selected_date_rows(
                datetime(2026, 12, 12).date(), []
            )

        self.assertEqual(written, 0)
        selected.using.return_value.bulk_create.assert_not_called()


class FinalEmailPackageTests(SimpleTestCase):
    """Task 6 exports SelectedDateTable using only planning-sheet columns."""

    def _module(self):
        from dashboard.task_modules.final_email_package import tasks as package

        return package

    def test_export_columns_match_the_planning_sheet_template(self):
        from django.conf import settings

        package = self._module()
        labels = [label for label, _ in package.planning_columns()]
        fields = [field for _, field in package.planning_columns()]

        self.assertEqual(labels, settings.PLANNING_SHEET_COLUMNS)
        for metadata in ("version", "is_active", "parent_reference_id"):
            self.assertNotIn(metadata, fields)

    def test_package_path_is_outside_the_region_hierarchy(self):
        package = self._module()
        with tempfile.TemporaryDirectory() as root:
            with patch.object(package.settings, "HOST_DOWNLOAD_FOLDER", root):
                target = package.package_output_path("2026-12-01")

        self.assertEqual(
            target,
            Path(root)
            / "01-Dec-26"
            / "Final_Package_Preparation"
            / "Final_Package_1-Dec-2026.xlsx",
        )

    def test_run_task_exports_template_columns_only(self):
        from django.conf import settings
        from openpyxl import load_workbook

        package = self._module()
        columns = package.planning_columns()
        row = {field: "" for _, field in columns}
        row.update({
            "sno": 1,
            "cr_no": "CRQ000000000001",
            "planning_status": "Planned",
            "priority": "",
            "risk": "NA",
            "impact": "   ",
            "execution_date": datetime(2026, 12, 2).date(),
            "scheduled_start_date": datetime(
                2026, 12, 2, 10, 0, tzinfo=dt_timezone.utc
            ),
        })
        not_planned = dict(row)
        not_planned.update({
            "sno": 2,
            "cr_no": "CRQ000000000002",
            "planning_status": "Discussed",
        })

        with tempfile.TemporaryDirectory() as root:
            runtime = {"run_dir": str(Path(root) / "run"), "download_ready": False}
            objects = MagicMock()
            objects.using.return_value.filter.return_value.order_by.return_value \
                .values.return_value = [row, not_planned]
            with (
                patch.object(package.settings, "HOST_DOWNLOAD_FOLDER", root),
                patch("dashboard.models.SelectedDateTable.objects", objects),
            ):
                result = package.run_task(
                    request=None,
                    task={"name": "Final Email Package"},
                    runtime=runtime,
                    selected_date="2026-12-01",
                )

            self.assertEqual(result["status"], "Completed")
            self.assertTrue(result["download_ready"])
            self.assertEqual(runtime["total_crs"], 1)
            target = Path(result["download_name"])
            self.assertEqual(
                target,
                Path(root)
                / "01-Dec-26"
                / "Final_Package_Preparation"
                / "Final_Package_1-Dec-2026.xlsx",
            )
            ws = load_workbook(target)["Final Email Package"]
            headers = [cell.value for cell in ws[1]]
            self.assertEqual(headers, settings.PLANNING_SHEET_COLUMNS)
            self.assertNotIn("version", headers)
            self.assertNotIn("is_active", headers)
            # Only the planned row is exported.
            self.assertEqual(ws.max_row, 2)
            cr_column = headers.index("CR No") + 1
            self.assertEqual(
                ws.cell(row=2, column=cr_column).value, "CRQ000000000001"
            )
            # Reference formatting: blue header, red empty cells only in the
            # restricted columns.
            self.assertEqual(ws["A1"].fill.fgColor.rgb, "004472C4")
            self.assertEqual(ws["A1"].font.color.rgb, "00FFFFFF")
            for label in ("Priority", "Impact"):
                column = headers.index(label) + 1
                self.assertEqual(
                    ws.cell(row=2, column=column).fill.fgColor.rgb,
                    "00FF0000",
                    label,
                )
            risk_column = headers.index("Risk") + 1
            self.assertEqual(
                ws.cell(row=2, column=risk_column).fill.fgColor.rgb, "00FF0000"
            )
            status_column = headers.index("Activity Status") + 1
            self.assertNotEqual(
                ws.cell(row=2, column=status_column).fill.fgColor.rgb,
                "00FF0000",
            )

    def test_run_task_without_rows_has_no_download(self):
        package = self._module()
        runtime = {"run_dir": "run", "download_ready": False}
        objects = MagicMock()
        objects.using.return_value.filter.return_value.order_by.return_value \
            .values.return_value = []
        with patch("dashboard.models.SelectedDateTable.objects", objects):
            result = package.run_task(
                request=None,
                task={"name": "Final Email Package"},
                runtime=runtime,
                selected_date="2026-12-01",
            )

        self.assertEqual(result["status"], "Completed")
        self.assertFalse(result["download_ready"])
        self.assertFalse(runtime["download_ready"])


class Task2DbUpdatePoolTests(SimpleTestCase):
    """Per-CR persistence runs on a thread pool, not thread+join per CR."""

    def test_persists_every_cr_through_the_pool(self):
        df = pd.DataFrame({
            "CR No": ["CRQ-1", "CRQ-2", "CRQ-3"],
            "Activity Description": ["a", "b", "c"],
            "Circle": ["AP", "WB", "DL"],
            "Risk": ["High", "Low", "High"],
            "Inter-Domain Activity": ["No", "No", "No"],
            "Inter-Domain KPI Required": ["No", "No", "No"],
            "Inter-Domain Measuring KPIs": ["", "", ""],
            "Node Count": [1, 2, 3],
        })
        work_details = {
            cr: {
                "Service_impact_assessment_notes": "impact",
                "Test_plan_notes": "test",
                "Install_plan_availability": True,
                "Test_plan_availability": True,
                "Backout_plan_availability": True,
            }
            for cr in df["CR No"]
        }
        details_calls, status_calls = [], []

        with tempfile.TemporaryDirectory() as root:
            real_writer = pd.ExcelWriter(
                Path(root) / "status.xlsx", engine="openpyxl"
            )
            with (
                patch.object(task2, "format_env_path", return_value=Path(root) / "status.xlsx"),
                patch.object(task2, "file_lock", lambda path: nullcontext()),
                patch.object(task2, "_open_summary_writer", return_value=real_writer),
                patch.object(task2, "ExcelModifier", return_value=MagicMock()),
                patch.object(task2, "validation_file_colorizer", return_value=[]),
                patch.object(task2, "ed", MagicMock()),
                patch.object(task2, "work_details_cr_hygiene_dictionary", work_details),
                patch.object(task2, "cr_itsm_details_dictionary", {}),
                patch.object(
                    task2,
                    "interdomain_kpi_activity_name_interdomain_kpi_required_check_dictionary",
                    {},
                ),
                patch.object(task2, "node_counts_remarks_maker", return_value="Valid"),
                patch.object(task2, "risk_remarks_func", return_value=""),
                patch.object(
                    task2,
                    "interdomain_measuring_kpis_remarks_lambda_func",
                    side_effect=lambda value: value,
                ),
                patch.object(
                    task2,
                    "cr_details_update_func",
                    side_effect=lambda cr, *args: details_calls.append(cr),
                ),
                patch.object(
                    task2,
                    "cr_wise_status_modifier_update_func",
                    side_effect=lambda cr, status="Success": status_calls.append(cr),
                ),
                patch.object(task2, "Thread") as thread_cls,
            ):
                task2._validation_summary_writer_and_planning_sheet_updater_locked(
                    df,
                    [],
                    datetime(2026, 12, 9),
                    region="north",
                    workbook=str(Path(root) / "missing-planning.xlsx"),
                )

        self.assertEqual(sorted(details_calls), ["CRQ-1", "CRQ-2", "CRQ-3"])
        self.assertEqual(sorted(status_calls), ["CRQ-1", "CRQ-2", "CRQ-3"])
        thread_cls.assert_not_called()


class DeviceSessionTests(TestCase):
    """One active login per user; a new device closes the older session."""

    PASSWORD = "Device#12345"
    UA_A = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Edg/120.0"
    UA_B = "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0"

    def setUp(self):
        from dashboard.models import UserManagement, UserDeviceSession

        self.UserDeviceSession = UserDeviceSession
        self.user = UserManagement.objects.create_user(
            username="device-user",
            email="device-user@example.com",
            password=self.PASSWORD,
        )
        self.client_a = Client()
        self.client_b = Client()
        self.client_a.cookies["cr_device_id"] = "a" * 32
        self.client_b.cookies["cr_device_id"] = "b" * 32

    def _login(self, client, user_agent):
        return client.post(
            "/login/",
            {"username": "device-user", "password": self.PASSWORD},
            HTTP_USER_AGENT=user_agent,
        )

    def _record(self):
        return self.UserDeviceSession.objects.using("default").get(user=self.user)

    def test_login_records_the_device_session(self):
        response = self._login(self.client_a, self.UA_A)

        self.assertEqual(response.status_code, 302)
        record = self._record()
        self.assertEqual(record.session_key, self.client_a.session.session_key)
        self.assertEqual(record.device_label, "Edge on Windows")
        self.assertEqual(len(record.fingerprint), 64)

    def test_second_device_terminates_the_first_session(self):
        from django.contrib.sessions.models import Session

        self._login(self.client_a, self.UA_A)
        first_key = self._record().session_key
        self.assertTrue(Session.objects.filter(session_key=first_key).exists())

        self._login(self.client_b, self.UA_B)

        record = self._record()
        self.assertNotEqual(record.session_key, first_key)
        self.assertEqual(record.device_label, "Chrome on Linux")
        self.assertFalse(Session.objects.filter(session_key=first_key).exists())

        # The old device is signed out on its next request ...
        response = self.client_a.get("/home/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        # ... while the new device keeps working.
        self.assertEqual(self.client_b.get("/home/").status_code, 200)

    def test_same_device_relogin_keeps_a_single_record(self):
        self._login(self.client_a, self.UA_A)
        self._login(self.client_a, self.UA_A)

        self.assertEqual(
            self.UserDeviceSession.objects.using("default").filter(user=self.user).count(), 1
        )

    def test_logout_clears_the_device_session(self):
        self._login(self.client_a, self.UA_A)

        self.client_a.get("/logout/")

        self.assertFalse(
            self.UserDeviceSession.objects.using("default").filter(user=self.user).exists()
        )

    def test_session_without_record_is_not_logged_out(self):
        # Sessions created before this feature (or by force_login) keep working.
        self.client_a.force_login(self.user)

        self.assertEqual(self.client_a.get("/home/").status_code, 200)


class HomeLandingTests(SimpleTestCase):
    """The intermediary home page and sidebar are filtered by role."""

    def _user(self, role, staff=False):
        return SimpleNamespace(role=role, is_staff=staff)

    def test_each_role_sees_its_modules(self):
        from dashboard import access

        admin = access.allowed_module_keys(self._user("Admin", staff=True))
        validator = access.allowed_module_keys(self._user("Validator"))
        night = access.allowed_module_keys(self._user("Night-SPOC"))
        executor = access.allowed_module_keys(self._user("Executor"))

        self.assertIn("cr_planning", admin)
        self.assertIn("night_execution", admin)
        self.assertIn("admin_dashboard", admin)
        self.assertIn("cr_planning", validator)
        self.assertIn("night_execution", validator)
        self.assertIn("night_spoc", night)
        self.assertNotIn("cr_planning", night)
        self.assertIn("night_execution", executor)
        self.assertNotIn("cr_planning", executor)
        self.assertNotIn("niam_template_db", executor)
        for keys in (validator, night, executor):
            self.assertNotIn("admin_dashboard", keys)

    def test_staff_and_unknown_roles(self):
        from dashboard import access

        self.assertNotIn(
            "admin_dashboard",
            access.allowed_module_keys(self._user("Executor", staff=True)),
        )
        self.assertNotIn(
            "admin_dashboard",
            access.allowed_module_keys(self._user("Admin", staff=False)),
        )
        unknown = access.allowed_module_keys(self._user(""))
        self.assertNotIn("cr_planning", unknown)
        self.assertIn("night_execution", unknown)
        self.assertNotIn("admin_dashboard", unknown)

    def test_landing_page_renders_role_modules(self):
        request = RequestFactory().get("/home/")
        request.user = SimpleNamespace(
            is_authenticated=True, username="tester", role="Executor", is_staff=False
        )
        request.session = {"selected_regions": []}
        with patch(
            "dashboard.views._common_context",
            return_value={"user_name": "Tester", "user_role": "Executor"},
        ):
            response = views.home_view(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Night Execution")
        self.assertNotContains(response, "NIAM Template Database")

    def test_planning_moved_and_home_added(self):
        self.assertEqual(reverse("home"), "/home/")
        self.assertEqual(reverse("cr_planning"), "/planning/")


class AdminThemeTests(SimpleTestCase):
    """Django's model admin at /admin/models/ carries the app's theme."""

    def test_admin_branding_matches_the_app(self):
        from django.contrib import admin

        self.assertEqual(
            admin.site.site_header, "CR Process Automation (PS-CORE)"
        )
        self.assertEqual(admin.site.site_title, "CR Process Automation")

    def test_project_admin_template_override_is_used(self):
        from django.template.loader import get_template

        origin = Path(get_template("admin/base_site.html").origin.name)
        self.assertEqual(origin.name, "base_site.html")
        self.assertEqual(origin.parent.name, "admin")
        self.assertEqual(origin.parent.parent.name, "templates")

    def test_admin_theme_stylesheet_is_discoverable(self):
        from django.contrib.staticfiles import finders

        self.assertIsNotNone(finders.find("dashboard/css/admin_theme.css"))


class AdminDashboardTests(SimpleTestCase):
    """Operations dashboard replacing the default Django admin index at /admin/."""

    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, staff, path="/admin/", query=""):
        request = self.factory.get(path + query)
        request.user = SimpleNamespace(
            id=9971 if staff else 9972,
            is_authenticated=True,
            is_staff=staff,
            username="admin-tester" if staff else "plain-tester",
            role="Admin" if staff else "Executor",
        )
        request.session = SimpleNamespace(
            session_key="admin-session",
            get=lambda key, default=None: default,
        )
        return request

    def test_snapshot_classifies_statuses_regions_and_locks(self):
        from datetime import date as date_cls

        selected = MagicMock()
        selected_chain = selected.using.return_value.filter.return_value
        selected_chain.aggregate.return_value = {"latest": date_cls(2026, 12, 4)}
        selected_chain.values_list.return_value = ["Planned", "planned", "Discussed"]

        crwise = MagicMock()
        crwise.using.return_value.filter.return_value.values.return_value = [
            {
                "region": "North",
                "CR_Hygiene_Checks": "Success",
                "Install_Test_Plan_Downloads": "",
                "MOP_Attachment": "Unsuccess",
                "CR_Approvals": "Failed",
            },
            {
                "region": "north",
                "CR_Hygiene_Checks": "Pending",
                "Install_Test_Plan_Downloads": "Success",
                "MOP_Attachment": "",
                "CR_Approvals": "",
            },
        ]

        locks = MagicMock()
        locks.using.return_value.values.return_value = [
            {
                "region": "north",
                "locked_by__username": "karan",
                "locked_by__employee_name": "Karan Kumar",
                "expires_at": datetime(2026, 12, 4, 16, 0, 0, tzinfo=dt_timezone.utc),
            }
        ]

        task_runs = MagicMock()
        ordered = task_runs.using.return_value.values.return_value.order_by.return_value
        ordered.__getitem__.return_value = [
            {
                "id": 12,
                "task__name": "CR Hygiene Checks (Non-BPMS)",
                "triggered_by__username": "karan",
                "status": "Successful",
                "completed_at": datetime(2026, 12, 4, 14, 35, 0, tzinfo=dt_timezone.utc),
            }
        ]

        users = MagicMock()
        users.using.return_value.filter.return_value.values.return_value \
            .annotate.return_value.order_by.return_value = [
                {"role": "Admin", "total": 3}
            ]

        with (
            patch.object(views.SelectedDateTable, "objects", selected),
            patch.object(views.CRWiseStatus, "objects", crwise),
            patch.object(views.RegionLock, "objects", locks),
            patch.object(views.TaskRun, "objects", task_runs),
            patch.object(views.UserManagement, "objects", users),
            patch("dashboard.views._purge_expired_region_locks"),
            patch(
                "dashboard.views.RUN_REGISTRY.all_contexts",
                return_value=[
                    {"status": "Running", "task_id": 2, "username": "karan"},
                    {"status": "Completed", "task_id": 3, "username": "karan"},
                ],
            ),
        ):
            snapshot = views._admin_dashboard_snapshot(self._request(staff=True))

        self.assertEqual(snapshot["night"], "2026-12-04")
        self.assertEqual(snapshot["total_crs"], 3)
        self.assertEqual(snapshot["planned_crs"], 2)

        regions = {region["region"]: region for region in snapshot["regions"]}
        self.assertEqual(set(regions), {"north", "west", "east", "south"})
        self.assertEqual(regions["north"]["total"], 2)
        self.assertEqual(regions["north"]["locked_by"], "Karan Kumar")
        self.assertEqual(regions["west"]["total"], 0)
        self.assertEqual(regions["west"]["locked_by"], "")

        north_tasks = {task["key"]: task for task in regions["north"]["tasks"]}
        self.assertEqual(north_tasks["CR_Hygiene_Checks"]["success"], 1)
        self.assertEqual(north_tasks["CR_Hygiene_Checks"]["pending"], 1)
        self.assertEqual(north_tasks["MOP_Attachment"]["failed"], 1)
        self.assertEqual(north_tasks["CR_Approvals"]["failed"], 1)

        health = {task["key"]: task for task in snapshot["task_health"]}
        self.assertEqual(health["CR_Hygiene_Checks"]["success"], 1)
        self.assertEqual(health["CR_Hygiene_Checks"]["pending"], 1)
        self.assertEqual(health["Install_Test_Plan_Downloads"]["success"], 1)

        self.assertEqual(snapshot["locks"][0]["region"], "north")
        self.assertEqual(snapshot["locks"][0]["locked_by"], "Karan Kumar")
        self.assertEqual(snapshot["locks"][0]["expires_at"], "21:30:00")

        # Completed contexts are not live runs.
        self.assertEqual(len(snapshot["active_runs"]), 1)
        self.assertEqual(snapshot["active_runs"][0]["task_name"], "CR Hygiene Checks (Non-BPMS)")
        self.assertEqual(snapshot["active_runs"][0]["username"], "karan")

        self.assertEqual(
            snapshot["recent_runs"][0],
            {
                "id": 12,
                "task": "CR Hygiene Checks (Non-BPMS)",
                "user": "karan",
                "status": "Successful",
                "completed_at": "04 Dec 20:05",
            },
        )
        self.assertEqual(snapshot["users_by_role"], [{"role": "Admin", "count": 3}])

    def test_admin_dashboard_data_requires_staff(self):
        response = views.admin_dashboard_data(self._request(staff=False))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(json.loads(response.content).get("ok", False))

    def test_admin_dashboard_data_returns_snapshot_for_staff(self):
        with patch(
            "dashboard.views._admin_dashboard_snapshot",
            return_value={"night": "2026-12-04", "total_crs": 0},
        ):
            response = views.admin_dashboard_data(self._request(staff=True))
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["snapshot"]["night"], "2026-12-04")

    def test_admin_dashboard_view_redirects_non_staff(self):
        response = views.admin_dashboard_view(self._request(staff=False))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/home/")

    def test_admin_dashboard_view_renders_for_staff(self):
        with (
            patch("dashboard.views._common_context", return_value={}),
            patch(
                "dashboard.views._admin_dashboard_snapshot",
                return_value={"night": "", "total_crs": 0},
            ),
        ):
            response = views.admin_dashboard_view(self._request(staff=True))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "admin-dash-board")

    def test_admin_dashboard_renders_admin_login_for_anonymous(self):
        request = self.factory.get("/admin/")
        request.user = SimpleNamespace(is_authenticated=False)

        response = views.admin_dashboard_view(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Admin Sign In")

    def test_admin_user_logs_requires_staff(self):
        response = views.admin_user_logs(
            self._request(
                staff=False,
                path="/api/admin/user-logs/",
                query="?username=karan",
            )
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(json.loads(response.content).get("ok", False))

    def test_admin_user_logs_requires_a_username(self):
        response = views.admin_user_logs(
            self._request(staff=True, path="/api/admin/user-logs/")
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(json.loads(response.content)["ok"])

    def test_admin_user_logs_reads_the_per_user_file(self):
        with tempfile.TemporaryDirectory() as root:
            log_dir = Path(root) / "user_logs"
            log_dir.mkdir()
            (log_dir / "karan.log").write_text(
                "2026-12-07 05:00:00 [karan] first\n"
                "2026-12-07 05:01:00 [karan] second\n",
                encoding="utf-8",
            )
            with override_settings(LOGS_DIR=Path(root)):
                response = views.admin_user_logs(
                    self._request(
                        staff=True,
                        path="/api/admin/user-logs/",
                        query="?username=karan&limit=1",
                    )
                )

        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["source"], "file")
        self.assertEqual(
            body["lines"], ["2026-12-07 05:01:00 [karan] second"]
        )

    def test_admin_user_logs_sanitises_the_username(self):
        with tempfile.TemporaryDirectory() as root:
            log_dir = Path(root) / "user_logs"
            log_dir.mkdir()
            (log_dir / "karan.log").write_text(
                "2026-12-07 05:00:00 [karan] only line\n",
                encoding="utf-8",
            )
            with override_settings(LOGS_DIR=Path(root)):
                response = views.admin_user_logs(
                    self._request(
                        staff=True,
                        path="/api/admin/user-logs/",
                        query="?username=../../karan",
                    )
                )

        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["source"], "file")
        self.assertEqual(len(body["lines"]), 1)
