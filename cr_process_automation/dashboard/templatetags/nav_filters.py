"""Template filters for role-based navigation."""

from django import template

register = template.Library()


@register.filter
def sidebar_sections(sections):
    """Return sections filtered to ``in_menu`` entries, omitting empty sections."""
    result = []
    for section in sections or []:
        entries = [
            entry
            for entry in section.get("entries", [])
            if entry.get("in_menu", True)
        ]
        if entries:
            item = dict(section)
            item["entries"] = entries
            result.append(item)
    return result
