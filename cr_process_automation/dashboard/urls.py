from django.urls import include, path
from . import views
from dashboard.Region_CRs import views as Region_views
from dashboard.CR_Wise_Status import views as CR_Wise_Status_views
# from dashboard.vendor_dashboard import views as VendorDashboard_views
# from dashboard.vendor_dashboard.views import vendor_dashboard_view, vendor_dashboard_data
from dashboard.Night_Execution import views as NightExecution_views
from dashboard.Team import views as Team_views
from dashboard.Mail import views as Mail_views
from dashboard.Mail import bridge as Mail_bridge
from dashboard.features.admin import urls as admin_feature_urls
from dashboard.features.validator import urls as validator_feature_urls
from dashboard.features.night_spoc import urls as night_spoc_feature_urls


urlpatterns = [
    path("", include(admin_feature_urls)),
    path("", include(validator_feature_urls)),
    path("", include(night_spoc_feature_urls)),
    path("", views.login_view, name="login"),
    path("login/", views.login_view, name="login"),
    path("health", views.health_check, name="health"),
    path("health/", views.health_check, name="health_slash"),
    path("logout/", views.logout_view, name="logout"),
    # path("*logout/", views.logout_view, name="logout"),
    path("home/", views.home_view, name="home"),
    path("planning/", views.cr_planning_view, name="cr_planning"),
    path("contact-us/", views.contact_us_view, name="contact_us"),
    path("dashboard/", views.dashboard_view, name="dashboard"),
    # Operations admin dashboard replaces the default Django admin index;
    # Django's model CRUD admin is mounted at /admin/models/.
    path("admin/", views.admin_dashboard_view, name="admin_dashboard"),
    path("api/admin/dashboard-data/", views.admin_dashboard_data, name="admin_dashboard_data"),
    path("api/admin/user-logs/", views.admin_user_logs, name="admin_user_logs"),
    # path('night-execution/', views.night_execution_view, name='night_execution'),
    path('night-spoc/', views.night_spoc_view, name='night_spoc'),
    path('execution/', views.cr_execution_view, name='cr_execution'),
    path('itsm-tasks/', views.itsm_tasks_view, name='itsm_tasks'),
    path('niam-ticket-status/', views.niam_ticket_status_view, name='niam_ticket_status'),
    path('region-crs/', Region_views.region_crs_view, name='region_crs'),
    path('cr_history/', Region_views.cr_history_view, name='cr_history'),
    # path('api/task/upload/<int:task_id>/', views.upload_task_file, name='upload_task_file'),
    path('api/task/start/<int:task_id>/', views.start_task, name='start_task'),
    path('api/task/dashboard-data/', views.task_dashboard_data, name='task_dashboard_data'),
    path('download/task/<int:task_id>/', views.download_task_output, name='download_task_output'),

    # Cross-user region locks (CR Planning page)
    path('api/region-locks/acquire/', views.acquire_region_locks, name='acquire_region_locks'),
    path('api/region-locks/release/', views.release_region_locks, name='release_region_locks'),
    path('api/region-locks/status/', views.region_lock_status, name='region_lock_status'),
    path('api/region-selection/', views.region_selection, name='region_selection'),

    # Data APIs owned by one role-gated page carry @module_access_json in their
    # views modules. Task-lifecycle endpoints (start_task, task_dashboard_data,
    # submit_otp, submit_password, acknowledge_alert, download_task_output,
    # replica_sync_status), self-service credential/password updates and
    # health/login/logout are shared across roles (with run-ownership or self
    # checks) and are intentionally NOT module-gated.
    # path("import-master-cr/", views.import_master_cr_view, name="import-master-cr")
    # path('playwright-auth-iframe/', views.playwright_auth_iframe, name='playwright_auth_iframe'),
    path('filter-region-crs/', views.filter_region_crs, name="filter_region_crs"),
    path('region-crs/fetch-region-cr-details/', Region_views.fetch_region_cr_details, name='fetch_region_cr_details'),
    path('cr_history/fetch-region-cr-details/', Region_views.fetch_region_cr_details, name='fetch_region_cr_details'),
    path("region-crs/save-region-cr-details", Region_views.save_region_cr_details, name="save_region_cr_details"),
    path('fetch-cr-history/', Region_views.fetch_cr_history, name='fetch_cr_history'),
    path('download-cr-history/', Region_views.download_cr_history, name='download_cr_history'),
    
    path('playwright-auth-iframe/', views.playwright_auth_iframe, name='playwright_auth_iframe'),
    path("playwright-password-iframe/", views.playwright_password_iframe, name="playwright_password_iframe"),
    path("playwright-notice-iframe/", views.playwright_notice_iframe, name="playwright_notice_iframe"),
    path("playwright-alert-iframe/", views.playwright_alert_iframe, name="playwright_alert_iframe"),

    path("api/task/submit-otp/<int:task_id>/", views.submit_otp, name="submit_otp"),
    path("api/task/submit-password/<int:task_id>/", views.submit_password, name="submit_password"),  # NEW
    path("api/task/acknowledge-alert/<int:task_id>/", views.acknowledge_alert, name="acknowledge_alert"),
    
    path('cr_wise_status/', CR_Wise_Status_views.cr_wise_status, name='cr_wise_status'),
    path('fetch-cr-wise-status/', CR_Wise_Status_views.fetch_cr_wise_status, name='fetch_cr_wise_status'),
    # CHANGED: new URL
    path("fetch-user-options/", views.fetch_user_options, name="fetch_user_options"),
    
    path('api/replica-sync-status/<str:sync_id>/', views.check_replica_sync_status, name='replica_sync_status'),


    #  path('dashboard/vendor-wise/', VendorDashboard_views.vendor_dashboard_view, name='vendor_dashboard'),
    # path('api/dashboard/vendor-wise-data/', VendorDashboard_views.vendor_dashboard_data, name='vendor_dashboard_data'),
    # path("vendor-dashboard/", vendor_dashboard_view, name="vendor_dashboard_view"),
    # path("api/dashboard/vendor-wise-data/", vendor_dashboard_data, name="vendor_dashboard_data"),

    path('night-execution/', NightExecution_views.night_execution, name='night_execution'),
    path('night-execution/fetch-crs/', NightExecution_views.fetch_night_execution_crs, name='fetch_night_execution_crs'),
    path('night-execution/fetch-cr-status/', NightExecution_views.fetch_night_cr_status, name='fetch_night_cr_status'),
    path('night-execution/start-task/', NightExecution_views.start_night_execution_task, name='start_night_execution_task'),

    # path('night-execution/start-status/', NightExecution_views.start_night_cr_status, name='start_night_cr_status'),
    path('night-execution/status-result/', NightExecution_views.night_cr_status_result, name='night_cr_status_result'),
    path('night-execution/submit-password/', NightExecution_views.submit_night_password, name='submit_night_password'),
    path('night-execution/submit-otp/', NightExecution_views.submit_night_otp, name='submit_night_otp'),
    path('night-execution/password-iframe/', NightExecution_views.night_password_iframe, name='night_password_iframe'),
    path('night-execution/otp-iframe/', NightExecution_views.night_otp_iframe, name='night_otp_iframe'),
    path('night-execution/notice-iframe/', NightExecution_views.night_notice_iframe, name='night_notice_iframe'),
    path('night-execution/alert-iframe/', NightExecution_views.night_alert_iframe, name='night_alert_iframe'),
    path('night-execution/acknowledge-alert/', NightExecution_views.night_acknowledge_alert, name='night_acknowledge_alert'),


    path("vendor-wise-analysis/", views.vendor_wise_analysis_view, name="vendor_wise_analysis"),
    path("fetch-vendor-wise-analysis/", views.fetch_vendor_wise_analysis, name="fetch_vendor_wise_analysis"),
    path("cr-success-rate-analysis/", views.cr_success_rate_analysis_view,name="cr_success_rate_analysis"),
    path("fetch-cr-success-rate-analysis/", views.fetch_cr_success_rate_analysis, name="fetch_cr_success_rate_analysis"),
    path("team-performance-analysis/", views.team_performance_analysis_view, name="team_performance_analysis"),
    path("fetch-team-performance-analysis/", views.fetch_team_performance_analysis, name="fetch_team_performance_analysis"),
    path("automation-cr-analysis/", views.automation_cr_analysis_view, name="automation_cr_analysis"),
    path("fetch-automation-cr-analysis/", views.fetch_automation_cr_analysis, name="fetch_automation_cr_analysis"),
    path("niam-template-db/", views.niam_template_db_view, name="niam_template_db"),
    path("fetch-niam-template-data/", views.fetch_niam_template_data, name="fetch_niam_template_data"),
    path("download-niam-template/", views.download_niam_template, name="download_niam_template"),
    path("api/niam/fetch-crs/", views.start_niam_fetch_crs, name="start_niam_fetch_crs"),
    path("api/niam/generate-ticket/", views.start_niam_ticket_generation, name="start_niam_ticket_generation"),
    path("api/niam/save-changes/", views.save_niam_template_changes, name="save_niam_template_changes"),
    path("niam-credentials/", views.niam_credentials_view, name="niam_credentials"),
    path("api/user/update-niam-credentials/", views.update_niam_credentials, name="update_niam_credentials"),
    path("change-password/", views.change_password_view, name="change_password"),
    path("api/user/update-password/", views.update_password, name="update_password"),

    # ── Team Management (Admin/Validator) ──────────────────────────────────
    path('team/availability/', Team_views.team_availability_view, name='team_availability'),
    path('team/availability/analysis/', Team_views.team_availability_analysis_view, name='team_availability_analysis'),
    # Legacy Team Calendar URL kept as a 302 redirect to Team Availability.
    path('team/calendar/', Team_views.team_calendar_view, name='team_calendar'),
    path('api/team/availability/bulk-update/', Team_views.team_availability_bulk_update, name='team_availability_bulk_update'),
    path('api/team/availability/analysis/', Team_views.team_availability_analysis_data, name='team_availability_analysis_data'),
    path('api/team/holidays/upload/', Team_views.team_holiday_upload, name='team_holiday_upload'),
    path('api/team/holidays/sync/', Team_views.team_holiday_sync, name='team_holiday_sync'),

    # ── Mail (Mail Center page removed; mail job APIs stay for backend use) ──
    path('mail/recipients/', Mail_views.mail_id_database_view, name='mail_id_database'),
    path('mail-bridge/', Mail_views.mail_bridge_view, name='mail_bridge'),
    path('mail/client-bridge/downloads/', Mail_bridge.client_bridge_downloads, name='client_bridge_downloads'),
    path('mail/client-bridge/extension.zip', Mail_bridge.client_bridge_extension_zip, name='client_bridge_extension_zip'),
    path('mail/client-bridge/client.zip', Mail_bridge.client_bridge_package_zip, name='client_bridge_package_zip'),
    path('api/mail/jobs/', Mail_views.mail_jobs, name='mail_jobs'),
    path('api/mail/jobs/<int:pk>/payload/', Mail_views.mail_job_payload, name='mail_job_payload'),
    path('api/mail/jobs/<int:pk>/claim/', Mail_views.mail_job_claim, name='mail_job_claim'),
    path('api/mail/jobs/<int:pk>/result/', Mail_views.mail_job_result, name='mail_job_result'),
    path('api/mail/jobs/<int:pk>/attachments/<int:att_pk>/', Mail_views.mail_attachment, name='mail_attachment'),
    path('api/mail/jobs/<int:pk>/inline-images/<int:img_pk>/', Mail_views.mail_inline_image, name='mail_inline_image'),
    path('api/mail/recipients/', Mail_views.mail_recipients, name='mail_recipients'),
    path('api/mail/recipients/<int:pk>/', Mail_views.mail_recipient_detail, name='mail_recipient_detail'),
]
