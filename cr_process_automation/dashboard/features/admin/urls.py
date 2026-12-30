"""Admin-only feature routes (included from dashboard/urls.py)."""

from django.urls import path

from dashboard.features.admin import logs

urlpatterns = [
    path("admin/logs/files/", logs.admin_log_files, name="admin_log_files"),
    path("admin/logs/view/", logs.admin_log_view, name="admin_log_view"),
    path("admin/logs/download/", logs.admin_log_download, name="admin_log_download"),
]
