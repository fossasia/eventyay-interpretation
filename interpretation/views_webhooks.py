from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View
from django_scopes import scope
from eventyay.base.models import Room

from .models import RoomInterpretation, VoxbentoOAuthGrant
from .room_sync import PRESENCE_HISTORY_SECONDS, paused_sync, recent_interpreter_events

logger = logging.getLogger(__name__)

# Webhook bodies are small JSON events. Reject anything larger before doing any HMAC work.
MAX_BODY_BYTES = 256 * 1024
# Event slugs are only unique per organizer. Bound how many secrets one unauthenticated request can make us try.
MAX_GRANTS_PER_SLUG = 10
# Used when no grant matches, so an unknown slug costs about as much as a connected one.
_DUMMY_SECRET = b"voxbento-webhook-dummy-secret"


@method_decorator(csrf_exempt, name="dispatch")
class VoxbentoWebhookReceiverView(View):
    """
    Receives and processes webhook events from VoxBento.
    """

    def post(self, request, *args, **kwargs):
        try:
            declared_length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            declared_length = 0
        if declared_length > MAX_BODY_BYTES:
            return JsonResponse({"detail": "Request body too large"}, status=413)

        signature_header = request.headers.get("X-VoxBento-Signature")
        if not signature_header:
            return JsonResponse({"detail": "Missing X-VoxBento-Signature header"}, status=401)

        try:
            parts = dict(p.split("=") for p in signature_header.split(","))
            timestamp = int(parts.get("t", 0))
            signature_v1 = parts.get("v1", "")
        except ValueError:
            return JsonResponse({"detail": "Invalid signature header format"}, status=401)

        current_time = int(time.time())
        if abs(current_time - timestamp) > 300:
            return JsonResponse({"detail": "Webhook timestamp too old"}, status=401)

        try:
            payload = json.loads(request.body)
        except ValueError:  # JSONDecodeError and UnicodeDecodeError
            return JsonResponse({"detail": "Invalid JSON body"}, status=400)

        if not isinstance(payload, dict):
            return JsonResponse({"detail": "Payload must be a JSON object"}, status=400)

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {}

        event_slug = payload.get("event_slug") or data.get("event_slug")

        if not event_slug:
            booth_id = data.get("booth_id", "")
            if isinstance(booth_id, str):
                parts = booth_id.rsplit("-", 2)
                if len(parts) == 3:
                    event_slug = parts[0]

        if not event_slug:
            logger.error("Webhook payload missing event_slug. Event identification failed.")
            return JsonResponse({"detail": "Missing event_slug in payload"}, status=400)

        grant = self._find_verified_grant(event_slug, timestamp, request.body, signature_v1)
        if grant is None:
            # Unknown event, missing secret and wrong signature all look the same to the caller.
            return JsonResponse({"detail": "Invalid signature"}, status=401)

        event_type = payload.get("event_type")
        if not isinstance(event_type, str):
            # An unhashable value (list/dict) would raise TypeError in the handler lookup below.
            return JsonResponse({"detail": "event_type must be a string"}, status=400)
        logger.info("Received valid VoxBento webhook for event %s: %s", event_slug, event_type)

        handlers = {
            "booth.transcription.started": self.handle_transcription_started,
            "booth.transcription.stopped": self.handle_transcription_stopped,
            "booth.interpreter.joined": self.handle_interpreter_joined,
            "booth.interpreter.left": self.handle_interpreter_left,
            "room.created": self.handle_room_changed,
            "room.updated": self.handle_room_changed,
            "room.deleted": self.handle_room_changed,
            "event.deleted": self.handle_event_deleted,
            "connection.revoked": self.handle_connection_ended,
            "booth.live.started": self.handle_live_changed,
            "booth.live.stopped": self.handle_live_changed,
        }

        handler = handlers.get(event_type)
        # Lock the grant row while the handler runs. A disconnect saves the same row, so it either waits for this
        # request to finish or has already completed, in which case the check below ignores the webhook.
        with transaction.atomic():
            locked = VoxbentoOAuthGrant.objects.select_for_update().select_related("event").filter(pk=grant.pk).first()
            # A reconnect replaces the secret on the same row, so check it is still the one that signed this request.
            if locked is None or locked.webhook_secret_key != grant.webhook_secret_key:
                return JsonResponse({"detail": "Invalid signature"}, status=401)
            if locked.is_disconnected:
                # Events share one VoxBento subscription, and VoxBento switches it off after repeated failures,
                # so accept the delivery without applying it.
                logger.info("Ignoring VoxBento webhook for disconnected event %s: %s", event_slug, event_type)
                return HttpResponse("OK", status=200)
            if handler:
                handler(locked.event, data)

        return HttpResponse("OK", status=200)

    def _find_verified_grant(self, event_slug, timestamp, body, signature):
        """
        Return the grant whose webhook secret signed this request, or None. Connected grants are tried first.

        Event slugs are only unique per organizer, so several grants can share one slug;
        the signature decides which of them the request is for.
        """
        # The signed payload is "{timestamp}.{raw_request_body}".
        signed_prefix = f"{timestamp}.".encode()
        received = signature.encode("utf-8")
        grants = (
            VoxbentoOAuthGrant.objects.filter(event__slug=event_slug)
            .select_related("event")
            .order_by("is_disconnected", "pk")[:MAX_GRANTS_PER_SLUG]
        )
        grants = list(grants)
        if len(grants) == MAX_GRANTS_PER_SLUG:
            logger.warning(
                "Event slug %s has %s or more grants; only the first %s are checked for webhooks",
                event_slug,
                MAX_GRANTS_PER_SLUG,
                MAX_GRANTS_PER_SLUG,
            )
        verified = None
        checked = 0
        for grant in grants:
            if not grant.webhook_secret_key:
                continue
            checked += 1
            secret = grant.webhook_secret_key.encode("utf-8")
            expected = hmac.new(secret, signed_prefix + body, hashlib.sha256).hexdigest()
            if verified is None and hmac.compare_digest(expected.encode("ascii"), received):
                verified = grant
        if checked == 0:
            # Do the same work for an unknown slug as for a connected one, so response time does not reveal
            # which event slugs are connected.
            expected = hmac.new(_DUMMY_SECRET, signed_prefix + body, hashlib.sha256).hexdigest()
            hmac.compare_digest(expected.encode("ascii"), received)
        return verified

    def _get_room_from_booth_id(self, event, booth_id):
        if not booth_id:
            return None
        # booth_id format is event_slug-room_id-language_code
        parts = booth_id.rsplit("-", 2)
        if len(parts) != 3:
            return None

        v_room_ref = parts[1]
        # 1. First check if any room in this event matches VoxBento's room ID
        room = Room.objects.filter(
            event=event,
            interpretation__backend_config__voxbento_room_id=v_room_ref,
        ).first()
        if not room:
            room = Room.objects.filter(
                event=event,
                interpretation__backend_session_id=v_room_ref,
            ).first()
        if room:
            return room

        # 2. Fallback to Eventyay's internal room database ID
        try:
            room_id = int(v_room_ref)
            return Room.objects.get(id=room_id, event=event)
        except (ValueError, Room.DoesNotExist):
            pass

        # 3. If room mapping is missing (e.g. interrupted sync), trigger async reconciliation
        try:
            from django.core.cache import cache

            from .tasks import sync_all_rooms_to_voxbento

            if cache.add(f"voxbento-resync:{event.id}", 1, 60):
                sync_all_rooms_to_voxbento.delay(event.id)
        except Exception:
            pass

        return None

    def handle_room_changed(self, event, data):
        """Compare the room with VoxBento. The webhook may be late or repeated, so only take it as a hint."""
        from .tasks import add_room_from_voxbento, sync_single_room_to_voxbento

        rooms = Room.objects.filter(event=event)
        linked_id, voxbento_id = data.get("eventyay_room_id"), data.get("room_id")
        if str(linked_id or "").isdigit():
            room = rooms.filter(pk=linked_id).first()
        else:
            # A room deleted here keeps its link. Prefer the one that is in use.
            room = (
                rooms.filter(interpretation__backend_config__voxbento_room_id=str(voxbento_id))
                .order_by("deleted", "pk")
                .first()
            )
        if room:
            if not room.deleted:
                sync_single_room_to_voxbento.delay(room.pk, event.pk, "upsert")
        elif not linked_id and isinstance(voxbento_id, int):
            add_room_from_voxbento.delay(event.pk, voxbento_id, str(data.get("name") or ""))

    def handle_live_changed(self, event, data):
        """Ask VoxBento whether the room is live. Another of its booths may still be, or the webhook may be late."""
        from .tasks import sync_single_room_to_voxbento

        room = self._get_room_from_booth_id(event, data.get("booth_id"))
        if room and not room.deleted:
            sync_single_room_to_voxbento.delay(room.pk, event.pk, "upsert")

    def handle_connection_ended(self, event, data):
        from .tasks import disconnect_if_ended

        disconnect_if_ended.delay(event.pk, event_deleted=False)

    def handle_event_deleted(self, event, data):
        from .tasks import disconnect_if_ended

        disconnect_if_ended.delay(event.pk, event_deleted=True)

    def handle_transcription_started(self, event, data):
        room = self._get_room_from_booth_id(event, data.get("booth_id"))
        if not room or not hasattr(room, "interpretation"):
            return

        with transaction.atomic():
            interp = RoomInterpretation.objects.select_for_update().get(id=room.interpretation.id)
            interp.status = interp.STATUS_RUNNING
            session_id = data.get("session_id", "")
            update_fields = ["status"]

            # Only set backend_session_id if it's currently unset.
            # Do not overwrite an existing numeric VoxBento room ID with worker UUID.
            if not interp.backend_session_id and session_id:
                interp.backend_session_id = session_id
                update_fields.append("backend_session_id")

            if session_id:
                config = dict(interp.backend_config) if interp.backend_config else {}
                config["transcription_session_id"] = session_id
                interp.backend_config = config
                update_fields.append("backend_config")

            with paused_sync():
                interp.save(update_fields=update_fields)

        from .room_control import notify_video_room_config_changed

        notify_video_room_config_changed(event)
        self.handle_live_changed(event, data)

    def handle_transcription_stopped(self, event, data):
        room = self._get_room_from_booth_id(event, data.get("booth_id"))
        if not room or not hasattr(room, "interpretation"):
            return

        with transaction.atomic():
            interp = RoomInterpretation.objects.select_for_update().get(id=room.interpretation.id)
            interp.status = interp.STATUS_IDLE
            update_fields = ["status"]

            # Only clear backend_session_id if it's not a numeric VoxBento room ID
            is_numeric_room = (
                interp.interpreter == RoomInterpretation.INTERPRETER_VOXBENTO and interp.backend_session_id.isdigit()
            )
            if not is_numeric_room:
                interp.backend_session_id = ""
                update_fields.append("backend_session_id")

            config = dict(interp.backend_config) if interp.backend_config else {}
            if "transcription_session_id" in config:
                config.pop("transcription_session_id", None)
                if "backend_config" not in update_fields:
                    update_fields.append("backend_config")

            error_code = data.get("error_code")
            error_detail = data.get("error_detail")
            if error_code:
                logger.error("VoxBento session crashed for room %s: %s (%s)", room.id, error_detail, error_code)
                config["last_error"] = error_detail or error_code
                config["last_error_code"] = error_code
                if "backend_config" not in update_fields:
                    update_fields.append("backend_config")
            else:
                # Clear previous errors on normal shutdown
                if "last_error" in config:
                    config.pop("last_error", None)
                    config.pop("last_error_code", None)
                    if "backend_config" not in update_fields:
                        update_fields.append("backend_config")

            if "backend_config" in update_fields:
                interp.backend_config = config

            with paused_sync():
                interp.save(update_fields=update_fields)

        from .room_control import notify_video_room_config_changed

        notify_video_room_config_changed(event)
        self.handle_live_changed(event, data)

    def handle_interpreter_joined(self, event, data):
        self._update_interpreter(event, data, joined=True)

    def handle_interpreter_left(self, event, data):
        self._update_interpreter(event, data, joined=False)

    def _update_interpreter(self, event, data, *, joined):
        booth_id = data.get("booth_id")
        participant_id = data.get("participant_id")
        if not isinstance(booth_id, str) or not isinstance(participant_id, str) or not participant_id:
            return
        parts = booth_id.rsplit("-", 2)
        if len(parts) != 3 or parts[0] != event.slug:
            return
        code = parts[-1]

        # Signed retries have a fresh delivery time. Order them by the original booth event.
        when = data.get("occurred_at")
        try:
            occurred = parse_datetime(when) if when is not None else timezone.now()
        except (ValueError, TypeError):
            return
        if (
            not occurred
            or timezone.is_naive(occurred)
            or occurred.timestamp() <= time.time() - PRESENCE_HISTORY_SECONDS
        ):
            return

        with scope(event=event), transaction.atomic():
            room = self._get_room_from_booth_id(event, booth_id)
            if not room or room.deleted:
                return
            interp = RoomInterpretation.objects.select_for_update().filter(room=room).first()
            if (
                interp is None
                or interp.interpreter
                not in (RoomInterpretation.INTERPRETER_NONE, RoomInterpretation.INTERPRETER_VOXBENTO)
                or interp.voxbento_state.get("removed")
            ):
                return
            recent = recent_interpreter_events(interp)
            key = f"{code}:{participant_id}"
            if recent.get(key, 0) >= occurred.timestamp():
                return
            recent[key] = occurred.timestamp()
            config = dict(interp.backend_config or {})
            # Legacy entries have no language code. Participant IDs can be reused in different booths.
            previous = config.get("active_interpreters")
            active = [
                item
                for item in (previous if isinstance(previous, list) else [])
                if isinstance(item, dict)
                and (item.get("participant_id") != participant_id or item.get("language_code", code) != code)
            ]
            if joined:
                active.append(
                    {
                        "participant_id": participant_id,
                        "display_name": data.get("display_name"),
                        "language": data.get("language") or code,
                        "language_code": code,
                    }
                )
            # Presence changes never need to publish room configuration back to VoxBento.
            RoomInterpretation.objects.filter(pk=interp.pk).update(
                backend_config={**config, "active_interpreters": active},
                voxbento_state={**interp.voxbento_state, "interpreter_events": recent},
            )
