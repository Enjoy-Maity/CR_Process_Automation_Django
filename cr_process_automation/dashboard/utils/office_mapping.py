"""Office-location <-> holiday-calendar label mapping.

The EGI holiday calendar has one column per office/state (``DEL/HR``,
``UP /Noida/ Uttrakhand``, ``KK``, ...). This module is the single source of
truth translating those labels (and their common spelling variants) to the
canonical office names used by Team Availability
(``dashboard.Team.views.OFFICE_LOCATIONS``) and normalising region-only labels
that have no city office.

Edit ``CALENDAR_OFFICE_ALIASES`` / ``REGION_CALENDAR_ALIASES`` to change the
mapping - nothing else hard-codes these labels.
"""

from __future__ import annotations

# Canonical city office -> EGI column labels (and known spelling variants).
CALENDAR_OFFICE_ALIASES = {
    "India - Gurugram": ("DEL/HR", "DELHR", "Delhi", "Haryana"),
    "India - Noida": ("UP /Noida/ Uttrakhand", "UP.Noida/ Uthakhand"),
    "India - Hyderabad": ("AP / Tel", "AP / Tal", "Telangana"),
    "India - Chennai": ("TN", "Tamil Nadu"),
    "India - Kolkata": ("West Bengal",),
    "India - Pune": ("MH /Pune/Goa/Guj / MP/ CG", "MH /Puna/Dha/Guj / MHI CO"),
    "India - Bengaluru": ("KK", "Karnataka"),
}

# Region-only labels: no matching city in OFFICE_LOCATIONS, so the region is
# its own calendar label (selectable in the office filter through DB values).
REGION_CALENDAR_ALIASES = {
    "Punjab": ("Punjab",),
    "J&K": ("J&K", "J.BK"),
    "HP": ("HP",),
    "RAJ": ("RAJ",),
    "Kerala": ("Kerala", "Karala"),
    "Odisha": ("Odisha",),
    "Bihar / JHK": ("Bihar / JHK", "Bihar / JNK"),
    "NESA": ("NESA",),
}


def _build_label_map() -> dict:
    mapping = {}
    for office, labels in CALENDAR_OFFICE_ALIASES.items():
        for label in labels:
            mapping[label.casefold()] = office
    for region, labels in REGION_CALENDAR_ALIASES.items():
        for label in labels:
            mapping[label.casefold()] = region
    return mapping


# City office -> Indian state(s) served by its EGI calendar column. Researched
# from Ericsson India's published office locations (2026-12): Gurugram/New Delhi
# = Haryana/Delhi, Noida = Uttar Pradesh (column also covers Uttarakhand),
# Bengaluru = Karnataka, Chennai = Tamil Nadu, Kolkata = West Bengal,
# Hyderabad = Telangana/Andhra Pradesh, Pune & Mumbai = Maharashtra (the MH
# column also groups Goa, Gujarat, Madhya Pradesh and Chhattisgarh),
# Jaipur = Rajasthan (region column RAJ).
OFFICE_INDIAN_STATES = {
    "India - Gurugram": ("Haryana", "Delhi"),
    "India - Noida": ("Uttar Pradesh", "Uttarakhand"),
    "India - Hyderabad": ("Telangana", "Andhra Pradesh"),
    "India - Chennai": ("Tamil Nadu",),
    "India - Kolkata": ("West Bengal",),
    "India - Pune": (
        "Maharashtra",
        "Goa",
        "Gujarat",
        "Madhya Pradesh",
        "Chhattisgarh",
    ),
    "India - Mumbai": ("Maharashtra",),
    "India - Bengaluru": ("Karnataka",),
}

# Offices that share one EGI calendar column are derived from the states they
# cover (see ``office_calendar_names``), so adding an office to
# OFFICE_INDIAN_STATES automatically joins it to the right column.


def office_calendar_names(office) -> tuple:
    """Office names sharing *office*'s holiday calendar (itself first).

    Offices covering at least one common Indian state share an EGI calendar
    column - e.g. Pune and Mumbai both cover Maharashtra - so the group is
    derived from ``OFFICE_INDIAN_STATES`` instead of a hand-maintained list.
    A blank value returns ``()``; offices without a state mapping return
    themselves.
    """
    cleaned = clean_label(office)
    if not cleaned:
        return ()
    states = set(OFFICE_INDIAN_STATES.get(cleaned, ()))
    if not states:
        return (cleaned,)
    peers = [
        name
        for name, covered in OFFICE_INDIAN_STATES.items()
        if name != cleaned and states & set(covered)
    ]
    return (cleaned, *peers)


CALENDAR_LABEL_MAP = _build_label_map()


def clean_label(value) -> str:
    """Collapse whitespace (including the PDF's embedded newlines)."""
    return " ".join(str(value or "").split())


def canonical_office(label) -> str:
    """Return the canonical office/region for an EGI calendar column label.

    Known labels (case/whitespace insensitive, including spelling variants)
    map to their canonical office or region; anything else is returned
    cleaned so no data is lost.
    """
    cleaned = clean_label(label)
    if not cleaned:
        return ""
    return CALENDAR_LABEL_MAP.get(cleaned.casefold(), cleaned)
