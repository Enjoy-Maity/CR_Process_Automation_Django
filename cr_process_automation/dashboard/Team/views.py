"""Team Management views: daily availability entry and availability analysis.

Team members are the existing ``UserManagement`` accounts. Access is limited
to Admin/Validator through the shared navigation registry
(``dashboard.access``).
"""

from datetime import date

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone

from dashboard import access
from dashboard.models import TeamAvailability, UserManagement


def _page_context(request, selected_option):
    """Shared shell context for pages extending ``base_module.html``."""
    return {
        "selected_option": selected_option,
        "user_name": request.user.get_full_name() or request.user.username,
        "user_role": access.user_role(request.user),
        "menu_items": access.menu_items_for_user(request.user),
        "menu_sections": access.nav_sections_for_user(request.user),
    }


@login_required(login_url="login")
@access.module_access("team_availability")
def team_availability_view(request):
    """Daily availability entry page (Admin/Validator)."""
    today = timezone.localdate()
    availability = {
        row.user_id: row.status
        for row in TeamAvailability.objects.using("default").filter(date=today)
    }
    ctx = _page_context(request, "team_availability")
    ctx.update(
        {
            "today": today.isoformat(),
            "members": UserManagement.objects.filter(is_active=True).order_by(
                "employee_name", "username"
            ),
            "status_choices": TeamAvailability.STATUS_CHOICES,
            "availability": availability,
        }
    )
    return render(request, "dashboard/team_availability.html", ctx)


@login_required(login_url="login")
@access.module_access("team_availability_analysis")
def team_availability_analysis_view(request):
    """Availability trends for the day / 1m / 3m / 6m / 1y (Admin/Validator)."""
    ctx = _page_context(request, "team_availability_analysis")
    return render(request, "dashboard/team_availability_analysis.html", ctx)


@login_required(login_url="login")
@access.module_access_json("team_availability")
def team_availability_bulk_update(request):
    """Persist availability for many members at once (POST JSON)."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    return JsonResponse({"error": "not implemented yet"}, status=501)


@login_required(login_url="login")
@access.module_access_json("team_availability_analysis")
def team_availability_analysis_data(request):
    """Aggregated availability data for the analysis page (GET)."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)
    return JsonResponse({"error": "not implemented yet"}, status=501)
