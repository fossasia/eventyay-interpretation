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
    body = json.dumps(
        {
            "event_type": event_type,
            "event_slug": event.slug,
            "data": {"booth_id": f"{event.slug}-{room.pk}-en", **data},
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


def _signed_post(client, body, signature=None):
    """POST a raw body with a valid signature unless one is given."""
    raw = body if isinstance(body, bytes) else body.encode()
    timestamp = int(time.time())
    if signature is None:
        signature = hmac.new(WEBHOOK_SECRET.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256).hexdigest()
    return client.post(
        reverse("plugins:interpretation:voxbento_webhook"),
        data=raw,
        content_type="application/json",
        HTTP_X_VOXBENTO_SIGNATURE=f"t={timestamp},v1={signature}",
    )


def test_non_ascii_signature_is_rejected_instead_of_crashing(client, event, grant):
    body = json.dumps({"event_type": "booth.transcription.started", "event_slug": event.slug, "data": {}})
    response = _signed_post(client, body, signature="sïgnature")

    assert response.status_code == 401


def test_body_that_is_not_valid_utf8_is_rejected(client, event, grant):
    response = _signed_post(client, b'{"event_slug": "\xff"}')

    assert response.status_code == 400


def test_disconnected_grant_is_acknowledged_without_changing_state(
    client, event, connected_room, interpretation, grant
):
    grant.is_disconnected = True
    grant.save(update_fields=["is_disconnected"])

    response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    interpretation.refresh_from_db()
    # 200 keeps VoxBento from disabling a subscription that other events share.
    assert response.status_code == 200
    assert interpretation.status == RoomInterpretation.STATUS_IDLE
    assert interpretation.backend_session_id == ""


def test_null_data_is_accepted_without_crashing(client, event, grant):
    body = json.dumps({"event_type": "booth.transcription.started", "event_slug": event.slug, "data": None})

    response = _signed_post(client, body)

    assert response.status_code == 200


def test_ambiguous_event_slug_is_rejected(client, event, grant):
    from datetime import timedelta

    from django.utils import timezone
    from eventyay.base.models import Event, Organizer

    other_organizer = Organizer.objects.create(name="Other Organizer", slug="otherorg")
    now = timezone.now()
    other_event = Event.objects.create(
        organizer=other_organizer,
        name="Other Event",
        slug=event.slug,
        date_from=now + timedelta(days=30),
        date_to=now + timedelta(days=32),
        currency="USD",
        locale="en",
        is_public=True,
        live=True,
        email="other@example.com",
    )
    VoxbentoOAuthGrant.objects.create(event=other_event, webhook_secret_key=WEBHOOK_SECRET)

    body = json.dumps(
        {"event_type": "booth.transcription.started", "event_slug": event.slug, "data": {"booth_id": "x-1-en"}}
    )
    # The signature selects which of the two grants the delivery belongs to.
    response = _signed_post(client, body)

    assert response.status_code == 200

    # A delivery signed with neither secret is rejected, not reported as ambiguous.
    rejected = _signed_post(client, body, signature="0" * 64)
    assert rejected.status_code == 401


def test_unknown_event_slug_answers_like_a_bad_signature(client, event, grant):
    body = json.dumps({"event_type": "booth.transcription.started", "event_slug": "no-such-event", "data": {}})
    unknown_slug = _signed_post(client, body)

    known_body = json.dumps({"event_type": "booth.transcription.started", "event_slug": event.slug, "data": {}})
    bad_signature = _signed_post(client, known_body, signature="0" * 64)

    assert unknown_slug.status_code == bad_signature.status_code == 401
    assert unknown_slug.json() == bad_signature.json()


def test_connected_grant_without_a_secret_answers_like_a_bad_signature(client, event, connected_room, grant):
    grant.webhook_secret_key = ""
    grant.save(update_fields=["webhook_secret_key"])
    body = json.dumps({"event_type": "booth.transcription.started", "event_slug": event.slug, "data": {}})

    no_secret = _signed_post(client, body, signature="0" * 64)
    unknown_slug = _signed_post(
        client,
        json.dumps({"event_type": "booth.transcription.started", "event_slug": "no-such-event", "data": {}}),
    )

    assert no_secret.status_code == unknown_slug.status_code == 401
    assert no_secret.json() == unknown_slug.json()


def test_deeply_nested_json_is_rejected(client, event, grant):
    body = "[" * 200000 + "]" * 200000

    response = _signed_post(client, body)

    assert response.status_code == 400


def test_non_string_event_type_is_rejected(client, event, grant):
    body = json.dumps({"event_type": ["booth.transcription.started"], "event_slug": event.slug, "data": {}})

    response = _signed_post(client, body)

    assert response.status_code == 400
