"""Validator-level feature routes (included from dashboard/urls.py)."""

from django.urls import path

from dashboard.features.validator.team_availability_exports import (
    team_availability_analysis_export,
)

urlpatterns = [
    path(
        "api/team/availability/analysis/export/",
        team_availability_analysis_export,
        name="team_availability_analysis_export",
    ),
]
