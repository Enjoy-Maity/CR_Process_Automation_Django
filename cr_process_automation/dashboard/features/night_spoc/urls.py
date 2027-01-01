"""Night-SPOC feature routes (included from dashboard/urls.py)."""

from django.urls import path

from dashboard.features.night_spoc import cr_board, niam_tickets

urlpatterns = [
    path("api/night-spoc/crs/", cr_board.night_spoc_crs, name="night_spoc_crs"),
    path(
        "api/night-spoc/cr-status/",
        cr_board.night_spoc_cr_status,
        name="night_spoc_cr_status",
    ),
    path(
        "api/night-spoc/niam-tickets/",
        niam_tickets.night_spoc_niam_tickets,
        name="night_spoc_niam_tickets",
    ),
]
