"""Excel and PowerPoint exports for Team Availability Analysis (Admin/Validator)."""

from __future__ import annotations

import logging
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.http import FileResponse, JsonResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

from dashboard import access
from dashboard.Team.views import (
    build_analysis_payload,
    parse_analysis_query,
)
from dashboard.utils.exception_handler import handle_exceptions
from dashboard.utils.role_paths import role_output_dir

logger = logging.getLogger("dashboard")

FEATURE_NAME = "Team Availability Analysis"
EXPORT_FORMATS = ("xlsx", "pptx")

CONTENT_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

DAY_TYPE_LABELS = {
    "working": "Working Days",
    "holiday": "Holidays",
    "weekend": "Weekends",
}

MEMBER_HEADERS = [
    "Member",
    "Role",
    "Available",
    "Buffer",
    "Training",
    "Total Availability",
    "Absent",
    "Availability %",
    "Holidays",
    "Weekends",
]

MEMBERS_PER_SLIDE = 12

# Shared palette: dark text on light surfaces with a deep blue accent.
NAVY = "1F4E78"
NAVY_RGB = RGBColor(0x1F, 0x4E, 0x78)
DARK_TEXT_RGB = RGBColor(0x1F, 0x29, 0x37)
MUTED_TEXT_RGB = RGBColor(0x4B, 0x55, 0x63)
WHITE_RGB = RGBColor(0xFF, 0xFF, 0xFF)
ALT_ROW_RGB = RGBColor(0xF3, 0xF6, 0xFA)
LIGHT_BG_RGB = RGBColor(0xF8, 0xFA, 0xFC)

HEADER_FILL = PatternFill(start_color=NAVY, end_color=NAVY, fill_type="solid")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
SECTION_FONT = Font(name="Calibri", size=12, bold=True, color=NAVY)
BODY_FONT = Font(name="Calibri", size=11, color="1F2937")
BOLD_BODY_FONT = Font(name="Calibri", size=11, bold=True, color="1F2937")
THIN_BOTTOM = Border(bottom=Side(style="thin", color="D1D5DB"))


def _member_row_values(member):
    """Row values aligned with ``MEMBER_HEADERS``."""
    return [
        member["name"],
        member["role"],
        member["Available"],
        member["Buffer"],
        member["Training"],
        member["total_availability"],
        member["Absent"],
        member["availability_pct"],
        member["holiday_available"],
        member["weekend_available"],
    ]


def _overall_availability_pct(payload):
    """Mean availability rate across members over the selected category days."""
    members = payload["members"]
    category_days = payload["day_counts"].get(payload["day_type"], 0)
    denominator = category_days * len(members)
    if not denominator:
        return 0.0
    available = sum(m["total_availability"] for m in members)
    return round(available * 100.0 / denominator, 2)


def _build_insights(payload):
    """Return ``[(topic, detail), ...]`` textual insights for the payload."""
    day_counts = payload["day_counts"]
    day_type = payload["day_type"]
    category_days = day_counts.get(day_type, 0)
    total_window_days = sum(day_counts.values())
    members = payload["members"]
    insights = []

    insights.append(
        (
            "Window & scope",
            f"{payload['start']} to {payload['end']} ({payload['range']}), "
            f"day type {day_type} ({DAY_TYPE_LABELS.get(day_type, day_type)}): "
            f"{category_days} of {total_window_days} calendar days match.",
        )
    )

    if total_window_days:
        max_count = max(day_counts.values())
        leaders = [k for k in ("working", "holiday", "weekend") if day_counts[k] == max_count]
        share = round(max_count * 100.0 / total_window_days, 1)
        insights.append(
            (
                "Busiest category",
                f"{', '.join(leaders)} has the most days in this window "
                f"({max_count} of {total_window_days} days, {share}% of the window).",
            )
        )

    rated = [m for m in members if m["total"] > 0] or members
    if rated:
        highest = max(rated, key=lambda m: m["availability_pct"])
        lowest = min(rated, key=lambda m: m["availability_pct"])
        insights.append(
            (
                "Highest availability member",
                f"{highest['name']} ({highest['role']}) has the highest availability "
                f"at {highest['availability_pct']}% "
                f"({highest['total_availability']} available/buffer/training days).",
            )
        )
        insights.append(
            (
                "Lowest availability member",
                f"{lowest['name']} ({lowest['role']}) has the lowest availability "
                f"at {lowest['availability_pct']}% "
                f"({lowest['Absent']} absence day(s) in {day_type}).",
            )
        )

    absent_members = sum(1 for m in members if m["Absent"] > 0)
    total_absent = sum(m["Absent"] for m in members)
    insights.append(
        (
            "Members with absences",
            f"{absent_members} of {len(members)} member(s) recorded at least one "
            f"absence on {day_type} days ({total_absent} absence record(s) in total).",
        )
    )

    holiday_avail = sum(m["holiday_available"] for m in members)
    weekend_avail = sum(m["weekend_available"] for m in members)
    insights.append(
        (
            "Holiday & weekend availability",
            f"Across all categories, members logged {holiday_avail} available/buffer/"
            f"training entry(ies) on holidays and {weekend_avail} on weekends.",
        )
    )

    insights.append(
        (
            "Overall availability",
            f"Overall availability for {day_type} is "
            f"{_overall_availability_pct(payload)}% "
            f"(Available + Buffer + Training over {category_days} category day(s) "
            f"per member).",
        )
    )

    if not category_days:
        insights.append(
            (
                "No matching days",
                f"The window contains 0 {day_type} days, so availability "
                "percentages are reported as 0%.",
            )
        )

    return insights


def _style_header_row(ws, row_idx, col_count):
    for col in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=col)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")


def _auto_fit_columns(ws, max_width=60):
    for col_cells in ws.columns:
        length = 10
        for cell in col_cells:
            if cell.value is not None:
                text = str(cell.value)
                length = max(length, min(len(text), max_width - 2))
        letter = col_cells[0].column_letter
        ws.column_dimensions[letter].width = min(length + 3, max_width)


def build_analysis_xlsx(payload, generated_at: str, output_path: Path) -> None:
    """Write the Summary, Members and Insights workbook to ``output_path``."""
    wb = Workbook()

    # -- Summary sheet -----------------------------------------------------
    summary = wb.active
    summary.title = "Summary"
    day_counts = payload["day_counts"]
    totals = payload["totals"]
    day_type = payload["day_type"]

    summary["A1"] = "Team Availability Analysis"
    summary["A1"].font = Font(name="Calibri", size=16, bold=True, color=NAVY)

    meta_rows = [
        ("Generated At", generated_at),
        ("Window", f"{payload['start']} to {payload['end']}"),
        ("Start", payload["start"]),
        ("End", payload["end"]),
        ("Range", payload["range"]),
        ("Day Type", day_type),
        ("Day Type Label", DAY_TYPE_LABELS.get(day_type, day_type)),
    ]
    for idx, (label, value) in enumerate(meta_rows, start=2):
        summary.cell(row=idx, column=1, value=label).font = BOLD_BODY_FONT
        summary.cell(row=idx, column=2, value=value).font = BODY_FONT

    summary["A10"] = "Day Counts per Category"
    summary["A10"].font = SECTION_FONT
    summary["A11"] = "Category"
    summary["B11"] = "Days"
    _style_header_row(summary, 11, 2)
    for row_idx, key in enumerate(("working", "holiday", "weekend"), start=12):
        summary.cell(row=row_idx, column=1, value=key).font = BODY_FONT
        summary.cell(row=row_idx, column=2, value=day_counts.get(key, 0)).font = BODY_FONT

    summary["A16"] = "Totals per Status"
    summary["A16"].font = SECTION_FONT
    summary["A17"] = "Status"
    summary["B17"] = "Count"
    _style_header_row(summary, 17, 2)
    for row_idx, status in enumerate(("Available", "Absent", "Buffer", "Training"), start=18):
        summary.cell(row=row_idx, column=1, value=status).font = BODY_FONT
        summary.cell(row=row_idx, column=2, value=totals.get(status, 0)).font = BODY_FONT

    pct_cell_row = 23
    summary.cell(row=pct_cell_row, column=1, value="Overall Availability %").font = BOLD_BODY_FONT
    pct_cell = summary.cell(
        row=pct_cell_row, column=2, value=_overall_availability_pct(payload)
    )
    pct_cell.font = BOLD_BODY_FONT
    pct_cell.number_format = "0.00"
    summary.cell(
        row=pct_cell_row + 1, column=1, value="Members Included"
    ).font = BOLD_BODY_FONT
    summary.cell(
        row=pct_cell_row + 1, column=2, value=len(payload["members"])
    ).font = BODY_FONT
    summary.column_dimensions["A"].width = 26
    summary.column_dimensions["B"].width = 34

    # -- Members sheet -----------------------------------------------------
    members_ws = wb.create_sheet("Members")
    members_ws.append(MEMBER_HEADERS)
    _style_header_row(members_ws, 1, len(MEMBER_HEADERS))
    for member in payload["members"]:
        members_ws.append(_member_row_values(member))
    for row in members_ws.iter_rows(min_row=2):
        for cell in row:
            cell.font = BODY_FONT
            cell.border = THIN_BOTTOM
            if cell.column >= 3:
                cell.alignment = Alignment(horizontal="center", vertical="center")
        row[7].number_format = "0.00"
    members_ws.freeze_panes = "A2"
    _auto_fit_columns(members_ws, max_width=30)

    # -- Insights sheet ----------------------------------------------------
    insights_ws = wb.create_sheet("Insights")
    insights_ws["A1"] = "Team Availability Analysis - Insights"
    insights_ws["A1"].font = Font(name="Calibri", size=14, bold=True, color=NAVY)
    insights_ws["A2"] = "Topic"
    insights_ws["B2"] = "Insight"
    _style_header_row(insights_ws, 2, 2)
    for row_idx, (topic, detail) in enumerate(_build_insights(payload), start=3):
        topic_cell = insights_ws.cell(row=row_idx, column=1, value=topic)
        detail_cell = insights_ws.cell(row=row_idx, column=2, value=detail)
        topic_cell.font = BOLD_BODY_FONT
        detail_cell.font = BODY_FONT
        topic_cell.alignment = Alignment(vertical="top")
        detail_cell.alignment = Alignment(wrap_text=True, vertical="top")
        topic_cell.border = THIN_BOTTOM
        detail_cell.border = THIN_BOTTOM
    insights_ws.column_dimensions["A"].width = 30
    insights_ws.column_dimensions["B"].width = 95

    wb.save(str(output_path))


# -- PowerPoint helpers -----------------------------------------------------


def _fill_shape(shape, rgb):
    shape.fill.solid()
    shape.fill.fore_color.rgb = rgb
    shape.line.fill.background()


def _add_textbox(slide, text, left, top, width, height, *, size=18, bold=False, color=DARK_TEXT_RGB, align=PP_ALIGN.LEFT):
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = box.text_frame
    tf.word_wrap = True
    lines = str(text).split("\n")
    for idx, line in enumerate(lines):
        para = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        para.alignment = align
        para.space_after = Pt(6)
        run = para.add_run()
        run.text = line
        run.font.name = "Calibri"
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = color
    return box


def _new_light_slide(prs, title_text):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    bg = slide.background.fill
    bg.solid()
    bg.fore_color.rgb = WHITE_RGB
    accent = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), prs.slide_width, Inches(0.12)
    )
    _fill_shape(accent, NAVY_RGB)
    _add_textbox(
        slide, title_text, 0.5, 0.28, 12.3, 0.6, size=26, bold=True, color=NAVY_RGB
    )
    return slide


def _set_table_cell(cell, value, *, bold=False, size=10, color=DARK_TEXT_RGB, fill=None, align=PP_ALIGN.LEFT):
    cell.text = str(value)
    cell.vertical_anchor = MSO_ANCHOR.MIDDLE
    cell.margin_left = Inches(0.06)
    cell.margin_right = Inches(0.06)
    cell.margin_top = Inches(0.03)
    cell.margin_bottom = Inches(0.03)
    if fill is not None:
        cell.fill.solid()
        cell.fill.fore_color.rgb = fill
    for para in cell.text_frame.paragraphs:
        para.alignment = align
        for run in para.runs:
            run.font.name = "Calibri"
            run.font.size = Pt(size)
            run.font.bold = bold
            run.font.color.rgb = color


def build_analysis_pptx(payload, generated_at: str, username: str, output_path: Path) -> None:
    """Write title, KPI and paginated member slides to ``output_path``."""
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    day_type = payload["day_type"]
    day_type_label = DAY_TYPE_LABELS.get(day_type, day_type)
    day_counts = payload["day_counts"]
    totals = payload["totals"]

    # 1. Title slide
    title_slide = prs.slides.add_slide(prs.slide_layouts[6])
    bg = title_slide.background.fill
    bg.solid()
    bg.fore_color.rgb = LIGHT_BG_RGB
    band = title_slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(2.2)
    )
    _fill_shape(band, NAVY_RGB)
    _add_textbox(
        title_slide, "Team Availability Analysis", 0.8, 0.7, 11.8, 1.0,
        size=40, bold=True, color=WHITE_RGB,
    )
    _add_textbox(
        title_slide,
        f"Date range: {payload['start']} to {payload['end']}\n"
        f"Day type: {day_type_label} ({day_type})\n"
        f"Range: {payload['range']}   |   Generated: {generated_at}   |   By: {username}",
        0.8, 2.8, 11.8, 2.4,
        size=22, bold=False, color=DARK_TEXT_RGB,
    )

    # 2. KPI slide
    kpi_slide = _new_light_slide(prs, "Key Metrics & Day Counts")
    kpi_rows = [
        ("Window", f"{payload['start']} to {payload['end']}"),
        ("Selected day type", f"{day_type_label} ({day_type})"),
        ("Working days in window", day_counts.get("working", 0)),
        ("Holiday days in window", day_counts.get("holiday", 0)),
        ("Weekend days in window", day_counts.get("weekend", 0)),
        ("Days in selected category", day_counts.get(day_type, 0)),
        ("Available records", totals.get("Available", 0)),
        ("Absent records", totals.get("Absent", 0)),
        ("Buffer records", totals.get("Buffer", 0)),
        ("Training records", totals.get("Training", 0)),
        ("Overall availability %", f"{_overall_availability_pct(payload)}%"),
    ]
    kpi_table_shape = kpi_slide.shapes.add_table(
        len(kpi_rows) + 1, 2, Inches(0.6), Inches(1.1), Inches(6.8), Inches(5.7)
    )
    kpi_table = kpi_table_shape.table
    kpi_table.columns[0].width = Inches(3.8)
    kpi_table.columns[1].width = Inches(3.0)
    _set_table_cell(kpi_table.cell(0, 0), "Metric", bold=True, size=12, color=WHITE_RGB, fill=NAVY_RGB)
    _set_table_cell(kpi_table.cell(0, 1), "Value", bold=True, size=12, color=WHITE_RGB, fill=NAVY_RGB, align=PP_ALIGN.CENTER)
    for r_idx, (label, value) in enumerate(kpi_rows, start=1):
        fill = ALT_ROW_RGB if r_idx % 2 == 0 else WHITE_RGB
        _set_table_cell(kpi_table.cell(r_idx, 0), label, size=12, fill=fill)
        _set_table_cell(kpi_table.cell(r_idx, 1), value, bold=True, size=12, fill=fill, align=PP_ALIGN.CENTER)

    _add_textbox(
        kpi_slide, "Insights", 7.8, 1.1, 5.0, 0.45, size=18, bold=True, color=NAVY_RGB
    )
    insights_text = "\n".join(detail for _topic, detail in _build_insights(payload))
    _add_textbox(
        kpi_slide, insights_text, 7.8, 1.65, 5.0, 5.2, size=13, color=DARK_TEXT_RGB
    )

    # 3+. Member detail slides (up to MEMBERS_PER_SLIDE rows each)
    members = payload["members"]
    chunks = [
        members[i:i + MEMBERS_PER_SLIDE]
        for i in range(0, len(members), MEMBERS_PER_SLIDE)
    ] or [[]]

    col_widths = [2.4, 1.25, 0.95, 0.85, 0.95, 1.4, 0.85, 1.35, 1.05, 1.05]
    for page_idx, chunk in enumerate(chunks, start=1):
        slide = _new_light_slide(
            prs, f"Member Availability Details ({page_idx}/{len(chunks)})"
        )
        _add_textbox(
            slide,
            f"{day_type_label} ({day_type})  |  {payload['start']} to {payload['end']}",
            0.5, 0.86, 12.3, 0.35, size=13, color=MUTED_TEXT_RGB,
        )
        if not chunk:
            _add_textbox(
                slide, "No team members found for this range.", 0.5, 1.6, 12.0, 0.6,
                size=18, color=DARK_TEXT_RGB,
            )
            continue

        table_shape = slide.shapes.add_table(
            len(chunk) + 1,
            len(MEMBER_HEADERS),
            Inches(0.5),
            Inches(1.35),
            Inches(sum(col_widths)),
            Inches(0.4 * (len(chunk) + 1)),
        )
        table = table_shape.table
        for c_idx, width in enumerate(col_widths):
            table.columns[c_idx].width = Inches(width)
        for c_idx, header in enumerate(MEMBER_HEADERS):
            align = PP_ALIGN.LEFT if c_idx < 2 else PP_ALIGN.CENTER
            _set_table_cell(
                table.cell(0, c_idx), header, bold=True, size=10,
                color=WHITE_RGB, fill=NAVY_RGB, align=align,
            )
        for r_idx, member in enumerate(chunk, start=1):
            fill = ALT_ROW_RGB if r_idx % 2 == 0 else WHITE_RGB
            values = list(_member_row_values(member))
            values[7] = f"{member['availability_pct']}%"
            for c_idx, value in enumerate(values):
                align = PP_ALIGN.LEFT if c_idx < 2 else PP_ALIGN.CENTER
                _set_table_cell(
                    table.cell(r_idx, c_idx), value, size=10, fill=fill, align=align
                )

    prs.save(str(output_path))


@login_required(login_url="login")
@access.module_access_json("team_availability_analysis")
@handle_exceptions
def team_availability_analysis_export(request):
    """Download the Team Availability Analysis as ``xlsx`` or ``pptx`` (GET)."""
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    export_format = request.GET.get("format") or ""
    if export_format not in EXPORT_FORMATS:
        return JsonResponse(
            {
                "error": (
                    f"Invalid format {export_format!r}; expected one of "
                    f"{list(EXPORT_FORMATS)}"
                )
            },
            status=400,
        )

    try:
        range_key, day_type, end_date = parse_analysis_query(request.GET)
        payload = build_analysis_payload(range_key, day_type, end_date)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    output_dir = role_output_dir(request.user, FEATURE_NAME)
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = (
        f"Team_Availability_Analysis_{payload['start']}_to_{payload['end']}_"
        f"{day_type}.{export_format}"
    )
    output_path = output_dir / filename
    generated_at = timezone.localtime(timezone.now()).strftime("%Y-%m-%d %H:%M:%S")

    if export_format == "xlsx":
        build_analysis_xlsx(payload, generated_at, output_path)
    else:
        build_analysis_pptx(
            payload, generated_at, request.user.username, output_path
        )

    logger.info(
        "Exported Team Availability Analysis format=%s range=%s day_type=%s "
        "window=%s_to_%s file=%s",
        export_format,
        range_key,
        day_type,
        payload["start"],
        payload["end"],
        output_path,
        extra={"task": FEATURE_NAME},
    )

    response = FileResponse(
        open(output_path, "rb"),
        as_attachment=True,
        filename=filename,
        content_type=CONTENT_TYPES[export_format],
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response
