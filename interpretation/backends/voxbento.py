from __future__ import annotations

import logging

from django.templatetags.static import static
from django.utils.translation import gettext, gettext_lazy as _

from ..models import RoomInterpretation
from .base import InterpreterBackend
from .voxbento_api import get_voxbento_event_slug
from .voxbento_credentials import (
    VoxbentoError,
    clear_voxbento_credentials,
    get_voxbento_base_url,
    is_voxbento_configured,
    voxbento_server_host,
)

logger = logging.getLogger(__name__)


class VoxbentoBackend(InterpreterBackend):
    id = RoomInterpretation.INTERPRETER_VOXBENTO
    label = _("VoxBento Console")
    uses_event_credentials = True
    room_credential_keys = frozenset()

    def logo_url(self) -> str:
        return static("interpretation/img/voxbento-room.svg")

    def badge(self) -> str:
        return self.id

    def can_sync_room(self, event=None) -> bool:
        if event is None:
            return True
        grant = getattr(event, "voxbento_oauth_grant", None)
        if not grant or grant.event_provisioning_failed or grant.is_disconnected or grant.needs_reauth:
            return False
        return True

    def connection_base_url(self, event) -> str:
        try:
            return get_voxbento_base_url(event)
        except VoxbentoError:
            return ""

    def external_link(self, event, room, interpretation, base_url: str = "") -> tuple[str, str]:
        if not base_url or interpretation is None or interpretation.interpreter != self.id:
            return "", ""
        base = base_url.rstrip("/")
        voxbento_event_slug = get_voxbento_event_slug(event)
        room_ref = None
        if interpretation.backend_session_id and interpretation.backend_session_id.isdigit():
            room_ref = interpretation.backend_session_id
        elif interpretation.backend_config and interpretation.backend_config.get("voxbento_room_id"):
            room_ref = str(interpretation.backend_config["voxbento_room_id"])
        if room_ref:
            url = f"{base}/workspace/events/by-slug/{voxbento_event_slug}/rooms/{room_ref}/?by=id"
        else:
            url = f"{base}/workspace/events/by-slug/{voxbento_event_slug}/rooms/by-eventyay/{room.pk}/"
        return url, str(gettext("Open VoxBento"))

    def is_configured(self, event) -> bool:
        if self.is_disconnected(event):
            return False
        return is_voxbento_configured(event)

    def start(self, event, interpretation, *, stream_url: str) -> str:
        # VoxBento sessions are persistent "booths" identified by the event slug
        # and language code, managed by the VoxBento server directly.
        # We don't need to push stream ingest to VoxBento from Eventyay because
        # VoxBento is an interpreter console where interpreters speak directly.
        # So starting the session here just marks the room as active.
        return f"{get_voxbento_event_slug(event)}-{interpretation.room_id}"

    def sync_booths(self, event, interpretation) -> int:
        from interpretation.room_sync import ActiveSessionConflict
        from interpretation.tasks import _do_sync_single_room_to_voxbento

        from .voxbento_oauth import VoxbentoTemporarilyUnavailable

        try:
            needs_retry = _do_sync_single_room_to_voxbento(interpretation.room_id, event.id, "upsert")
            if needs_retry:
                raise VoxbentoTemporarilyUnavailable("The sync with VoxBento could not finish.")
            from interpretation.models import RoomInterpretation

            # The sync may have taken over languages from VoxBento.
            languages = (
                RoomInterpretation.objects.filter(room_id=interpretation.room_id)
                .values_list("target_languages", flat=True)
                .first()
            )
            return len(languages) if languages else 1
        except VoxbentoTemporarilyUnavailable:
            raise
        except ActiveSessionConflict as e:
            raise Exception(str(e)) from e
        except Exception as e:
            raise Exception(str(e)) from e

    def stop(self, event, interpretation) -> None:
        # Stopping just marks it inactive on Eventyay side.
        pass

    def build_credentials_form(self, event, data=None):
        from ..forms import VoxbentoInterpreterCredentialsForm

        return VoxbentoInterpreterCredentialsForm(data=data, event=event)

    def connect(self, request, event, post_data):
        from ..forms import CONNECT_POST_KEY

        post = post_data.copy()
        post[CONNECT_POST_KEY] = "1"
        form = self.build_credentials_form(event, data=post)
        if not form.is_valid():
            return form, False
        success = form.run_connect_action(request, event)
        return form, success

    def test_connection(self, request, event) -> None:
        from ..forms import verify_voxbento_connection

        verify_voxbento_connection(event, request)

    def disconnect(self, event) -> None:
        clear_voxbento_credentials(event)

    def is_disconnected(self, event) -> bool:
        from ..models import VoxbentoOAuthGrant

        try:
            grant = VoxbentoOAuthGrant.objects.get(event=event)
            return grant.is_disconnected or not bool(grant.access_token)
        except VoxbentoOAuthGrant.DoesNotExist:
            return False

    def credentials_account_label(self, event) -> str:
        from ..models import VoxbentoOAuthGrant

        if VoxbentoOAuthGrant.objects.filter(event=event).exists():
            return _("VoxBento OAuth Connection")
        return _("VoxBento API Key")

    def credentials_server_label(self, event) -> str:
        return voxbento_server_host(event)
