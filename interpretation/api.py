from __future__ import annotations

import logging

import requests
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_scopes import scope
from eventyay.api.auth.permission import EventPermission
from eventyay.api.mixins import PretalxViewSetMixin
from eventyay.base.models.room import Room
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

from .backends import voxbento_credentials
from .backends.registry import get_backend
from .backends.voxbento_oauth import (
    VoxbentoReauthorizationRequired,
    VoxbentoTemporarilyUnavailable,
    get_valid_access_token,
)
from .language_map import language_name_for_code
from .language_streams import attendee_language_streams
from .models import RoomInterpretation, VoxbentoOAuthGrant
from .room_control import (
    clear_room_interpretation_setup,
    get_interpretation,
    plugin_enabled,
    serialize_event_interpretation_rooms,
    serialize_room_interpretation,
    start_room_session,
    stop_room_session,
    update_room_interpretation,
)
from .settings import use_plugin_language_streams


class AttendeeAnonThrottle(AnonRateThrottle):
    rate = "30/minute"
    scope = "attendee_anon"


class AttendeeUserThrottle(UserRateThrottle):
    rate = "30/minute"
    scope = "attendee_user"


class AttendeeVideoPermission(BasePermission):
    """Require proof of attendee video access or organizer permissions."""

    def has_permission(self, request, view):
        event = getattr(view, "event", None)
        if not event:
            return False

        traits = getattr(request, "auth", {}).get("traits", []) if request.auth else []

        try:
            from eventyay.eventyay_common.video.permissions import video_attendee_trait

            if "attendee" in traits or video_attendee_trait(event.slug) in traits:
                return True
        except ImportError:
            if "attendee" in traits:
                return True

        # Public video access permitted by event settings (permits anonymous attendees)
        settings_obj = getattr(event, "settings", None)
        if settings_obj and settings_obj.get("venueless_show_public_link", False):
            return True

        # Check event-specific attendee or organizer access for authenticated users
        if getattr(request, "user", None) and request.user.is_authenticated:
            # Active staff / superuser session
            if hasattr(request.user, "has_active_staff_session"):
                session_key = getattr(getattr(request, "session", None), "session_key", None)
                if session_key and request.user.has_active_staff_session(session_key):
                    return True

            # Event organizer / team permission
            organizer = getattr(event, "organizer", None)
            if organizer and hasattr(request.user, "has_event_permission"):
                req_arg = request if getattr(request, "session", None) is not None else None
                if request.user.has_event_permission(organizer, event, "can_change_event_settings", request=req_arg):
                    return True

            # Valid attendee ticket / order for this event
            try:
                from eventyay.common.templatetags.event_tags import user_has_valid_ticket

                if user_has_valid_ticket({"request": request}, event):
                    return True
            except ImportError:
                pass

        return EventPermission().has_permission(request, view)


PLUGIN_MODULE = "interpretation"

logger = logging.getLogger(__name__)


class EventInterpretationViewSet(PretalxViewSetMixin, viewsets.ViewSet):
    """Interpretation status for the Video organiser, keyed by core room id."""

    queryset = RoomInterpretation.objects.none()
    permission_classes = [EventPermission]
    permission = "can_change_event_settings"
    endpoint = "event_interpretation"

    def list(self, request, **kwargs):
        if not plugin_enabled(self.event):
            raise NotFound("Interpretation is not enabled for this event.")
        return Response({"rooms": serialize_event_interpretation_rooms(self.event)})


class RoomInterpretationViewSet(PretalxViewSetMixin, viewsets.ViewSet):
    """Video-admin API for per-room interpretation settings."""

    queryset = RoomInterpretation.objects.none()
    permission_classes = [EventPermission]
    permission = "can_change_event_settings"
    write_permission = "can_change_event_settings"
    endpoint = "room_interpretation"

    def get_permissions(self):
        # listener_token and booth_status are attendee-facing
        if self.action in ("listener_token", "booth_status"):
            return [AttendeeVideoPermission()]
        return super().get_permissions()

    def get_throttles(self):
        if self.action in ("listener_token", "booth_status"):
            return [AttendeeAnonThrottle(), AttendeeUserThrottle()]
        return super().get_throttles()

    def _get_room(self):
        if hasattr(self, "_room_cache"):
            return self._room_cache
        room_id = self.kwargs.get("room_pk")
        if not room_id or not self.event:
            self._room_cache = None
            return None
        with scope(event=self.event):
            self._room_cache = get_object_or_404(
                Room.objects.filter(event=self.event, deleted=False),
                pk=room_id,
            )
        return self._room_cache

    def _ensure_room(self):
        if not plugin_enabled(self.event):
            raise NotFound("Interpretation is not enabled for this event.")
        room = self._get_room()
        if room is None:
            raise NotFound("Room not found.")
        return room

    @action(detail=False, methods=["get", "patch"], url_path="config")
    def config(self, request, room_pk=None, **kwargs):
        if not plugin_enabled(self.event):
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied("Interpretation plugin is disabled for this event.")

        room = self._ensure_room()
        if request.method == "GET":
            return Response(serialize_room_interpretation(room, self.event))

        try:
            interpretation = update_room_interpretation(room, self.event, request.data)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(serialize_room_interpretation(room, self.event, interpretation))

    @action(detail=False, methods=["post"], url_path="sync")
    def sync(self, request, room_pk=None, **kwargs):
        room = self._ensure_room()
        interpretation = get_interpretation(room)
        if not interpretation or interpretation.interpreter != RoomInterpretation.INTERPRETER_VOXBENTO:
            return Response({"detail": "Room is not configured for VoxBento."}, status=400)

        backend = get_backend(interpretation.interpreter)

        try:
            synced_count = backend.sync_booths(self.event, interpretation)
            if synced_count == 0 and interpretation.target_languages:
                return Response(
                    {"detail": "Failed to sync any booths with Voxbento. Check credentials or network."},
                    status=400,
                )
        except VoxbentoTemporarilyUnavailable:
            return Response({"detail": "VoxBento is temporarily unavailable."}, status=503)
        except Exception as e:
            return Response({"detail": str(e)}, status=500)
        return Response({"status": "synced", "synced_count": synced_count})

    @action(detail=False, methods=["post"], url_path="start")
    def start(self, request, room_pk=None, **kwargs):
        room = self._ensure_room()
        stream_url_override = ""
        if isinstance(request.data, dict):
            stream_url_override = (request.data.get("stream_url") or "").strip()
        result = start_room_session(room, self.event, stream_url_override=stream_url_override)
        if not result.ok:
            return Response({"detail": result.error}, status=400)
        payload = serialize_room_interpretation(room, self.event, result.interpretation)
        return Response(payload)

    @action(detail=False, methods=["post"], url_path="clear")
    def clear(self, request, room_pk=None, **kwargs):
        room = self._ensure_room()
        try:
            interpretation = clear_room_interpretation_setup(room, self.event)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(serialize_room_interpretation(room, self.event, interpretation))

    @action(detail=False, methods=["post"], url_path="stop")
    def stop(self, request, room_pk=None, **kwargs):
        room = self._ensure_room()
        result = stop_room_session(room, self.event)
        if not result.ok:
            return Response({"detail": result.error}, status=400)
        payload = serialize_room_interpretation(room, self.event, result.interpretation)
        if result.warning:
            payload["warning"] = result.warning
        return Response(payload)

    def _make_voxbento_request(self, method, oauth_path, legacy_path=None, **kwargs):
        try:
            base_url = voxbento_credentials.get_voxbento_server_url(self.event)
        except voxbento_credentials.VoxbentoError as e:
            return None, False, {"detail": str(e), "status": 400}
        grant = getattr(self.event, "voxbento_oauth_grant", None)

        def get_token():
            try:
                return get_valid_access_token(grant.id) if grant else None
            except (VoxbentoReauthorizationRequired, VoxbentoOAuthGrant.DoesNotExist):
                return None

        try:
            api_key = get_token()
        except VoxbentoTemporarilyUnavailable:
            return None, False, {"detail": "VoxBento is temporarily unavailable.", "status": 503}

        is_oauth = bool(api_key)
        if not api_key:
            api_key = voxbento_credentials.get_voxbento_api_key(self.event)

        if not base_url or not api_key:
            return None, False, {"detail": "VoxBento is not configured for this event.", "status": 400}

        path = oauth_path if is_oauth else (legacy_path or oauth_path)
        url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"

        headers = kwargs.pop("headers", {})
        if method in ("POST", "PUT", "PATCH"):
            headers.setdefault("Content-Type", "application/json")
        else:
            headers.setdefault("Accept", "application/json")

        def send(key):
            return requests.request(
                method,
                url,
                headers={**headers, "Authorization": f"Bearer {key}"},
                timeout=5.0,
                allow_redirects=False,
                **kwargs,
            )

        try:
            response = send(api_key)
            if response.status_code == 401 and is_oauth and grant:
                # A different listener may have refreshed, or the organizer reconnected, during this request.
                # Tokens are encrypted, so compare them under the row lock before expiring this one.
                with scope(event=self.event), transaction.atomic():
                    current = VoxbentoOAuthGrant.objects.select_for_update().filter(pk=grant.pk).first()
                    if current and not current.is_disconnected and current.access_token == api_key:
                        current.expires_at = timezone.now()
                        current.save(update_fields=["expires_at"])

                try:
                    new_api_key = get_token()
                except VoxbentoTemporarilyUnavailable:
                    return None, False, {"detail": "VoxBento is temporarily unavailable.", "status": 503}
                if not new_api_key:
                    return None, False, {"detail": "VoxBento authorization expired.", "status": 401}
                response = send(new_api_key)

            if 300 <= response.status_code < 400:
                return None, False, {"detail": "VoxBento returned an unexpected redirect.", "status": 502}
            return response, is_oauth, None
        except requests.RequestException:
            return None, False, {"detail": "VoxBento is temporarily unavailable.", "status": 503}

    @action(detail=False, methods=["post"], url_path="listener-token")
    def listener_token(self, request, room_pk=None, **kwargs):
        room = self._ensure_room()

        # The v1 route resolves the Eventyay ID first. A VoxBento ID can name another room.
        oauth_path = f"api/v1/events/{self.event.slug}/rooms/{room.pk}/listener-token"
        legacy_path = "api/v1/tokens/listener"

        payload = {"event_slug": self.event.slug}
        response, is_oauth, error = self._make_voxbento_request(
            "POST", oauth_path, legacy_path=legacy_path, json=payload
        )

        if error:
            return Response({"detail": error["detail"]}, status=error["status"])

        if not response.ok:
            logger.warning("VoxBento API Error (%s) when fetching listener token.", response.status_code)
            return Response({"detail": "Failed to retrieve listener token from VoxBento."}, status=400)
        token = _voxbento_payload(response).get("listener_token" if is_oauth else "token")
        if not isinstance(token, str) or not token.strip():
            return Response({"detail": "VoxBento did not return a listener token."}, status=502)
        result = {"token": token}
        if is_oauth:
            # Only the server-generated destinations for this room may receive the listener token.
            # The video client may also have schedule entries and URLs supplied by organizers.
            with scope(event=self.event):
                row = getattr(room, "interpretation", None)
                if (
                    row
                    and row.interpreter == RoomInterpretation.INTERPRETER_VOXBENTO
                    and not row.voxbento_state.get("removed")
                    and str((row.backend_config or {}).get("voxbento_room_id") or "").isdecimal()
                ):
                    streams = attendee_language_streams(row.language_streams, event=self.event, room=room)
                    urls = [entry["caption_ws_url"] for entry in streams if entry.get("caption_ws_url")]
                    if urls:
                        result["caption_ws_urls"] = urls
        return Response(result, headers={"Cache-Control": "private, no-store"})

    @action(detail=False, methods=["get"], url_path="streams")
    def streams(self, request, room_pk=None, **kwargs):
        room = self._ensure_room()
        payload = serialize_room_interpretation(room, self.event)
        return Response(
            {
                "use_plugin_language_streams": use_plugin_language_streams(self.event),
                "language_streams": payload["language_streams"],
                "attendee_language_streams": payload["attendee_language_streams"],
            }
        )

    @action(detail=False, methods=["get"], url_path="booth-status")
    def booth_status(self, request, room_pk=None, **kwargs):
        """Only the language and live status of this room's booths are public to attendees."""
        room = self._ensure_room()
        response, is_oauth, error = self._make_voxbento_request(
            "GET",
            f"api/v1/events/{self.event.slug}/rooms/{room.pk}",
            legacy_path=f"api/events/{self.event.slug}/booths",
        )
        if error or not response.ok:
            return Response({"booths": []})

        data = _voxbento_payload(response)
        booths = data.get("booths")
        if not isinstance(booths, list):
            return Response({"booths": []})
        if is_oauth:
            if str(data.get("eventyay_room_id")) != str(room.pk):
                return Response({"booths": []})
        else:
            with scope(event=self.event):
                legacy_id = _legacy_room_id(room)

        result = []
        for booth in booths:
            if not isinstance(booth, dict):
                continue
            if not is_oauth:
                # Older event-wide lists mix internal IDs and explicit Eventyay links.
                linked = booth.get("eventyay_room_id")
                if linked is not None:
                    if str(linked) != str(room.pk):
                        continue
                elif str(booth.get("room_id")) != legacy_id:
                    continue
            code = booth.get("language" if is_oauth else "language_code")
            if not isinstance(code, str) or not code.strip():
                continue
            live = booth.get("is_live") is True if is_oauth else booth.get("ingest_status") == "connected"
            # Never forward chat, participants or the interpreter's ingest path.
            result.append(
                {
                    "room_id": data.get("room_id") if is_oauth else booth.get("room_id"),
                    "eventyay_room_id": str(room.pk),
                    "language_code": code,
                    "language_name": language_name_for_code(code),
                    "type": "ai" if not is_oauth and booth.get("type") == "ai" else "human",
                    "is_live": live,
                    "ingest_status": "connected" if live else "disconnected",
                }
            )
        return Response({"booths": result})


def _voxbento_payload(response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _legacy_room_id(room) -> str:
    interpretation = get_interpretation(room)
    if (
        interpretation
        and interpretation.interpreter == RoomInterpretation.INTERPRETER_VOXBENTO
        and not interpretation.voxbento_state.get("removed")
    ):
        mapped = (interpretation.backend_config or {}).get("voxbento_room_id")
        if mapped:
            return str(mapped)
        if interpretation.backend_session_id.isdecimal():
            return interpretation.backend_session_id
    return str(room.pk)
