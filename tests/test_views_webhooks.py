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
SYNC_TARGET = "interpretation.signals._do_sync_single_room_to_voxbento"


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


def test_webhook_status_update_does_not_sync_back_to_voxbento(client, event, connected_room, grant):
    with patch(NOTIFY_TARGET), patch(SYNC_TARGET) as sync:
        response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    assert response.status_code == 200
    sync.assert_not_called()


def test_config_change_still_syncs_to_voxbento(connected_room, interpretation):
    interpretation.source_language = "de"
    with patch(SYNC_TARGET, return_value=False) as sync:
        interpretation.save()

    sync.assert_called_once()
