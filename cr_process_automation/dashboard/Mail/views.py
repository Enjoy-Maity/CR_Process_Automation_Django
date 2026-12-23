"""Mail Center and Mail ID Database views plus the JSON API.

Mail jobs are queued as ``MailJob`` rows and dispatched by the client page to
the Outlook COM bridge (browser extension/native host or the local helper on
``127.0.0.1:8765``); the bridge reports back through the result endpoint.
"""

from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, render

from dashboard import access
from dashboard.models import MailAttachment, MailInlineImage, MailJob, MailRecipient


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
@access.module_access("mail_center")
def mail_center_view(request):
    """Compose/dispatch page with the mail queue (Admin/Validator)."""
    ctx = _page_context(request, "mail_center")
    ctx.update(
        {
            "jobs": MailJob.objects.using("default")[:20],
            "recipients": MailRecipient.objects.using("default").filter(
                is_active=True
            )[:200],
        }
    )
    return render(request, "dashboard/mail_center.html", ctx)


@login_required(login_url="login")
@access.module_access("mail_id_database")
def mail_id_database_view(request):
    """CRUD page for domain/circle/NOC To-Cc recipient mappings."""
    ctx = _page_context(request, "mail_id_database")
    ctx["recipients"] = MailRecipient.objects.using("default").order_by(
        "domain", "circle", "noc"
    )
    return render(request, "dashboard/mail_id_database.html", ctx)


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_jobs(request):
    """List (GET) or create (POST multipart) mail jobs."""
    if request.method == "GET":
        return JsonResponse({"jobs": []})
    return JsonResponse({"error": "not implemented yet"}, status=501)


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_job_payload(request, pk):
    """Payload handed to the Outlook COM bridge for job *pk*."""
    job = get_object_or_404(MailJob, pk=pk)
    return JsonResponse(job.payload(request))


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_job_result(request, pk):
    """Client bridge reports success/failure for job *pk* (POST JSON)."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    return JsonResponse({"error": "not implemented yet"}, status=501)


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_attachment(request, pk, att_pk):
    att = get_object_or_404(MailAttachment, pk=att_pk, job_id=pk)
    return FileResponse(
        att.file.open("rb"), as_attachment=True, filename=att.original_name
    )


@login_required(login_url="login")
@access.module_access_json("mail_center")
def mail_inline_image(request, pk, img_pk):
    img = get_object_or_404(MailInlineImage, pk=img_pk, job_id=pk)
    kwargs = {}
    if img.content_type:
        kwargs["content_type"] = img.content_type
    return FileResponse(
        img.file.open("rb"),
        as_attachment=False,
        filename=img.original_name,
        **kwargs,
    )


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def mail_recipients(request):
    """List (GET) or create (POST JSON) recipient mappings."""
    if request.method == "GET":
        return JsonResponse({"recipients": []})
    return JsonResponse({"error": "not implemented yet"}, status=501)


@login_required(login_url="login")
@access.module_access_json("mail_id_database")
def mail_recipient_detail(request, pk):
    """Update (PUT/PATCH) or delete (DELETE) one recipient mapping."""
    recipient = get_object_or_404(MailRecipient, pk=pk)
    return JsonResponse(
        {"error": "not implemented yet", "id": recipient.pk}, status=501
    )
