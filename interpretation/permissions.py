"""Event permission checks that tell a member what is missing."""

from django.shortcuts import render
from eventyay.base.models import Team
from eventyay.control.permissions import EventPermissionRequiredMixin


class EventSettingsPermissionMixin(EventPermissionRequiredMixin):
    """Explain a missing team permission instead of showing Eventyay's bare 403 page.

    The Video organizer area shows these pages in a frame, and the browser blocks
    Eventyay's 403 page there, so members saw a blocked frame with no reason.
    """

    permission = "can_change_event_settings"

    @classmethod
    def as_view(cls, **initkwargs):
        view = super().as_view(**initkwargs)

        def view_or_explain(request, *args, **kwargs):
            user = request.user
            if user.is_authenticated and not user.has_event_permission(
                request.organizer, request.event, cls.permission, request=request
            ):
                return missing_permission_response(request, cls.permission)
            return view(request, *args, **kwargs)

        return view_or_explain


def missing_permission_response(request, permission):
    response = render(
        request,
        "interpretation/missing_permission.html",
        {"permission_label": Team._meta.get_field(permission).verbose_name},
        status=403,
    )
    response["X-Frame-Options"] = "SAMEORIGIN"
    response._csp_update = {"frame-ancestors": ["'self'"]}
    return response
