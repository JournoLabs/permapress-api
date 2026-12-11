"""Staff-only email template gallery."""

from __future__ import annotations

from django.contrib.admin.views.decorators import staff_member_required
from django.http import Http404
from django.http import HttpRequest
from django.http import HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils.decorators import method_decorator
from django.views import View

from permapress_api.emails.registry import EMAIL_TEMPLATES
from permapress_api.emails.registry import get_template


@method_decorator(staff_member_required, name="dispatch")
class EmailTemplateListView(View):
    """List all registered email templates."""

    def get(self, request: HttpRequest) -> HttpResponse:
        return render(
            request,
            "email_gallery/gallery_list.html",
            {
                "title": "Email templates",
                "templates": EMAIL_TEMPLATES,
            },
        )


@method_decorator(staff_member_required, name="dispatch")
class EmailTemplateDetailView(View):
    """Preview one template with fixture context."""

    def get(self, request: HttpRequest, slug: str) -> HttpResponse:
        spec = get_template(slug)
        if spec is None:
            raise Http404
        html_body = render_to_string(spec.html_template, spec.fixture_context)
        text_body = None
        if spec.text_template:
            text_body = render_to_string(spec.text_template, spec.fixture_context)
        show_text = request.GET.get("format") == "text" and text_body is not None
        return render(
            request,
            "email_gallery/gallery_detail.html",
            {
                "title": spec.title,
                "spec": spec,
                "html_body": html_body,
                "text_body": text_body,
                "show_text": show_text,
            },
        )
