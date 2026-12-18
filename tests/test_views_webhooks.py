"""Tests for the VoxBento webhook receiver."""

import ast
import hashlib
import hmac
import importlib
import inspect
import json
import time
from unittest.mock import patch

import pytest
from django.urls import reverse
from eventyay.base.models import Event, Organizer

from interpretation import views_webhooks
from interpretation.models import RoomInterpretation, VoxbentoOAuthGrant

pytestmark = pytest.mark.django_db

WEBHOOK_SECRET = "whsec-test"
NOTIFY_TARGET = "interpretation.room_control.notify_video_room_config_changed"


@pytest.fixture
def grant(event):
    return VoxbentoOAuthGrant.objects.create(event=event, webhook_secret_key=WEBHOOK_SECRET)


@pytest.fixture
def interpretation(connected_room):
    return connected_room.interpretation


def _post_webhook(client, event, room, event_type, **data):
    event_slug = data.pop("voxbento_event_slug", event.slug)
    body = json.dumps(
        {
            "event_type": event_type,
            "event_slug": event_slug,
            "data": {"booth_id": f"{event_slug}-{room.pk}-en", **data},
        }
    )
    timestamp = int(time.time())
    signature = hmac.new(WEBHOOK_SECRET.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return client.post(
        reverse("plugins:interpretation:voxbento_webhook"),
        data=body,
        content_type="application/json",
        HTTP_X_VOXBENTO_SIGNATURE=f"t={timestamp},v1={signature}",
    )


def test_transcription_started_marks_running_and_notifies(client, event, connected_room, interpretation, grant):
    with patch(NOTIFY_TARGET) as notify:
        response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    interpretation.refresh_from_db()
    assert response.status_code == 200
    assert interpretation.status == RoomInterpretation.STATUS_RUNNING
    assert interpretation.backend_session_id == "sess-1"
    notify.assert_called_once_with(event)


def test_transcription_stopped_marks_idle_and_notifies(client, event, connected_room, interpretation, grant):
    interpretation.status = RoomInterpretation.STATUS_RUNNING
    interpretation.backend_session_id = "sess-1"
    interpretation.save(update_fields=["status", "backend_session_id"])

    with patch(NOTIFY_TARGET) as notify:
        response = _post_webhook(client, event, connected_room, "booth.transcription.stopped")

    interpretation.refresh_from_db()
    assert response.status_code == 200
    assert interpretation.status == RoomInterpretation.STATUS_IDLE
    assert interpretation.backend_session_id == ""
    notify.assert_called_once_with(event)


def test_interpreter_joined_returns_ok(client, event, connected_room, interpretation, grant):
    response = _post_webhook(
        client,
        event,
        connected_room,
        "booth.interpreter.joined",
        participant_id="p1",
        display_name="Interpreter",
        language="en",
    )

    interpretation.refresh_from_db()
    assert response.status_code == 200
    assert interpretation.backend_config["active_interpreters"][0]["participant_id"] == "p1"


def test_webhook_resolves_persisted_unique_slug(client, event, connected_room, grant):
    voxbento_slug = "other-organizer-same-event-123"
    grant.voxbento_event_slug = voxbento_slug
    grant.save(update_fields=["voxbento_event_slug"])

    response = _post_webhook(
        client,
        event,
        connected_room,
        "booth.transcription.started",
        voxbento_event_slug=voxbento_slug,
        session_id="sess-unique",
    )

    assert response.status_code == 200


def test_legacy_webhook_slug_is_rejected_when_ambiguous(client, event, connected_room, grant):
    other_event = Event.objects.create(
        organizer=Organizer.objects.create(name="Other organizer", slug="other"),
        slug=event.slug,
        name="Same local slug",
        date_from=event.date_from,
        currency="USD",
    )
    VoxbentoOAuthGrant.objects.create(event=other_event, webhook_secret_key=WEBHOOK_SECRET)

    response = _post_webhook(client, event, connected_room, "booth.transcription.started")

    assert response.status_code == 404


def test_webhook_views_import_notify_from_a_module_that_defines_it():
    tree = ast.parse(inspect.getsource(views_webhooks))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and "notify_video_room_config_changed" in [a.name for a in node.names]
    ]

    assert imports
    for node in imports:
        module = importlib.import_module("." * node.level + (node.module or ""), package="interpretation")
        assert hasattr(module, "notify_video_room_config_changed"), module.__name__


def test_webhook_room_resync_rate_limiting(event):
    from unittest.mock import patch

    from django.core.cache import cache

    from interpretation.views_webhooks import VoxbentoWebhookReceiverView

    cache.clear()
    view = VoxbentoWebhookReceiverView()

    with patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as mock_sync:
        # First unknown booth ID -> triggers sync task
        room1 = view._get_room_from_booth_id(event, f"{event.slug}-99999-en")
        assert room1 is None
        assert mock_sync.call_count == 1
        assert mock_sync.call_args[0] == (event.id,)

        # Second unknown booth ID within 60s cache window -> cached, does NOT trigger sync task again
        room2 = view._get_room_from_booth_id(event, f"{event.slug}-99999-en")
        assert room2 is None
        assert mock_sync.call_count == 1
