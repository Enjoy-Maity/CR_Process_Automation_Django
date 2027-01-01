"""Database models for the CR Process Automation ``dashboard`` app.

Defines the custom user/role model, automation task and run tracking, the
Copy-on-Write (CoW) CR tables (``MasterCRDatabase``, ``SelectedDateTable``,
``CRWiseStatus``) and their cross-table synchronisation, NIAM ticket reference
tables, region locks, device sessions, team availability, mail jobs and holiday
calendars.

Imported throughout the project: ``dashboard.views``, ``dashboard.services``,
``dashboard.signals``, ``dashboard.middleware``, ``dashboard.admin``,
``dashboard.niam_seed``, ``dashboard.apps``, sub-area views (``Mail``,
``Team``, ``Region_CRs``, ``CR_Wise_Status``, ``Night_Execution``,
``vendor_dashboard``), task modules under ``dashboard.task_modules``,
``dashboard.utils`` helpers, management commands, and test suites.

Non-obvious persistence convention: CoW writes, row locks and cross-table syncs
explicitly pin to the ``"default"`` (primary/write) database so read-replica lag
cannot cause lost updates or multiple active versions for the same CR.
"""

import logging

from django.conf import settings
from django.db import models
from django.contrib.auth.models import AbstractUser
from django.db.models import Q, UniqueConstraint
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


class CoWModel(models.Model):
    """
    Abstract base implementing Copy-on-Write versioning.

    On update (pk is not None and the row exists), the existing row is
    marked is_active=False and a NEW active row (version+1) is inserted,
    linked back via parent_reference. All reads/writes are pinned to
    'default' and wrapped in a single transaction so replica routing and
    partial failures cannot produce 0 or 2 active rows per logical record.
    """

    is_active = models.BooleanField(
        default=True, help_text="Indicates the current active version"
    )
    version = models.IntegerField(
        default=1, help_text="Version number of this record"
    )
    parent_reference = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="historical_versions",
        help_text="Links to the previous version of this record",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def save(self, *args, skip_cow=False, **kwargs):
        """Persist this row using Copy-on-Write versioning on ``"default"``.

        With ``skip_cow=True`` (or when no existing row matches ``self.pk``),
        inserts a single active row (version defaults to 1 if unset). Otherwise,
        inside ``transaction.atomic(using="default")`` and under a
        ``select_for_update`` row lock, deactivates the old row in place (also
        stamping ``updated_at``), then inserts ``self`` as a new row with a
        cleared ``pk``, ``version + 1``, ``is_active=True`` and
        ``parent_reference`` pointing to the deactivated row. Runs
        ``_after_cow_save`` inside the same transaction. Never updates rows in
        place on the CoW path (so ``update_fields`` is ignored there).

        Args:
            *args: Positional arguments passed to ``Model.save``.
            skip_cow (bool): Bypass versioning and perform a plain save on
                ``"default"`` (used by sync helpers building new rows directly).
            **kwargs: Keyword arguments passed to ``Model.save`` (``using`` is
                forced to ``"default"``; ``force_insert``/``update_fields`` are
                dropped on the CoW update path).
        """
        # Plain insert/update, bypass CoW. Used by sync helpers that have
        # already built a fully-formed new version row.
        if skip_cow:
            kwargs.setdefault("using", "default")
            super().save(*args, **kwargs)
            return

        cls = type(self)
        with transaction.atomic(using="default"):
            old = None
            if self.pk is not None:
                # None-safe: a non-None pk that doesn't exist -> plain insert.
                old = (
                    cls.objects.using("default")
                    .select_for_update()
                    .filter(pk=self.pk)
                    .first()
                )

            if old is not None:
                # These are invalid once we null the pk to force an insert.
                kwargs.pop("force_insert", None)
                kwargs.pop("update_fields", None)

                # .update() bypasses auto_now; stamp deactivation time so dead
                # rows age from when they became inactive (updated_at).
                cls.objects.using("default").filter(pk=self.pk).update(
                    is_active=False, updated_at=timezone.now()
                )
                self.parent_reference_id = old.pk
                self.version = old.version + 1
                self.pk = None
                self.is_active = True
            else:
                # New logical record (or stale pk): insert as active v1.
                self.pk = None
                if not self.version:
                    self.version = 1
                self.is_active = True

            kwargs["using"] = "default"
            super().save(*args, **kwargs)

            # Overridable hook, runs inside the SAME transaction.
            self._after_cow_save(is_update=old is not None)

    def _after_cow_save(self, is_update):
        """Hook for subclasses (e.g. cross-table sync). Default: no-op.

        Called by ``CoWModel.save`` inside the same ``"default"`` transaction,
        after the new active row has been inserted.

        Args:
            is_update (bool): True if an existing row was superseded by this
                save; False if this was a brand-new logical record (or a
                non-existent pk inserted as v1).
        """
        pass



class AutomationTask(models.Model):
    """Catalog entry for a configurable automation task (``dashboard_automationtask``).

    ``sequence_no`` orders tasks on the dashboard. ``current_status`` uses
    ``STATUS_CHOICES`` (``Pending``, ``In Progress``, ``Successful``,
    ``Unsuccessful``) to summarise the task's latest/overall state, whereas
    individual executions are tracked in ``TaskRun`` with its own status choices.
    ``upload_required`` / ``download_required`` declare whether the task needs a
    template file uploaded before running or produces a downloadable output;
    ``active`` enables/disables the task without deleting it.
    """

    STATUS_CHOICES = [
        ('Pending', 'Pending'),
        ('In Progress', 'In Progress'),
        ('Successful', 'Successful'),
        ('Unsuccessful', 'Unsuccessful'),
    ]

    sequence_no = models.PositiveIntegerField(unique=True)
    name = models.CharField(max_length=255)
    upload_required = models.BooleanField(default=False)
    download_required = models.BooleanField(default=False)
    current_status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='Pending')
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sequence_no']

    def __str__(self):
        """Return ``"<sequence_no>. <name>"`` for admin and dropdown display."""
        return f"{self.sequence_no}. {self.name}"


class TaskRun(models.Model):
    """One execution attempt of an ``AutomationTask`` (``dashboard_taskrun``).

    Lifecycle ``status`` follows ``RUN_STATUS_CHOICES`` (``Queued`` -> ``Running``
    -> ``Successful``/``Unsuccessful``). ``triggered_by`` records the requesting
    user; ``uploaded_template`` and ``output_file`` store input/output workbooks.
    ``run_key`` correlates DB rows with the in-memory runtime registry and
    interactive credential prompts, and ``session_key`` links the initiating
    browser session. ``message`` holds progress or final error/result text;
    ``started_at`` is set on creation and ``completed_at`` when finished.
    """

    RUN_STATUS_CHOICES = [
        ('Queued', 'Queued'),
        ('Running', 'Running'),
        ('Successful', 'Successful'),
        ('Unsuccessful', 'Unsuccessful'),
    ]

    task = models.ForeignKey(AutomationTask, on_delete=models.CASCADE, related_name='runs')
    triggered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE)
    status = models.CharField(max_length=30, choices=RUN_STATUS_CHOICES, default='Queued')
    uploaded_template = models.FileField(upload_to='task_templates/', null=True, blank=True)
    output_file = models.FileField(upload_to='task_outputs/', null=True, blank=True)
    run_key = models.CharField(max_length=64, blank=True, default='', db_index=True)
    session_key = models.CharField(max_length=40, blank=True, default='', db_index=True)
    message = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']

    def __str__(self):
        """Return ``"Run <id> - <task name>"``."""
        return f"Run {self.id} - {self.task.name}"


class TaskLog(models.Model):
    """A single timestamped log line belonging to a ``TaskRun``.

    ``level`` stores the severity label (default ``'INFO'``) and ``message``
    the log text. Rows are ordered chronologically by ``created_at`` and are
    deleted automatically if their parent ``TaskRun`` is deleted.
    """

    run = models.ForeignKey(TaskRun, on_delete=models.CASCADE, related_name='logs')
    level = models.CharField(max_length=20, default='INFO')
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        """Return ``"<level>: <first 60 chars of message>"``."""
        return f"{self.level}: {self.message[:60]}"

class MasterCRDatabase(CoWModel):
    """Master CR repository holding all CR attributes with CoW history.

    Table ``master_cr_database``. Inherits CoW tracking fields (``is_active``,
    ``version``, ``parent_reference``, ``created_at``, ``updated_at``) from
    ``CoWModel``. A partial unique constraint (``unique_active_master_cr_no``)
    guarantees at most one active row per ``cr_no`` while historical versions
    accumulate with ``is_active=False``; ``(cr_no, is_active)`` is indexed.

    Non-obvious field conventions:
      - ``bpms_cr_yes_no``, ``service_affecting``, ``inter_domain_activity``,
        ``inter_domain_kpi_required``, ``cli_availability`` and
        ``niam_ticket_required`` store Yes/No-style flags as short strings.
      - ``planning_status`` / ``activity_status`` track planning versus execution
        state; ``activity_executor``, ``auditor_name``, ``technical_validator``
        and ``kpi_spoc_*`` hold assigned staff names/logins.
      - ``scheduled_start_date`` / ``scheduled_end_date`` are datetimes, whereas
        ``execution_date`` is the planned calendar date.
    """

    sno = models.IntegerField(null=True, blank=True)
    ms_project = models.CharField(max_length=100, null=True, blank=True)
    execution_date = models.DateField(null=True, blank=True)
    maintenance_window = models.CharField(max_length=50, null=True, blank=True)
    cr_no = models.CharField(max_length=50,blank=False)
    priority = models.CharField(max_length=50, null=True, blank=True)
    risk = models.CharField(max_length=100, null=True, blank=True)
    region = models.CharField(max_length=50, null=True, blank=True)
    circle = models.CharField(max_length=50, null=True, blank=True)
    node_details = models.TextField(null=True, blank=True)
    node_count = models.IntegerField(null=True, blank=True)
    activity_description = models.TextField(null=True, blank=True)
    bpms_cr_yes_no = models.CharField(max_length=10, null=True, blank=True)
    planning_status = models.CharField(max_length=50, null=True, blank=True)
    activity_executor = models.CharField(max_length=100, null=True, blank=True)
    auditor_name = models.CharField(max_length=100, null=True, blank=True)
    activity_status = models.CharField(max_length=100, null=True, blank=True)
    reason_for_rollback_cancel = models.TextField(null=True, blank=True)
    technical_validator = models.CharField(max_length=100, null=True, blank=True)
    service_affecting = models.CharField(max_length=10, null=True, blank=True)
    impact = models.TextField(null=True, blank=True)
    test_cases = models.TextField(null=True, blank=True)
    kpi_name = models.TextField(null=True, blank=True)
    kpi_spoc_night = models.CharField(max_length=100, null=True, blank=True)
    kpi_spoc_morning = models.CharField(max_length=100, null=True, blank=True)
    inter_domain_activity = models.CharField(max_length=10, null=True, blank=True)
    inter_domain_kpi_required = models.CharField(max_length=10, null=True, blank=True)
    inter_domain_measuring_kpis = models.TextField(null=True, blank=True)
    activity_type = models.CharField(max_length=200, null=True, blank=True)
    vendor = models.CharField(max_length=50, null=True, blank=True)
    protocol = models.CharField(max_length=100, null=True, blank=True)
    execution_type = models.CharField(max_length=50, null=True, blank=True)
    cli_availability = models.CharField(max_length=10, null=True, blank=True)
    team = models.CharField(max_length=100, null=True, blank=True)
    scheduled_start_date = models.DateTimeField(null=True, blank=True)
    scheduled_end_date = models.DateTimeField(null=True, blank=True)
    niam_ticket_required = models.CharField(max_length=10, null=True, blank=True)
    niam_node_type = models.CharField(max_length=100, null=True, blank=True)
    additional_info = models.TextField(null=True, blank=True)

    # --- Copy-on-Write (CoW) Architecture Fields ---
    # is_active = models.BooleanField(default=True, help_text="Indicates the current active version")
    # version = models.IntegerField(default=1, help_text="Version number of this record")
    # parent_reference = models.ForeignKey(
    #     'self', 
    #     on_delete=models.SET_NULL, 
    #     null=True, 
    #     blank=True, 
    #     related_name='historical_versions',
    #     help_text="Links to the previous version of this record"
    # )

    class Meta:
        db_table = "master_cr_database"
        # Enforce that only ONE active record can exist per cr_no (historical rows ignored)
        constraints = [
            UniqueConstraint(
                fields=['cr_no'], 
                condition=Q(is_active=True), 
                name='unique_active_master_cr_no'
            )
        ]

        indexes = [models.Index(fields=["cr_no", "is_active"])]

    # def save(self, *args, **kwargs):
    #     # CoW Save Override: Turn updates into insertions of a new active row
    #     if self.pk is not None:
    #         old_instance = MasterCRDatabase.objects.get(pk=self.pk)
    #         MasterCRDatabase.objects.filter(pk=self.pk).update(is_active=False)
    #         self.parent_reference_id = old_instance.pk
    #         self.version = old_instance.version + 1
    #         self.pk = None 
    #         self.is_active = True
    #     super().save(*args, **kwargs)


    # def save(self, *args, skip_cow=False,  **kwargs):
    #     if skip_cow:
    #         super().save(*args, **kwargs)
    #         return
        
    #     if self.pk is not None:
    #         # with transaction.atomic():
    #         #     old_instance = (MasterCRDatabase.objects
    #         #                     .select_for_update()
    #         #                     .get(pk=self.pk))
    #         #     MasterCRDatabase.objects.filter(pk=self.pk).update(is_active=False)
    #         #     self.parent_reference_id = old_instance.pk
    #         #     self.version = old_instance.version + 1
    #         #     self.pk = None
    #         #     self.is_active = True
    #         #     super().save(*args, **kwargs)
    #         kwargs.pop("force_insert", None)
    #         kwargs.pop("update_fields", None)
    #         old_instance = MasterCRDatabase.objects.get(pk=self.pk)
    #         MasterCRDatabase.objects.filter(pk=self.pk).update(is_active=False)
    #         self.parent_reference_id = old_instance.pk
    #         self.version = old_instance.version + 1
    #         self.pk = None
    #         self.is_active = True
    #     super().save(*args, **kwargs)
    #     # else:
    #     #     super().save(*args, **kwargs)


    # def save(self, *args, skip_cow=False,  **kwargs):
    #     if skip_cow:
    #         super().save(*args, **kwargs)
    #         return
        
    #     if self.pk is not None:
    #         kwargs.pop("force_insert", None)
    #         kwargs.pop("update_fields", None)
    #         # Force read and update to master to avoid replication lag
    #         old_instance = MasterCRDatabase.objects.using('default').get(pk=self.pk)
    #         MasterCRDatabase.objects.using('default').filter(pk=self.pk).update(is_active=False)
    #         self.parent_reference_id = old_instance.pk
    #         self.version = old_instance.version + 1
    #         self.pk = None
    #         self.is_active = True
    #     super().save(*args, **kwargs)

    def save(self, *args, skip_cow=False, **kwargs):
        """Save on ``"default"`` using CoW versioning instead of in-place updates.

        Overrides ``CoWModel.save``: when ``self.pk`` is set (and ``skip_cow``
        is False), locks and loads the existing row via ``.get()`` inside a
        ``"default"`` transaction, marks it inactive (updating ``updated_at``),
        and inserts a new active row with ``version + 1`` and
        ``parent_reference`` pointing to it. When ``self.pk`` is None, saves
        directly on ``"default"``.

        Args:
            *args: Positional arguments forwarded to ``Model.save``.
            skip_cow (bool): Perform a plain save on ``"default"`` without
                deactivating or linking a previous version.
            **kwargs: Keyword arguments forwarded to ``Model.save``
                (``force_insert`` and ``update_fields`` are stripped on CoW).

        Raises:
            MasterCRDatabase.DoesNotExist: If ``self.pk`` is not None,
                ``skip_cow`` is False, and no row with that pk exists.
        """
        if skip_cow:
            kwargs.setdefault("using", "default")
            super().save(*args, **kwargs)
            return

        if self.pk is not None:
            kwargs.pop("force_insert", None)
            kwargs.pop("update_fields", None)
            with transaction.atomic(using="default"):
                # Lock and read on primary DB so replica lag cannot revert CoW.
                old_instance = MasterCRDatabase.objects.using("default").select_for_update().get(pk=self.pk)
                MasterCRDatabase.objects.using("default").filter(pk=self.pk).update(
                    is_active=False, updated_at=timezone.now()
                )
                self.parent_reference_id = old_instance.pk
                self.version = old_instance.version + 1
                self.pk = None
                self.is_active = True
                kwargs["using"] = "default"
                super().save(*args, **kwargs)
        else:
            kwargs.setdefault("using", "default")
            super().save(*args, **kwargs)


    def __str__(self):
        """Return ``"<cr_no> (v<version>)"``."""
        return f"{self.cr_no} (v{self.version})"


class UserManagement(AbstractUser):
    """Custom user model extending ``AbstractUser`` with role and NIAM details.

    Configured as ``AUTH_USER_MODEL``. Adds a unique ``email``,
    ``employee_name`` and unique ``employee_signum``, ``role`` (one of
    ``ROLE_CHOICES``: ``Admin``, ``Validator``, ``Night-SPOC``, ``Executor``;
    defaults to ``Admin``), NIAM automation credentials (``niam_olm_id`` and
    ``niam_password``) and ``office_location`` used to pick the employee's
    holiday calendar. Role-based access control is enforced via
    ``dashboard.access`` rather than Django permissions alone.
    """

    ROLE_ADMIN = "Admin"
    ROLE_VALIDATOR = "Validator"
    ROLE_NIGHT_SPOC = "Night-SPOC"
    ROLE_EXECUTOR = "Executor"

    ROLE_CHOICES = [
        (ROLE_ADMIN, "Admin"),
        (ROLE_VALIDATOR, "Validator"),
        (ROLE_NIGHT_SPOC, "Night-SPOC"),
        (ROLE_EXECUTOR, "Executor"),
    ]

    email = models.EmailField("user mail id", unique=True)
    employee_name = models.CharField(max_length=150, null=True, blank=True)
    employee_signum = models.CharField(max_length=100, null=True, blank=True, unique=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_ADMIN)
    niam_olm_id = models.CharField(("NIAM OLM ID"), max_length=100, null=True, blank=True)
    niam_password = models.CharField(("NIAM Password"), max_length=255, null=True, blank=True)
    office_location = models.CharField(
        "Office location",
        max_length=100,
        blank=True,
        default="",
        help_text="Ericsson office used to select the holiday calendar.",
    )

    def __str__(self):
        """Return ``"<username> (<role>)"``."""
        return f"{self.username} ({self.role})"

# class CRWiseStatus(models.Model):
#     sno = models.IntegerField(null=True, blank=True)
#     execution_date = models.DateField(null=True, blank=True)
#     maintenance_window = models.CharField(max_length=50, null=True, blank=True)
#     cr_no = models.CharField(max_length=50, unique=True)
#     risk = models.CharField(max_length=100, null=True, blank=True)
#     activity_description = models.TextField(null=True, blank=True)
#     bpms_cr_yes_no = models.CharField(max_length=10, null=True, blank=True)
#     circle = models.CharField(max_length=50, null=True, blank=True)
#     region = models.CharField(max_length=50, null=True, blank=True)
#     technical_validator = models.CharField(max_length=100, null=True, blank=True)
#     CR_Hygiene_Checks = models.CharField(max_length=100, null=True, blank=True)
#     Install_Test_Plan_Downloads = models.CharField(max_length=100, null=True, blank=True)
#     MOP_Attachment = models.CharField(max_length=100, null=True, blank=True)
#     CR_Approvals = models.CharField(max_length=100, null=True, blank=True)
#     NIAM_Ticket = models.CharField(max_length=100, null=True, blank=True)

#     class Meta:
#             db_table = "cr_wise_status"
    
#     def __str__(self):
#         return self.cr_no


class CRWiseStatus(models.Model):
    """Per-CR hygiene and pre-execution checklist state with CoW versioning.

    Table ``cr_wise_status``. Unlike ``MasterCRDatabase``/``SelectedDateTable``,
    this model subclasses ``models.Model`` directly and declares its own CoW
    columns (``is_active``, ``version``, ``parent_reference``). The partial
    unique constraint ``unique_active_cr_wise_status_no`` ensures only one
    active row per ``cr_no`` while keeping prior versions for audit.

    The status-flag columns ``CR_Hygiene_Checks``, ``Install_Test_Plan_Downloads``,
    ``MOP_Attachment`` and ``CR_Approvals`` hold per-stage status strings written
    by their respective automation tasks (and read on the CR Wise Status page).
    ``cr_no`` is intentionally NOT globally unique at the column level.
    """

    sno = models.IntegerField(null=True, blank=True)
    execution_date = models.DateField(null=True, blank=True)
    maintenance_window = models.CharField(max_length=50, null=True, blank=True)
    
    # Critical: Unique constraint prevents duplicate CRs at DB level
    cr_no = models.CharField(max_length=50,) 
    
    risk = models.CharField(max_length=100, null=True, blank=True)
    activity_description = models.TextField(null=True, blank=True)
    bpms_cr_yes_no = models.CharField(max_length=10, null=True, blank=True)
    circle = models.CharField(max_length=50, null=True, blank=True)
    region = models.CharField(max_length=50, null=True, blank=True)
    technical_validator = models.CharField(max_length=100, null=True, blank=True)
    
    # Status Flags
    CR_Hygiene_Checks = models.CharField(max_length=100, null=True, blank=True)
    Install_Test_Plan_Downloads = models.CharField(max_length=100, null=True, blank=True)
    MOP_Attachment = models.CharField(max_length=100, null=True, blank=True)
    CR_Approvals = models.CharField(max_length=100, null=True, blank=True)

    # --- Copy-on-Write (CoW) Architecture Fields ---
    is_active = models.BooleanField(default=True, help_text="Indicates the current active version")
    version = models.IntegerField(default=1, help_text="Version number of this record")
    parent_reference = models.ForeignKey(
        'self', 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name='historical_versions',
        help_text="Links to the previous version of this record"
    )

    class Meta:
        db_table = "cr_wise_status"
        # Enforce that only ONE active status record can exist per cr_no
        constraints = [
            UniqueConstraint(
                fields=['cr_no'], 
                condition=Q(is_active=True), 
                name='unique_active_cr_wise_status_no'
            )
        ]

    # def save(self, *args, **kwargs):
    #     # CoW Save Override
    #     if self.pk is not None:
    #         old_instance = CRWiseStatus.objects.get(pk=self.pk)
    #         CRWiseStatus.objects.filter(pk=self.pk).update(is_active=False)
    #         self.parent_reference_id = old_instance.pk
    #         self.version = old_instance.version + 1
    #         self.pk = None 
    #         self.is_active = True
    #     super().save(*args, **kwargs)


    def save(self, *args, skip_cow=False, **kwargs):
        """Persist a new CoW version on ``"default"`` and link prior history.

        Args:
            *args: Positional arguments passed to ``Model.save``.
            skip_cow (bool): If True, do a plain save on ``"default"`` without
                deactivating existing rows or bumping ``version``.
            **kwargs: Keyword arguments passed to ``Model.save`` (``using`` is
                forced to ``"default"``; ``force_insert`` and ``update_fields``
                are removed when superseding an existing row).

        Details:
            All operations run in one ``transaction.atomic(using="default")``
            block. A non-None ``self.pk`` is looked up with ``select_for_update``
            via ``.filter().first()``; if found, that row is marked
            ``is_active=False`` and a new active row with ``version + 1`` (and
            ``parent_reference`` set to it) is inserted. Missing/non-set pks
            insert a fresh active v1 row. Unlike ``MasterCRDatabase.save``, a
            stale pk does not raise ``DoesNotExist``.
        """
        # CoW Save Override: deactivate the current active row and insert a new
        # version. Wrapped in a single transaction with a row lock so concurrent
        # task runs (multi-user) cannot flip the flag twice or create drift.
        if skip_cow:
            kwargs.setdefault("using", "default")
            super().save(*args, **kwargs)
            return

        with transaction.atomic(using="default"):
            old_instance = None
            if self.pk is not None:
                old_instance = (
                    CRWiseStatus.objects.using('default')
                    .select_for_update()
                    .filter(pk=self.pk)
                    .first()
                )

            if old_instance is not None:
                kwargs.pop("force_insert", None)
                kwargs.pop("update_fields", None)
                # Deactivate via .update() on primary so the flip never lags a read.
                CRWiseStatus.objects.using('default').filter(pk=self.pk).update(is_active=False)
                self.parent_reference_id = old_instance.pk
                self.version = (old_instance.version or 0) + 1
                self.pk = None
                self.is_active = True
            else:
                self.pk = None
                if not self.version:
                    self.version = 1
                self.is_active = True

            kwargs["using"] = "default"
            super().save(*args, **kwargs)
    
    def __str__(self):
        """Return ``"<cr_no> (v<version>)"``."""
        return f"{self.cr_no} (v{self.version})"


class FlagTable(models.Model):
    """Lightweight coordination flag row (``dashboard_flagtable``).

    Maps an external/source identifier (``source_id``, unique) to a Boolean
    ``status`` flag and a monotonically bumped ``version`` counter used by
    callers as a simple optimistic-locking token (clients compare versions to
    detect concurrent changes). Does not use Copy-on-Write.
    """

    source_id = models.CharField(max_length=50, unique=True)
    status = models.BooleanField(default=False)
    version = models.IntegerField(default=0) # Optimistic locking helper


class SelectedDateTable(CoWModel):
    """Selected/planned CR rows for specific execution dates, with CoW history.

    Table ``selected_date_table``. Shares the CR column layout with
    ``MasterCRDatabase`` and inherits ``is_active``, ``version``,
    ``parent_reference``, ``created_at`` and ``updated_at`` from ``CoWModel``.
    ``unique_active_selected_table_cr_no`` restricts each ``cr_no`` to one
    active row while preserving prior selections as inactive versions.

    Saving an active change also mirrors the CR fields into
    ``MasterCRDatabase`` (as a new CoW version there) inside the same
    ``"default"`` transaction so the planned selection and master repository
    stay consistent.
    """

    sno = models.IntegerField(null=True, blank=True)
    ms_project = models.CharField(max_length=100, null=True, blank=True)
    execution_date = models.DateField(null=True, blank=True)
    maintenance_window = models.CharField(max_length=50, null=True, blank=True)
    cr_no = models.CharField(max_length=50, blank=False)
    priority = models.CharField(max_length=50, null=True, blank=True)
    risk = models.CharField(max_length=100, null=True, blank=True)
    region = models.CharField(max_length=50, null=True, blank=True)
    circle = models.CharField(max_length=50, null=True, blank=True)
    node_details = models.TextField(null=True, blank=True)
    node_count = models.IntegerField(null=True, blank=True)
    activity_description = models.TextField(null=True, blank=True)
    bpms_cr_yes_no = models.CharField(max_length=10, null=True, blank=True)
    planning_status = models.CharField(max_length=50, null=True, blank=True)
    activity_executor = models.CharField(max_length=100, null=True, blank=True)
    auditor_name = models.CharField(max_length=100, null=True, blank=True)
    activity_status = models.CharField(max_length=100, null=True, blank=True)
    reason_for_rollback_cancel = models.TextField(null=True, blank=True)
    technical_validator = models.CharField(max_length=100, null=True, blank=True)
    service_affecting = models.CharField(max_length=10, null=True, blank=True)
    impact = models.TextField(null=True, blank=True)
    test_cases = models.TextField(null=True, blank=True)
    kpi_name = models.TextField(null=True, blank=True)
    kpi_spoc_night = models.CharField(max_length=100, null=True, blank=True)
    kpi_spoc_morning = models.CharField(max_length=100, null=True, blank=True)
    inter_domain_activity = models.CharField(max_length=10, null=True, blank=True)
    inter_domain_kpi_required = models.CharField(max_length=10, null=True, blank=True)
    inter_domain_measuring_kpis = models.TextField(null=True, blank=True)
    activity_type = models.CharField(max_length=200, null=True, blank=True)
    vendor = models.CharField(max_length=50, null=True, blank=True)
    protocol = models.CharField(max_length=100, null=True, blank=True)
    execution_type = models.CharField(max_length=50, null=True, blank=True)
    cli_availability = models.CharField(max_length=10, null=True, blank=True)
    team = models.CharField(max_length=100, null=True, blank=True)
    scheduled_start_date = models.DateTimeField(null=True, blank=True)
    scheduled_end_date = models.DateTimeField(null=True, blank=True)
    niam_ticket_required = models.CharField(max_length=10, null=True, blank=True)
    niam_node_type = models.CharField(max_length=100, null=True, blank=True)
    additional_info = models.TextField(null=True, blank=True)

    # is_active = models.BooleanField(default=True, help_text="Indicates the current active version")
    # version = models.IntegerField(default=1, help_text="Version number of this record")
    # parent_reference = models.ForeignKey(
    #     'self', 
    #     on_delete=models.SET_NULL, 
    #     null=True, 
    #     blank=True, 
    #     related_name='historical_versions',
    #     help_text="Links to the previous version of this record"
    # )

    class Meta:
        db_table = "selected_date_table"
        constraints = [
            UniqueConstraint(
                fields=['cr_no'], 
                condition=Q(is_active=True), 
                name='unique_active_selected_table_cr_no'
            )
        ]

        indexes = [models.Index(fields=["cr_no", "is_active"])]

    def __str__(self):
        """Return the CR number (``cr_no``)."""
        return self.cr_no

    def _after_cow_save(self, is_update):
        """Mirror this row into ``MasterCRDatabase`` after a ``CoWModel.save``.

        Invoked by ``CoWModel.save`` inside its transaction. Because
        ``SelectedDateTable.save`` clears ``self.pk`` before calling
        ``super().save()`` (which runs ``CoWModel.save`` without ``skip_cow``),
        ``CoWModel`` invokes this hook with ``is_update=False``, and then
        ``SelectedDateTable.save`` also calls ``_sync_to_master_cr_database``
        directly. Both paths delegate to the same idempotent-per-row sync helper.

        Args:
            is_update (bool): Forwarded to ``_sync_to_master_cr_database``.
        """
        self._sync_to_master_cr_database(is_update)

    # def save(self, *args, **kwargs):
    #     """
    #     Custom save method that implements Copy-on-Write (CoW) architecture
    #     and syncs changes to both SelectedDateTable and MasterCRDatabase.
    #     """
    #     # Flag to track if this is an update (not a new creation)
    #     is_update = self.pk is not None
        
    #     if is_update:
    #         # Step 1: Get the old instance before modification
    #         old_instance = SelectedDateTable.objects.get(pk=self.pk)
            
    #         # Step 2: Mark old version as inactive in SelectedDateTable
    #         SelectedDateTable.objects.filter(pk=self.pk).update(is_active=False)
            
    #         # Step 3: Prepare new version for SelectedDateTable
    #         self.parent_reference_id = old_instance.pk
    #         self.version = old_instance.version + 1
    #         self.pk = None  # Force insert as new row
    #         self.is_active = True
        
    #     # Step 4: Save to SelectedDateTable
    #     super().save(*args, **kwargs)
        
    #     # Step 5: Sync to MasterCRDatabase
    #     self._sync_to_master_cr_database(is_update)


    # def save(self, *args, **kwargs):
    #     with transaction.atomic():
    #         is_update = self.pk is not None
    #         if is_update:
    #             old_instance = (SelectedDateTable.objects
    #                             .select_for_update()
    #                             .get(pk=self.pk))
    #             SelectedDateTable.objects.filter(pk=self.pk).update(is_active=False)
    #             self.parent_reference_id = old_instance.pk
    #             self.version = old_instance.version + 1
    #             self.pk = None
    #             self.is_active = True
    #         super().save(*args, **kwargs)
    #         self._sync_to_master_cr_database(is_update)


    # def save(self, *args, skip_cow=False, **kwargs):
    #     if skip_cow:
    #         super().save(*args, **kwargs)
    #         return
    #     # is_update = self.pk is not None
    #     # if is_update:
    #     using = self._state.db or kwargs.get("using")
    #     old_instance = None
    #     if self.pk is not None:
    #         qs = SelectedDateTable.objects
    #         if using:
    #             qs = qs.using(using)
    #         old_instance = qs.filter(pk=self.pk).first()   # None-safe, no exception

    #     if old_instance is not None:
    #         # old_instance = SelectedDateTable.objects.get(pk=self.pk)
    #         SelectedDateTable.objects.filter(pk=self.pk).update(is_active=False)
    #         self.parent_reference_id = old_instance.pk
    #         self.version = old_instance.version + 1
    #         self.pk = None
    #         self.is_active = True

    #     else:
    #         # No existing row for this pk -> plain insert as a new active v1.
    #         # Clear any stale pk so the DB assigns a fresh one.
    #         self.pk = None
    #         if not self.version:
    #             self.version = 1
    #         self.is_active = True

    #     super().save(*args, **kwargs)
    #     if not skip_cow:  # only sync on the CoW path
    #         self._sync_to_master_cr_database(old_instance is not None)


    def save(self, *args, skip_cow=False, **kwargs):
        """Save a CoW version on ``"default"`` and sync ``MasterCRDatabase``.

        Runs the version flip and master sync in one
        ``transaction.atomic(using="default")`` transaction so a failure in
        either table rolls back both (preventing 0 or 2 active rows per CR or
        master/selection drift). Locks the prior row with ``select_for_update``;
        a non-existent pk is treated as a new active v1 row rather than raising.

        Args:
            *args: Positional arguments passed to the parent save.
            skip_cow (bool): If True, delegate straight to ``CoWModel.save``
                with ``skip_cow=True`` (plain save on ``"default"``, no master
                sync from this method).
            **kwargs: Keyword arguments passed to the parent save.

        Raises:
            ValueError: If ``cr_no`` is empty when master sync runs.
        """
        if skip_cow:
            super().save(*args, **kwargs)
            return

        # Single primary-DB transaction keeps selection and master CoW atomic.
        with transaction.atomic(using="default"):
            old_instance = None
            if self.pk is not None:
                old_instance = (SelectedDateTable.objects.using("default")
                                .select_for_update()
                                .filter(pk=self.pk).first())

            if old_instance is not None:
                SelectedDateTable.objects.using("default").filter(pk=self.pk).update(
                    is_active=False, updated_at=timezone.now()
                )
                self.parent_reference_id = old_instance.pk
                self.version = old_instance.version + 1
                self.pk = None
                self.is_active = True
            else:
                self.pk = None
                if not self.version:
                    self.version = 1
                self.is_active = True

            kwargs["using"] = "default"
            super().save(*args, **kwargs)
            self._sync_to_master_cr_database(old_instance is not None)

    # def _sync_to_master_cr_database(self, is_update):
    #     if not self.cr_no:
    #         raise ValueError("cr_no is required to sync to MasterCRDatabase")
    #     fields = dict(
    #         sno=self.sno, ms_project=self.ms_project, execution_date=self.execution_date,
    #         maintenance_window=self.maintenance_window, cr_no=self.cr_no, priority=self.priority,
    #         risk=self.risk, region=self.region, circle=self.circle, node_details=self.node_details,
    #         node_count=self.node_count, activity_description=self.activity_description,
    #         bpms_cr_yes_no=self.bpms_cr_yes_no, planning_status=self.planning_status,
    #         activity_executor=self.activity_executor, auditor_name=self.auditor_name,
    #         activity_status=self.activity_status, reason_for_rollback_cancel=self.reason_for_rollback_cancel,
    #         technical_validator=self.technical_validator, service_affecting=self.service_affecting,
    #         impact=self.impact, test_cases=self.test_cases, kpi_name=self.kpi_name,
    #         kpi_spoc_night=self.kpi_spoc_night, kpi_spoc_morning=self.kpi_spoc_morning,
    #         inter_domain_activity=self.inter_domain_activity,
    #         inter_domain_kpi_required=self.inter_domain_kpi_required,
    #         inter_domain_measuring_kpis=self.inter_domain_measuring_kpis,
    #         activity_type=self.activity_type, vendor=self.vendor, protocol=self.protocol,
    #         execution_type=self.execution_type, cli_availability=self.cli_availability,
    #         team=self.team, scheduled_start_date=self.scheduled_start_date,
    #         scheduled_end_date=self.scheduled_end_date, niam_ticket_required=self.niam_ticket_required,
    #         niam_node_type=self.niam_node_type, additional_info=self.additional_info,
    #     )

    #     with transaction.atomic():
    #         master_cr = (MasterCRDatabase.objects
    #                     .select_for_update()
    #                     .filter(cr_no=self.cr_no, is_active=True)
    #                     .first())

    #         if master_cr is None:
    #             # No active master: first insert for this cr_no
    #             MasterCRDatabase.objects.create(is_active=True, version=1, **fields)
    #             return

    #         # Active master exists. Apply new field values and let
    #         # MasterCRDatabase.save() perform the CoW versioning atomically.
    #         for key, value in fields.items():
    #             setattr(master_cr, key, value)
    #         master_cr.save()  # pk is set -> triggers CoW flip+insert inside this txn

    # def _sync_to_master_cr_database(self, is_update):
    #     if not self.cr_no:
    #         raise ValueError("cr_no is required to sync to MasterCRDatabase")

    #     fields = dict(
    #         sno=self.sno, ms_project=self.ms_project, execution_date=self.execution_date,
    #         maintenance_window=self.maintenance_window, cr_no=self.cr_no, priority=self.priority,
    #         risk=self.risk, region=self.region, circle=self.circle, node_details=self.node_details,
    #         node_count=self.node_count, activity_description=self.activity_description,
    #         bpms_cr_yes_no=self.bpms_cr_yes_no, planning_status=self.planning_status,
    #         activity_executor=self.activity_executor, auditor_name=self.auditor_name,
    #         activity_status=self.activity_status, reason_for_rollback_cancel=self.reason_for_rollback_cancel,
    #         technical_validator=self.technical_validator, service_affecting=self.service_affecting,
    #         impact=self.impact, test_cases=self.test_cases, kpi_name=self.kpi_name,
    #         kpi_spoc_night=self.kpi_spoc_night, kpi_spoc_morning=self.kpi_spoc_morning,
    #         inter_domain_activity=self.inter_domain_activity,
    #         inter_domain_kpi_required=self.inter_domain_kpi_required,
    #         inter_domain_measuring_kpis=self.inter_domain_measuring_kpis,
    #         activity_type=self.activity_type, vendor=self.vendor, protocol=self.protocol,
    #         execution_type=self.execution_type, cli_availability=self.cli_availability,
    #         team=self.team, scheduled_start_date=self.scheduled_start_date,
    #         scheduled_end_date=self.scheduled_end_date, niam_ticket_required=self.niam_ticket_required,
    #         niam_node_type=self.niam_node_type, additional_info=self.additional_info,
    #     )

    #     # NOTE: No new atomic() here. This method must run inside the caller's
    #     # transaction (SelectedDateTable.save already opens transaction.atomic()).
    #     # Nesting a second atomic created savepoints that could partially roll
    #     # back and leave master/replica drift (0 or 2 active rows per cr_no).

    #     # master_cr = (
    #     #     MasterCRDatabase.objects
    #     #     .filter(cr_no=self.cr_no, is_active=True)
    #     #     .first()
    #     # )

    #     # if master_cr is None:
    #     #     # No active master yet: first insert for this cr_no.
    #     #     MasterCRDatabase.objects.create(is_active=True, version=1, **fields)
    #     #     return

    #     # # Active master exists. Overlay the new field values on the fetched row,
    #     # # then let MasterCRDatabase.save() perform the CoW flip+insert.
    #     # # Because save() nulls the pk and inserts a new active row, we must NOT
    #     # # pass update_fields/force_insert here.
    #     # for key, value in fields.items():
    #     #     setattr(master_cr, key, value)

    #     # master_cr.save()  # pk is set -> triggers CoW versioning in the same txn
    #     # Runs inside the caller's transaction (SelectedDateTable.save).
    #     active = list(
    #         MasterCRDatabase.objects.filter(cr_no=self.cr_no, is_active=True)
    #     )

    #     if not active:
    #         # No active master: first insert. skip_cow avoids re-entering CoW.
    #         MasterCRDatabase(is_active=True, version=1, **fields).save(skip_cow=True)
    #         return

    #     # Deactivate ALL active rows for this cr_no FIRST (defends against
    #     # accidental duplicates), then insert the new active version.
    #     old = active[0]
    #     MasterCRDatabase.objects.filter(cr_no=self.cr_no, is_active=True).update(is_active=False)

    #     MasterCRDatabase(
    #         is_active=True,
    #         version=old.version + 1,
    #         parent_reference_id=old.pk,
    #         **fields,
    #     ).save(skip_cow=True)  # plain insert; old rows already deactivated


    def _sync_to_master_cr_database(self, is_update):
        """Upsert this CR's fields into ``MasterCRDatabase`` as a new CoW version.

        Must be called inside an open ``"default"`` transaction (as done by
        ``SelectedDateTable.save``); deliberately opens no inner atomic block so
        there is no independent savepoint that could commit master changes while
        rolling back the selection. Locks active master rows for ``cr_no`` with
        ``select_for_update().using('default')`` to serialise concurrent writers.

        Behaviour:
          - Empty ``cr_no``: raises ``ValueError`` before touching the DB.
          - No active master row: inserts a fresh active ``MasterCRDatabase``
            v1 row with ``skip_cow=True``.
          - Existing active row(s): picks the highest ``version`` as parent,
            logs a warning if drift left >1 active rows, deactivates ALL active
            rows for that ``cr_no`` on ``"default"``, and inserts one new active
            row (``version = old.version + 1``, ``parent_reference_id = old.pk``)
            via ``skip_cow=True``.

        Args:
            is_update (bool): Accepted for hook symmetry with ``_after_cow_save``;
                the sync logic keys off existing active master rows, not this flag.

        Raises:
            ValueError: If ``self.cr_no`` is empty or falsy.
        """
        if not self.cr_no:
            raise ValueError("cr_no is required to sync to MasterCRDatabase")

        fields = dict(
            sno=self.sno, ms_project=self.ms_project, execution_date=self.execution_date,
            maintenance_window=self.maintenance_window, cr_no=self.cr_no, priority=self.priority,
            risk=self.risk, region=self.region, circle=self.circle, node_details=self.node_details,
            node_count=self.node_count, activity_description=self.activity_description,
            bpms_cr_yes_no=self.bpms_cr_yes_no, planning_status=self.planning_status,
            activity_executor=self.activity_executor, auditor_name=self.auditor_name,
            activity_status=self.activity_status, reason_for_rollback_cancel=self.reason_for_rollback_cancel,
            technical_validator=self.technical_validator, service_affecting=self.service_affecting,
            impact=self.impact, test_cases=self.test_cases, kpi_name=self.kpi_name,
            kpi_spoc_night=self.kpi_spoc_night, kpi_spoc_morning=self.kpi_spoc_morning,
            inter_domain_activity=self.inter_domain_activity,
            inter_domain_kpi_required=self.inter_domain_kpi_required,
            inter_domain_measuring_kpis=self.inter_domain_measuring_kpis,
            activity_type=self.activity_type, vendor=self.vendor, protocol=self.protocol,
            execution_type=self.execution_type, cli_availability=self.cli_availability,
            team=self.team, scheduled_start_date=self.scheduled_start_date,
            scheduled_end_date=self.scheduled_end_date, niam_ticket_required=self.niam_ticket_required,
            niam_node_type=self.niam_node_type, additional_info=self.additional_info,
        ) # Keep your existing fields dictionary here

        # Force read to master and lock the active row(s) so two concurrent
        # writers cannot both deactivate + insert and create drift. This runs
        # inside the caller's transaction (SelectedDateTable.save -> atomic).
        active = list(
            MasterCRDatabase.objects.using('default')
            .select_for_update()
            .filter(cr_no=self.cr_no, is_active=True)
            .order_by("-version")
        )

        if not active:
            MasterCRDatabase(is_active=True, version=1, **fields).save(skip_cow=True)
            return

        old = active[0]
        if len(active) > 1:
            # Prior drift — collapse but surface it.
            logger.warning(
                "Multiple active MasterCRDatabase rows for cr_no=%s; collapsing.",
                self.cr_no,
            )

        # MasterCRDatabase(
        #     is_active=True,
        #     version=old.version + 1,
        #     parent_reference_id=old.pk,
        #     **fields,
        # ).save(skip_cow=True)
        MasterCRDatabase.objects.using("default").filter(
            cr_no=self.cr_no, is_active=True
        ).update(is_active=False, updated_at=timezone.now())

        # skip_cow=True: plain insert; active rows above were just deactivated.
        MasterCRDatabase(
            is_active=True,
            version=old.version + 1,
            parent_reference_id=old.pk,
            **fields,
        ).save(skip_cow=True)
        

class NIAMTicketGenerationTable(models.Model):
    """
    One row per CR per NIAM node, as shown on the NIAM Template Database page
    and written to the dated RITM Input workbook.

    Field order and verbose names mirror the 24 RITM_INPUT columns exactly (see
    NIAM_COLUMN_TO_FIELD_MAPPING); ``execution_date`` is the internal
    upsert/filter key and is not one of the displayed columns.
    """

    # Internal key (hidden from the page): CR execution date.
    execution_date = models.DateField(("Execution Date"), null=True)

    # 1..24 - RITM_INPUT columns, in canonical order.
    sno = models.IntegerField(("SL. No"), blank=True, null=True)
    request_type = models.CharField(("Request Type"), max_length=50, blank=True, null=True)
    node_managed_by = models.CharField(("Node Managed By"), max_length=50, blank=True, null=True)
    subtype = models.CharField(("Subtype"), max_length=50, blank=True, null=True)
    uid_type = models.CharField(("UID Type"), max_length=50, blank=True, null=True)
    policy_period = models.CharField(("Policy period"), max_length=50, blank=True, null=True)
    user_type = models.CharField(("User Type"), max_length=50, blank=True, null=True)
    request_ip = models.CharField(("Request IP>10 ?"), max_length=50, blank=True, null=True)
    business_justification = models.TextField(("Business Justification"), blank=True, null=True)
    sr_cr_start_date_time = models.DateTimeField(("SR_CR_Start Date-Time"), blank=True, null=True)
    sr_cr_end_date_time = models.DateTimeField(("SR_CR_End Date-Time"), blank=True, null=True)
    niam_access_start_date_time = models.DateTimeField(("NIAM Access Start Date"), blank=True, null=True)
    niam_access_end_date_time = models.DateTimeField(("NIAM Access END Date"), blank=True, null=True)
    execution_location = models.TextField(("Execution Location"), blank=True, null=True)
    sr_or_change_number = models.CharField(("SR OR CHANGE NO"), max_length=50, blank=True, null=True)
    activity_title = models.TextField(("Activity Title"), blank=True, null=True)
    node_details = models.TextField(("NIAM Nodes"), blank=True, null=True)
    requested_for_email = models.CharField(("Requested For(email)"), max_length=255, blank=True, null=True)
    activity_name = models.TextField(("Activity Name"), blank=True, null=True)
    project_name = models.TextField(("Project Name"), blank=True, null=True)
    request_for = models.CharField(("Request For"), max_length=50, blank=True, null=True)
    domain = models.CharField(("Domain"), max_length=50, blank=True, null=True)
    access_type = models.CharField(("Access Type"), max_length=50, blank=True, null=True)
    niam_ticket_status = models.CharField(("NIAM Ticket Status"), max_length=50, blank=True, null=True)
    failure_reason = models.TextField(("Failure Reason"), blank=True, null=True)

    class Meta:
        db_table = "niam_ticket_generation_table"

    def __str__(self):
        """Return the CR/SR number (``sr_or_change_number``), or ``""`` if unset."""
        return self.sr_or_change_number or ""


class NiamDomainsTable(models.Model):
    """Lookup list of NIAM domain names (``niam_domains_table``).

    Reference options for NIAM request dropdowns; seeded from
    ``dashboard.niam_seed`` and editable via admin/database maintenance.
    """

    sno = models.IntegerField(("SNO"), blank=True, null=True)
    domain = models.CharField(("Domain"), max_length=50, blank=True, null=True)

    class Meta:
        db_table = "niam_domains_table"

    def __str__(self):
        """Return the domain name."""
        return self.domain


class NIAMCircleTable(models.Model):
    """Lookup mapping from planning circles to NIAM circle identifiers.

    Table ``niam_circle_table``. ``circle`` is the source/planning circle label,
    while ``niam_circles`` (returned by ``__str__``) and ``circle_name`` hold the
    NIAM-specific circle code and display name used on NIAM forms.
    """

    sno = models.IntegerField(("SNO"), blank=True, null=True)
    circle = models.CharField(("Circle"), max_length=50, blank=True, null=True)
    niam_circles = models.CharField(("NIAM Circles"), max_length=50, blank=True, null=True)
    circle_name = models.CharField(("NIAM Circle Name"), max_length=50, blank=True, null=True)

    class Meta:
        db_table = "niam_circle_table"

    def __str__(self):
        """Return the NIAM circle identifier (``niam_circles``)."""
        return self.niam_circles


class NIAMProjectNameTable(models.Model):
    """Lookup list of valid NIAM project names (``niam_project_name_table``)."""

    sno = models.IntegerField(("SNO"), blank=True, null=True)
    project_name = models.CharField(("Project Name"), max_length=50, blank=True, null=True)

    class Meta:
        db_table = "niam_project_name_table"

    def __str__(self):
        """Return the project name."""
        return self.project_name


class NIAMRequestForTable(models.Model):
    """Lookup list of NIAM ``Request For`` categories (``niam_request_for_table``)."""

    sno = models.IntegerField(("SNO"), blank=True, null=True)
    request_for = models.CharField(("Request For"), max_length=50, blank=True, null=True)

    class Meta:
        db_table = "niam_request_for_table"

    def __str__(self):
        """Return the request-for label."""
        return self.request_for


class NIAMAccessTypeTable(models.Model):
    """Lookup list of NIAM access types (``niam_access_type_table``)."""

    sno = models.IntegerField(("SNO"), blank=True, null=True)
    access_type = models.CharField(("Access Type"), max_length=50, blank=True, null=True)

    class Meta:
        db_table = "niam_access_type_table"

    def __str__(self):
        """Return the access type label."""
        return self.access_type


class NIAMActivityNameTable(models.Model):
    """Lookup list of NIAM activity names (``niam_activity_name_table``)."""

    sno = models.IntegerField(("SNO"), blank=True, null=True)
    activity_name = models.CharField(("Activity Name"), max_length=255, blank=True, null=True)

    class Meta:
        db_table = "niam_activity_name_table"

    def __str__(self):
        """Return the activity name."""
        return self.activity_name


class RegionLock(models.Model):
    """
    Cross-user, DB-backed soft lock on a CR region.

    When a user selects a region on the CR Planning page the region is locked
    so every other logged-in user sees it disabled until the owner releases it
    (logout, uncheck, page unload) or the lock TTL expires (heartbeat lapse).
    """

    REGION_CHOICES = [
        ("north", "North"),
        ("west", "West"),
        ("east", "East"),
        ("south", "South"),
    ]

    region = models.CharField(max_length=20, choices=REGION_CHOICES, unique=True)
    locked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="region_locks",
    )
    session_key = models.CharField(max_length=64, blank=True, default="")
    locked_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "region_locks"

    def is_expired(self):
        """Check whether the soft lock's TTL has elapsed.

        Returns:
            bool: True if ``expires_at`` is less than or equal to current time.
        """
        return self.expires_at <= timezone.now()

    def __str__(self):
        """Return ``"<region> locked by <username>"`` (``unknown`` if no user)."""
        owner = self.locked_by.username if self.locked_by_id else "unknown"
        return f"{self.region} locked by {owner}"


class UserDeviceSession(models.Model):
    """The one active login session allowed per user.

    A newer login replaces this record and terminates the previous session, so
    the same account cannot stay signed in on two devices. The fingerprint is
    derived from a long-lived device cookie plus the User-Agent; the session
    key is the handle used to enforce the rule.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="device_session",
    )
    session_key = models.CharField(max_length=64, db_index=True)
    fingerprint = models.CharField(max_length=64, db_index=True)
    device_label = models.CharField(max_length=120, blank=True, default="")
    user_agent = models.TextField(blank=True, default="")
    ip_address = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "user_device_sessions"

    def __str__(self):
        """Return ``"<user_id>:<device_label or fingerprint prefix>"``."""
        return f"{self.user_id}:{self.device_label or self.fingerprint[:12]}"


class TeamAvailability(models.Model):
    """One availability status per team member per day.

    Team members are the existing ``UserManagement`` accounts; a row is
    upserted from the Team Availability page (Admin/Validator only) and the
    change is broadcast to other open pages over Channels.
    """

    STATUS_AVAILABLE = "Available"
    STATUS_ABSENT = "Absent"
    STATUS_BUFFER = "Buffer"
    STATUS_TRAINING = "Training"
    STATUS_CHOICES = [
        (STATUS_AVAILABLE, "Available"),
        (STATUS_ABSENT, "Absent"),
        (STATUS_BUFFER, "Buffer"),
        (STATUS_TRAINING, "Training"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="team_availability",
    )
    date = models.DateField(db_index=True)
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_AVAILABLE
    )
    note = models.CharField(max_length=255, blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "team_availability"
        constraints = [
            UniqueConstraint(
                fields=["user", "date"],
                name="unique_team_availability_user_date",
            )
        ]
        indexes = [
            models.Index(fields=["date", "status"], name="team_avail_date_status_idx"),
        ]

    def __str__(self):
        """Return ``"<user_id> <date>: <status>"``."""
        return f"{self.user_id} {self.date}: {self.status}"


class MailRecipient(models.Model):
    """To/Cc recipient directory per domain, circle and NOC.

    Maintained by Admin/Validator on the Mail ID Database page and used to
    prefill mail drafts. Unique per ``(domain, circle, noc)`` tuple, with an
    empty ``noc`` string representing a scope not tied to a specific NOC.
    """

    domain = models.CharField(max_length=100)
    circle = models.CharField(max_length=100)
    noc = models.CharField(max_length=100, blank=True, default="")
    to_emails = models.TextField(
        help_text="Comma or newline separated To recipients."
    )
    cc_emails = models.TextField(
        blank=True, default="", help_text="Comma or newline separated Cc recipients."
    )
    is_active = models.BooleanField(default=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mail_recipients"
        constraints = [
            UniqueConstraint(
                fields=["domain", "circle", "noc"],
                name="unique_mail_recipient_scope",
            )
        ]

    def __str__(self):
        """Return ``"<domain>/<circle>/<noc or '-'>"``."""
        return f"{self.domain}/{self.circle}/{self.noc or '-'}"


class MailJob(models.Model):
    """One mail task, ported from the Outlook multichannel demo.

    The first integrated channel is ``client``: the browser page hands the
    payload to the Outlook COM bridge (extension/native host or the
    ``127.0.0.1:8765`` helper fallback) and reports the result back to the
    ``api/mail/jobs/<pk>/result/`` endpoint. Jobs are queued (pending) and
    dispatched by the client page one at a time.

    Non-obvious fields and choices:
      - ``action``: ``create`` (save draft), ``send`` (compose and send), or
        ``reply`` (reply to an existing message in Outlook).
      - ``status`` lifecycle: ``pending`` -> ``processing`` -> ``done``/``failed``
        (``retry_count``, ``error`` and ``detail`` track failures/transport info).
      - Reply targeting: ``reply_target`` chooses the currently selected/open
        Outlook mail (``current``) versus searching the mailbox (``search``).
        For ``search``, ``reply_match`` selects Message-ID lookup
        (``in_reply_to``) versus subject search (``subject_match`` comparison
        after stripping RE:/FW: prefixes, restricted to ``reply_within_days``).
      - ``reply_mode`` (``reply``/``reply_all``) and ``recipient_mode``
        (``keep``/``replace``/``add``) control how original recipients are treated.
    """

    CHANNEL_CLIENT = "client"
    CHANNEL_CHOICES = [(CHANNEL_CLIENT, "Client machine (Outlook COM bridge)")]

    ACTION_CREATE = "create"
    ACTION_SEND = "send"
    ACTION_REPLY = "reply"
    ACTION_CHOICES = [
        (ACTION_CREATE, "Create draft"),
        (ACTION_SEND, "Send"),
        (ACTION_REPLY, "Reply"),
    ]

    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_DONE = "done"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_DONE, "Done"),
        (STATUS_FAILED, "Failed"),
    ]

    REPLY_MATCH_MESSAGE_ID = "message_id"
    REPLY_MATCH_SUBJECT = "subject"
    REPLY_MATCH_CHOICES = [
        (REPLY_MATCH_MESSAGE_ID, "Message-ID (In-Reply-To)"),
        (REPLY_MATCH_SUBJECT, "Subject + recency"),
    ]

    SUBJECT_MATCH_ENDSWITH = "endswith"
    SUBJECT_MATCH_STARTSWITH = "startswith"
    SUBJECT_MATCH_CONTAINS = "contains"
    SUBJECT_MATCH_EXACT = "exact"
    SUBJECT_MATCH_CHOICES = [
        (SUBJECT_MATCH_ENDSWITH, "Ends with (default)"),
        (SUBJECT_MATCH_STARTSWITH, "Starts with"),
        (SUBJECT_MATCH_CONTAINS, "Contains"),
        (SUBJECT_MATCH_EXACT, "Exact"),
    ]

    REPLY_MODE_REPLY = "reply"
    REPLY_MODE_REPLY_ALL = "reply_all"
    REPLY_MODE_CHOICES = [
        (REPLY_MODE_REPLY, "Reply"),
        (REPLY_MODE_REPLY_ALL, "Reply all"),
    ]

    RECIPIENT_KEEP = "keep"
    RECIPIENT_REPLACE = "replace"
    RECIPIENT_ADD = "add"
    RECIPIENT_MODE_CHOICES = [
        (RECIPIENT_KEEP, "Keep original recipients"),
        (RECIPIENT_REPLACE, "Replace with To/Cc/Bcc fields"),
        (RECIPIENT_ADD, "Add To/Cc/Bcc fields to original recipients"),
    ]

    REPLY_TARGET_CURRENT = "current"
    REPLY_TARGET_SEARCH = "search"
    REPLY_TARGET_CHOICES = [
        (REPLY_TARGET_CURRENT, "Currently selected/open mail in Outlook"),
        (REPLY_TARGET_SEARCH, "Search mailbox (Message-ID / subject + recency)"),
    ]

    channel = models.CharField(
        max_length=16, choices=CHANNEL_CHOICES, default=CHANNEL_CLIENT
    )
    action = models.CharField(
        max_length=16, choices=ACTION_CHOICES, default=ACTION_CREATE
    )
    to = models.TextField(blank=True, default="")
    cc = models.TextField(blank=True, default="")
    bcc = models.TextField(blank=True, default="")
    subject = models.CharField(max_length=500, blank=True, default="")
    body = models.TextField(blank=True, default="")
    body_is_html = models.BooleanField(
        default=False,
        help_text="Treat the body as HTML (tables, formatting, inline images).",
    )
    in_reply_to = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="Internet Message-ID of the message being replied to.",
    )
    reply_match = models.CharField(
        max_length=16,
        choices=REPLY_MATCH_CHOICES,
        default=REPLY_MATCH_MESSAGE_ID,
        help_text="How to locate the original message for a reply.",
    )
    reply_within_days = models.PositiveIntegerField(
        default=7,
        help_text="Only consider original messages received within this many days.",
    )
    reply_mode = models.CharField(
        max_length=16, choices=REPLY_MODE_CHOICES, default=REPLY_MODE_REPLY
    )
    recipient_mode = models.CharField(
        max_length=16, choices=RECIPIENT_MODE_CHOICES, default=RECIPIENT_KEEP
    )
    reply_target = models.CharField(
        max_length=16, choices=REPLY_TARGET_CHOICES, default=REPLY_TARGET_CURRENT
    )
    subject_match = models.CharField(
        max_length=16,
        choices=SUBJECT_MATCH_CHOICES,
        default=SUBJECT_MATCH_ENDSWITH,
        help_text="How the subject is compared for reply search (after RE:/FW: stripping).",
    )
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    retry_count = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    detail = models.TextField(blank=True, default="", help_text="Transport info or client response.")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="mail_jobs",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "mail_jobs"
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="mail_jobs_status_created_idx"),
        ]

    def __str__(self):
        """Return ``"#<pk> [<channel>/<action>] <subject>"``."""
        return f"#{self.pk} [{self.channel}/{self.action}] {self.subject or '(no subject)'}"

    def payload(self, request=None) -> dict:
        """Build the JSON-serialisable payload handed to the Outlook COM bridge.

        Includes all compose/reply fields plus serialised lists of related
        ``attachments`` and ``inline_images`` (each with ``url`` pointing to
        this app's download endpoints). Related managers are queried lazily,
        so callers fetching many jobs should prefetch ``attachments`` and
        ``inline_images`` to avoid N+1 queries.

        Args:
            request (HttpRequest | None): Optional current request used to build
                absolute download URLs via ``request.build_absolute_uri``.
                When None (e.g. CLI/background contexts), each URL is None.

        Returns:
            dict: Bridge payload with keys ``job_id``, ``action``, ``to``,
                ``cc``, ``bcc``, ``subject``, ``body``, ``html``,
                ``inline_images``, ``in_reply_to``, ``reply_match``,
                ``subject_match``, ``reply_within_days``, ``reply_mode``,
                ``recipient_mode``, ``reply_target`` and ``attachments``.
        """
        attachments = []
        for att in self.attachments.all():
            url = None
            if request is not None:
                url = request.build_absolute_uri(
                    f"/api/mail/jobs/{self.pk}/attachments/{att.pk}/"
                )
            attachments.append(
                {
                    "name": att.original_name,
                    "size": att.file.size if att.file else 0,
                    "url": url,
                }
            )
        inline_images = []
        for img in self.inline_images.all():
            url = None
            if request is not None:
                url = request.build_absolute_uri(
                    f"/api/mail/jobs/{self.pk}/inline-images/{img.pk}/"
                )
            inline_images.append(
                {
                    "content_id": img.content_id,
                    "name": img.original_name,
                    "content_type": img.content_type,
                    "url": url,
                }
            )
        return {
            "job_id": self.pk,
            "action": self.action,
            "to": self.to,
            "cc": self.cc,
            "bcc": self.bcc,
            "subject": self.subject,
            "body": self.body,
            "html": self.body_is_html,
            "inline_images": inline_images,
            "in_reply_to": self.in_reply_to,
            "reply_match": self.reply_match,
            "subject_match": self.subject_match,
            "reply_within_days": self.reply_within_days,
            "reply_mode": self.reply_mode,
            "recipient_mode": self.recipient_mode,
            "reply_target": self.reply_target,
            "attachments": attachments,
        }


class MailAttachment(models.Model):
    """File attachment belonging to a ``MailJob`` (``dashboard_mailattachment``).

    Stored under ``mail/attachments/<YYYY>/<MM>/<DD>/``; ``original_name``
    preserves the filename shown to recipients. Deleted along with its job.
    """

    job = models.ForeignKey(MailJob, related_name="attachments", on_delete=models.CASCADE)
    file = models.FileField(upload_to="mail/attachments/%Y/%m/%d/")
    original_name = models.CharField(max_length=255)

    def __str__(self):
        """Return the original attachment filename."""
        return self.original_name


class MailInlineImage(models.Model):
    """An image referenced as cid:<content_id> inside an HTML body.

    ``content_id`` matches the ``cid:`` reference in ``MailJob.body`` so the
    Outlook bridge can attach and embed the file inline rather than as a
    separate attachment. ``content_type`` stores its MIME type if known.
    """

    job = models.ForeignKey(MailJob, related_name="inline_images", on_delete=models.CASCADE)
    file = models.FileField(upload_to="mail/inline_images/%Y/%m/%d/")
    original_name = models.CharField(max_length=255)
    content_id = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100, blank=True, default="")

    def __str__(self):
        """Return ``"<original_name> (<content_id>)"``."""
        return f"{self.original_name} ({self.content_id})"


class HolidayCalendar(models.Model):
    """One public holiday for an Ericsson office on a given date.

    Imported from Ericsson holiday calendar files (Excel/CSV/PDF via
    ``dashboard.utils.holiday_import``) and rendered in the Team Management
    calendar. Weekends are derived from the date, not stored here. Unique per
    ``(date, office_location)``; ``source`` records the originating file/name.
    """

    date = models.DateField(db_index=True)
    name = models.CharField(max_length=200)
    office_location = models.CharField(max_length=100, db_index=True)
    year = models.IntegerField(db_index=True)
    source = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "holiday_calendar"
        ordering = ["date", "office_location"]
        constraints = [
            UniqueConstraint(
                fields=["date", "office_location"],
                name="unique_holiday_date_office",
            )
        ]

    def __str__(self):
        """Return ``"<date> <name> (<office_location>)"``."""
        return f"{self.date} {self.name} ({self.office_location})"


class HolidayMaster(models.Model):
    """Global holiday shared by every user, regardless of office.

    Populated from EGI holiday calendar uploads (one row per date). Team
    Availability merges these with the office-specific ``HolidayCalendar``
    rows, so anything saved here is visible to all users. Unique per date;
    ``source`` records the originating file/name.
    """

    date = models.DateField(db_index=True)
    name = models.CharField(max_length=200)
    year = models.IntegerField(db_index=True)
    source = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "holiday_master"
        ordering = ["date"]
        constraints = [
            UniqueConstraint(fields=["date"], name="unique_holiday_master_date")
        ]

    def __str__(self):
        """Return ``"<date> <name>"``."""
        return f"{self.date} {self.name}"
        