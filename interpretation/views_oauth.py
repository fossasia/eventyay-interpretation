from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import time
import urllib.parse
from datetime import timedelta

import redis.exceptions
import requests
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError, transaction
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.generic import View
from django_scopes import scope
from eventyay.base.models import Event
from eventyay.base.settings import GlobalSettingsObject
from kombu.exceptions import OperationalError

from interpretation.backends.voxbento_api import generate_voxbento_event_slug, get_voxbento_event_slug

from .backends.voxbento_credentials import (
    VoxbentoError,
    get_voxbento_base_url,
    get_voxbento_server_url,
    revoke_voxbento_token,
)
from .backends.voxbento_oauth import _get_cache_lock
from .models import VoxbentoOAuthGrant
from .permissions import EventSettingsPermissionMixin
from .settings import use_plugin_streams_after_connect
from .tasks import sync_voxbento_connection

logger = logging.getLogger(__name__)


REQUIRED_SCOPES = (
    "events:read events:write rooms:write booths:read booths:write sessions:manage webhooks:manage listeners:provision"
)


def _grant_values(data: dict, event: Event, expected_event_slug: str | None = None) -> dict:
    invalid = _("VoxBento returned an invalid authorization. Please connect again.")
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) and data[key].strip() for key in ("access_token", "refresh_token")
    ):
        raise VoxbentoError(invalid)
    target_slug = expected_event_slug or event.slug
    if data.get("event", target_slug) != target_slug:
        raise VoxbentoError(_("VoxBento authorized a different event. Please start again from this event."))
    # OAuth permits omitting scope when all requested permissions were granted.
    granted = data.get("scope", REQUIRED_SCOPES)
    if not isinstance(granted, str) or not set(REQUIRED_SCOPES.split()).issubset(granted.split()):
        raise VoxbentoError(
            _(
                "VoxBento did not grant all sync permissions. Connect as an Event owner for the whole event. "
                "If you already are one, ask the app administrator to check its permissions."
            )
        )
    expires_in = data.get("expires_in", 3600)
    if type(expires_in) is not int or expires_in <= 0:
        raise VoxbentoError(invalid)
    try:
        expires_at = timezone.now() + timedelta(seconds=expires_in)
    except OverflowError as exc:
        raise VoxbentoError(invalid) from exc
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "scopes": granted,
        "expires_at": expires_at,
        "needs_reauth": False,
        "is_disconnected": False,
        "event_provisioned": False,
        "event_provisioning_failed": False,
        "room_sync_failed": False,
        "webhook_scope_denied": False,
        "webhook_subscription_failed": False,
        # Keep the signing secret until registration returns the new one.
        "webhook_subscription_id": None,
    }


def _start_setup(event: Event, grant_id: int) -> None:
    try:
        sync_voxbento_connection.delay(event.pk)
    except (OperationalError, OSError, redis.exceptions.RedisError):
        logger.warning("Could not queue VoxBento setup for event %s", event.pk)
        # A token can rotate while the event-level setup is being queued.
        with scope(event=event):
            VoxbentoOAuthGrant.objects.filter(
                pk=grant_id,
                event=event,
                is_disconnected=False,
                needs_reauth=False,
                event_provisioned=False,
            ).update(event_provisioning_failed=True)


def generate_pkce():
    """Generate a random code_verifier and its S256 code_challenge."""
    verifier = base64.urlsafe_b64encode(os.urandom(64)).decode("utf-8").rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest()).decode("utf-8").rstrip("=")
    return verifier, challenge


def _revoke_access_token(access_token, base_url, client_id, client_secret):
    if not access_token:
        return

    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/oauth/revoke",
            data={"token": access_token, "client_id": client_id, "client_secret": client_secret},
            timeout=(3.0, 5.0),
        )
        response.raise_for_status()
    except requests.RequestException as e:
        logger.warning("Failed to revoke unused VoxBento OAuth token: %s", e)


class VoxbentoOAuthConnectView(EventSettingsPermissionMixin, View):
    permission = "can_change_event_settings"

    def get(self, request, *args, **kwargs):
        return self.post(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        event = self.request.event
        dashboard_url = reverse(
            "plugins:interpretation:dashboard",
            kwargs={"organizer": kwargs.get("organizer"), "event": kwargs.get("event")},
        )
        settings = GlobalSettingsObject().settings
        client_id = settings.get("voxbento_client_id", "")
        if not client_id:
            msg = _("Please configure the VoxBento Client ID in Global Settings first.")
            messages.error(request, msg)
            response = render(
                request,
                "interpretation/oauth_error.html",
                {"error_message": msg, "dashboard_url": dashboard_url},
            )
            response._csp_update = {"frame-ancestors": ["'self'"]}
            return response

        redirect_uri = self.request.build_absolute_uri(reverse("plugins:interpretation:oauth_callback"))
        redirect_uri = redirect_uri.split("?")[0]  # Strip automatically appended ?event= kwargs

        try:
            voxbento_base = get_voxbento_base_url(event) if (settings.get("voxbento_base_url") or "").strip() else ""
        except (ValueError, VoxbentoError):
            msg = _("Please check the VoxBento Base URL in Global Settings.")
            messages.error(request, msg)
            response = render(
                request,
                "interpretation/oauth_error.html",
                {"error_message": msg, "dashboard_url": dashboard_url},
            )
            response._csp_update = {"frame-ancestors": ["'self'"]}
            return response

        if not voxbento_base:
            msg = _("Please configure the VoxBento Base URL in Global Settings first.")
            messages.error(request, msg)
            response = render(
                request,
                "interpretation/oauth_error.html",
                {"error_message": msg, "dashboard_url": dashboard_url},
            )
            response._csp_update = {"frame-ancestors": ["'self'"]}
            return response

        verifier, challenge = generate_pkce()

        state = f"{event.slug}::{secrets.token_urlsafe(16)}"
        grant = getattr(event, "voxbento_oauth_grant", None)
        voxbento_event_slug = get_voxbento_event_slug(event) if grant else generate_voxbento_event_slug()
        request.session[f"voxbento_oauth_state:{state}"] = {
            "state": state,
            "event_id": event.pk,
            "event_slug": event.slug,
            "voxbento_event_slug": voxbento_event_slug,
            "provider": voxbento_base,
            "client_id": client_id,
            "code_verifier": verifier,
            "timestamp": time.time(),
        }

        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": REQUIRED_SCOPES,
            "require_all_scopes": "true",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "event": voxbento_event_slug,
            "state": state,
            "login_hint": request.user.email
            if (request.user and request.user.is_authenticated and request.user.email)
            else "",
        }

        auth_url = f"{voxbento_base}/oauth/authorize?{urllib.parse.urlencode(params)}"
        return redirect(auth_url)


class VoxbentoOAuthCallbackView(LoginRequiredMixin, View):
    def _popup_response(self, url, success=False, error_message="", cancelled=False):
        context = {
            "redirect_url": url,
            "success": success,
            "cancelled": cancelled,
            "error_message": error_message,
        }
        response = render(self.request, "interpretation/oauth_callback.html", context)
        response._csp_update = {
            "frame-ancestors": ["'self'"],
        }
        return response

    def get(self, request, *args, **kwargs):
        state = request.GET.get("state", "")
        if "::" not in state:
            msg = _("Invalid OAuth state format.")
            messages.error(request, msg)
            return self._popup_response(reverse("control:index"), success=False, error_message=msg)

        # Resolve identity only from a validated, single-use server-side attempt.
        # Attempts started before event_id was stored must restart authorization.
        session_data = request.session.pop(f"voxbento_oauth_state:{state}", None)
        if not session_data or not session_data.get("event_id"):
            msg = _("OAuth authorization failed: Session expired or already consumed. Please connect again.")
            messages.error(request, msg)
            return self._popup_response(reverse("control:index"), success=False, error_message=msg)

        if session_data.get("state") != state or time.time() - session_data.get("timestamp", 0) > 600:
            msg = _("OAuth authorization failed: Invalid or expired state.")
            messages.error(request, msg)
            return self._popup_response(reverse("control:index"), success=False, error_message=msg)

        try:
            event = Event.objects.get(pk=session_data["event_id"])
        except Event.DoesNotExist:
            msg = _("Event not found for OAuth callback.")
            messages.error(request, msg)
            return self._popup_response(reverse("control:index"), success=False, error_message=msg)

        if not request.user.has_event_permission(event.organizer, event, "can_change_event_settings", request=request):
            msg = _("Permission denied for this event.")
            messages.error(request, msg)
            return self._popup_response(reverse("control:index"), success=False, error_message=msg)

        try:
            dashboard_url = reverse(
                "plugins:interpretation:dashboard",
                kwargs={"organizer": event.organizer.slug, "event": event.slug},
            )
        except NoReverseMatch:
            dashboard_url = f"/video/event/{event.organizer.slug}/{event.slug}/event/interpretation/"

        error = request.GET.get("error")
        error_description = request.GET.get("error_description", "")
        if error:
            if error == "access_denied":
                msg = _("VoxBento connection was cancelled.")
                return self._popup_response(dashboard_url, cancelled=True, error_message=msg)
            elif "403" in error_description or error == "unauthorized_client":
                msg = _(
                    "Choose a VoxBento account with the Event owner role for the whole event, "
                    "or ask the app administrator to check its permissions."
                )
            else:
                msg = _("VoxBento could not authorize this connection. Please try again.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        code = request.GET.get("code")
        if not code:
            msg = _("OAuth authorization failed: No code provided.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        code_verifier = session_data.get("code_verifier")
        if not code_verifier:
            msg = _("OAuth authorization failed: Missing PKCE code verifier in session.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        voxbento_event_slug = session_data.get("voxbento_event_slug")
        if not voxbento_event_slug:
            msg = _("OAuth authorization failed: Missing VoxBento event slug.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        existing_grant = VoxbentoOAuthGrant.objects.filter(event=event).only("voxbento_event_slug").first()
        if existing_grant and (existing_grant.voxbento_event_slug or event.slug) != voxbento_event_slug:
            msg = _("A VoxBento connection was established after this authorization started. Please connect again.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        settings = GlobalSettingsObject().settings
        client_id = settings.get("voxbento_client_id", "")
        client_secret = settings.get("voxbento_client_secret", "")
        redirect_uri = self.request.build_absolute_uri(reverse("plugins:interpretation:oauth_callback")).split("?")[0]
        try:
            voxbento_base = get_voxbento_server_url(event)
        except (ValueError, VoxbentoError):
            voxbento_base = ""
        if (
            not voxbento_base
            or not client_id
            or session_data.get("client_id") != client_id
            or session_data.get("provider") != (settings.get("voxbento_base_url") or "").strip().rstrip("/")
            or session_data.get("event_slug") != event.slug
        ):
            msg = _("The event or VoxBento configuration changed. Please start the connection again.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        try:
            resp = requests.post(
                f"{voxbento_base}/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                    "event": voxbento_event_slug,
                },
                timeout=(3.0, 5.0),
                allow_redirects=False,
            )
            resp.raise_for_status()
            if resp.status_code in (301, 302, 303, 307, 308):
                raise requests.HTTPError("Unexpected token redirect")
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            msg = _("VoxBento could not authorize the connection. Try again or ask an administrator to check the app.")
            if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 401:
                msg = _("Ask an administrator to check the VoxBento Client ID and secret in Global Settings.")
            messages.error(request, msg)
            return self._popup_response(dashboard_url, success=False, error_message=msg)

        with scope(event=event):
            saved = False
            binding_conflict = False
            previous = ""
            try:
                values = _grant_values(data, event, expected_event_slug=voxbento_event_slug)
                values["voxbento_event_slug"] = voxbento_event_slug
                existing = VoxbentoOAuthGrant.objects.filter(event=event).first()
                key = existing.pk if existing else f"new:{event.pk}"
                with _get_cache_lock(f"voxbento:refresh:{key}", timeout=10, blocking_timeout=32):
                    with transaction.atomic():
                        Event.objects.select_for_update().only("pk").get(pk=event.pk)
                        grant = VoxbentoOAuthGrant.objects.select_for_update().filter(event=event).first()
                        established_slug = (grant.voxbento_event_slug or event.slug) if grant else None
                        if established_slug and established_slug != voxbento_event_slug:
                            binding_conflict = True
                        else:
                            if grant is None:
                                grant = VoxbentoOAuthGrant(event=event)
                            previous = grant.access_token
                            for field, value in values.items():
                                setattr(grant, field, value)
                            grant.save()
                            use_plugin_streams_after_connect(event)
                    saved = not binding_conflict
            except (VoxbentoError, redis.exceptions.RedisError, DatabaseError) as exc:
                if saved:
                    # The Redis lease expired on exit. The database already accepted the replacement.
                    logger.warning("Could not release the VoxBento connection lock for event %s", event.pk)
                else:
                    # An old server may grant a subset even when all permissions were requested.
                    token = data.get("access_token") if isinstance(data, dict) else None
                    if isinstance(token, str) and token and not isinstance(exc, DatabaseError):
                        current = VoxbentoOAuthGrant.objects.filter(event=event).first()
                        if not current or current.access_token != token:
                            revoke_voxbento_token(voxbento_base, token, event.pk)
                    msg = (
                        str(exc)
                        if isinstance(exc, VoxbentoError)
                        else _("Could not save the connection. Please try again.")
                    )
                    messages.error(request, msg)
                    return self._popup_response(dashboard_url, success=False, error_message=msg)

            if binding_conflict:
                token = data.get("access_token") if isinstance(data, dict) else None
                if isinstance(token, str) and token:
                    revoke_voxbento_token(voxbento_base, token, event.pk)
                msg = _("A VoxBento connection was established after this authorization started. Please connect again.")
                messages.error(request, msg)
                return self._popup_response(dashboard_url, success=False, error_message=msg)

            # A replacement has its own token pair. Revoke the previous pair only once the new one is durable.
            if previous and previous != grant.access_token:
                transaction.on_commit(lambda: revoke_voxbento_token(voxbento_base, previous, event.pk))
            transaction.on_commit(lambda: _start_setup(event, grant.pk))

        messages.success(request, _("VoxBento authorized. Check Services for room and webhook setup."))
        return self._popup_response(dashboard_url, success=True)
