"""Persistent per-session region selection helpers.

The CR Planning checkboxes are the only place a user changes their region
selection.  Their authoritative value lives in the Django session so it
survives page reloads and navigation between tabs, but is removed by explicit
logout or by the idle-timeout middleware flushing the session.

Region locks remain a separate, short-lived concurrency mechanism; holding a
lock is not what makes a region "selected".

Imported by ``dashboard.context_processors``, ``dashboard.views``,
``dashboard.Region_CRs.views``, ``dashboard.Night_Execution.views`` and
``dashboard.CR_Wise_Status.views``.
"""
from dashboard.utils.region_paths import REGION_KEYS

SESSION_KEY = "selected_regions"


def parse_regions(raw):
    """Normalise a list/comma string to known region keys, preserving order.

    Accepts a ``list``, ``tuple`` or ``set`` (or any other value converted to
    ``str`` and split on commas). Each item is stripped and lowercased; keys
    not in ``REGION_KEYS`` and duplicate occurrences are dropped. Input order
    is preserved (for a ``set``, in that set's iteration order).

    Args:
        raw: Raw region selection from POST data, session storage, or query args.

    Returns:
        New list of unique region keys from ``REGION_KEYS``.
    """
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else str(raw).split(",")
    result = []
    for item in items:
        key = str(item).strip().lower()
        if key in REGION_KEYS and key not in result:
            result.append(key)
    return result


def get_selected_regions(request):
    """Return the regions persisted for the current login session.

    Args:
        request: Django ``HttpRequest`` (or object with a ``session`` attribute).

    Returns:
        Normalised list of selected region keys; ``[]`` when the request has
        no ``session`` attribute or the session value is invalid.
    """
    session = getattr(request, "session", None)
    if session is None:
        return []
    return parse_regions(session.get(SESSION_KEY, []))


def set_selected_regions(request, regions):
    """Replace the persisted selection. An empty list clears it.

    Writes the normalised list under ``SESSION_KEY`` and marks the session
    modified when it exposes a boolean ``modified`` attribute (Django sessions
    do; lightweight test stubs may not).

    Args:
        request: Django ``HttpRequest`` with a ``session`` attribute.
        regions: Iterable or comma-separated string of desired regions.

    Returns:
        The normalised list stored in the session, or ``[]`` when the request
        has no session.
    """
    values = parse_regions(regions)
    session = getattr(request, "session", None)
    if session is None:
        return []
    session[SESSION_KEY] = values
    modified = getattr(session, "modified", None)
    if isinstance(modified, bool):
        session.modified = True
    return values


def effective_regions(request, requested=None):
    """Intersect requested regions with the persisted selection.

    When ``requested`` is omitted (``None``), the persisted selection itself is
    returned. Otherwise only requested regions present in the persisted
    selection are kept, in normalised ``requested`` order. Callers that enforce
    editability must treat an empty result as "no regions may be edited", not
    as "all regions".

    Args:
        request: Django ``HttpRequest`` carrying the user's session.
        requested: Optional regions supplied by the current request.

    Returns:
        List of region keys allowed for this request.
    """
    selected = get_selected_regions(request)
    if requested is None:
        return selected
    allowed = set(selected)
    return [region for region in parse_regions(requested) if region in allowed]


def region_is_selected(request, region):
    """Return True only when *region* is an explicit persisted selection.

    Blank or unknown values return False; ``"all"`` is not a ``REGION_KEYS``
    member and therefore never counts as an explicit selection here.
    """
    key = str(region or "").strip().lower()
    return bool(key) and key in get_selected_regions(request)
