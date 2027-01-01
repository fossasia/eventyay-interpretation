"""Tests for the VoxBento webhook receiver."""

from __future__ import annotations

import ast
import hashlib
import hmac
import importlib
import inspect
import json
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from interpretation import views_webhooks
from interpretation.backends.voxbento_api import WEBHOOK_EVENT_TYPES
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


def _sign(body, secret=WEBHOOK_SECRET):
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _post_raw(client, body, signature):
    return client.post(
        reverse("plugins:interpretation:voxbento_webhook"),
        data=body,
        content_type="application/json",
        HTTP_X_VOXBENTO_SIGNATURE=signature,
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


@pytest.mark.parametrize("previous", [None, [None, {"participant_id": "p1"}]])
def test_leaving_tolerates_invalid_legacy_entries(client, event, connected_room, interpretation, grant, previous):
    interpretation.backend_config = {"active_interpreters": previous, "other": "preserve"}
    interpretation.save(update_fields=["backend_config"])
    response = _post_webhook(client, event, connected_room, "booth.interpreter.left", participant_id="p1")
    assert response.status_code == 200
    interpretation.refresh_from_db()
    assert interpretation.backend_config == {"active_interpreters": [], "other": "preserve"}


def test_leaving_one_booth_keeps_the_other_interpreters(client, event, connected_room, interpretation, grant):
    def send(action, code, participant, **kwargs):
        response = _post_webhook(
            client,
            event,
            connected_room,
            f"booth.interpreter.{action}",
            booth_id=f"{event.slug}-{connected_room.pk}-{code}",
            participant_id=participant,
            language_code=code,
            **kwargs,
        )
        assert response.status_code == 200

    send("joined", "de", "first", display_name="A")
    send("joined", "de", "second", display_name="B")
    send("joined", "de", "second", display_name="Updated name")
    send("joined", "fr", "first", display_name="C")
    send("left", "de", "first")
    send("left", "de", "first")
    interpretation.refresh_from_db()
    entries = interpretation.backend_config["active_interpreters"]
    assert sorted(entry["display_name"] for entry in entries) == ["C", "Updated name"]
    assert "booth.interpreter.left" in WEBHOOK_EVENT_TYPES


def test_late_presence_deliveries_do_not_restore_a_departed_interpreter_or_undo_a_rejoin(
    client, event, connected_room, interpretation, grant
):
    now = timezone.now()

    def send(action, seconds_ago):
        response = _post_webhook(
            client,
            event,
            connected_room,
            f"booth.interpreter.{action}",
            participant_id="p1",
            display_name="Interpreter",
            occurred_at=(now - timedelta(seconds=seconds_ago)).isoformat(),
        )
        assert response.status_code == 200

    send("left", 30)
    send("joined", 40)
    interpretation.refresh_from_db()
    assert not interpretation.backend_config.get("active_interpreters")
    send("joined", 10)
    send("left", 30)
    interpretation.refresh_from_db()
    assert len(interpretation.backend_config["active_interpreters"]) == 1


def test_webhook_is_accepted_but_ignored_after_the_organizer_disconnects(
    client, event, connected_room, interpretation, grant
):
    grant.is_disconnected = True
    grant.save(update_fields=["is_disconnected"])

    with patch(NOTIFY_TARGET) as notify:
        response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    interpretation.refresh_from_db()
    # A failure status would count towards VoxBento switching off the subscription other events still use.
    assert response.status_code == 200
    assert interpretation.status != RoomInterpretation.STATUS_RUNNING
    notify.assert_not_called()


def test_wrong_signature_for_a_disconnected_event_is_rejected(client, event, grant):
    grant.is_disconnected = True
    grant.save(update_fields=["is_disconnected"])
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": event.slug, "data": {}})

    response = _post_raw(client, body, _sign(body, secret="whsec-wrong"))

    assert response.status_code == 401


def test_connected_event_wins_over_a_disconnected_one_with_the_same_slug_and_secret(client, event, grant):
    from eventyay.base.models import Event, Organizer

    other_event = Event.objects.create(
        organizer=Organizer.objects.create(name="Other Organizer", slug="otherorg"),
        name="Other Event",
        slug=event.slug,
        date_from=event.date_from,
        date_to=event.date_to,
        currency="USD",
        locale="en",
        email="other@example.com",
    )
    VoxbentoOAuthGrant.objects.create(event=other_event, webhook_secret_key=WEBHOOK_SECRET)
    grant.is_disconnected = True
    grant.save(update_fields=["is_disconnected"])
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": event.slug, "data": {}})

    with patch("interpretation.views_webhooks.VoxbentoWebhookReceiverView.handle_interpreter_joined") as handler:
        response = _post_raw(client, body, _sign(body))

    assert response.status_code == 200
    handler.assert_called_once_with(other_event, {})


def test_non_ascii_signature_is_rejected_instead_of_crashing(client, event, grant):
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": event.slug, "data": {}})

    response = _post_raw(client, body, f"t={int(time.time())},v1=éé")

    assert response.status_code == 401


def test_body_that_is_not_valid_utf8_is_a_bad_request(client, event, grant):
    response = _post_raw(client, b"\xc3\x28", f"t={int(time.time())},v1=abc")

    assert response.status_code == 400


def test_unknown_event_slug_looks_like_a_bad_signature(client, event, grant):
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": "no-such-event", "data": {}})

    response = _post_raw(client, body, _sign(body))

    assert response.status_code == 401


def test_null_data_with_a_valid_signature_is_ignored(client, event, grant):
    body = json.dumps({"event_type": "booth.transcription.started", "event_slug": event.slug, "data": None})

    response = _post_raw(client, body, _sign(body))

    assert response.status_code == 200


def test_same_event_slug_under_two_organizers_still_reaches_the_right_event(
    client, event, connected_room, interpretation, grant
):
    from eventyay.base.models import Event, Organizer

    other_organizer = Organizer.objects.create(name="Other Organizer", slug="otherorg")
    other_event = Event.objects.create(
        organizer=other_organizer,
        name="Other Event",
        slug=event.slug,
        date_from=event.date_from,
        date_to=event.date_to,
        currency="USD",
        locale="en",
        email="other@example.com",
    )
    VoxbentoOAuthGrant.objects.create(event=other_event, webhook_secret_key="whsec-other")

    with patch(NOTIFY_TARGET) as notify:
        response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    interpretation.refresh_from_db()
    assert response.status_code == 200
    assert interpretation.status == RoomInterpretation.STATUS_RUNNING
    notify.assert_called_once_with(event)


def test_same_event_slug_is_resolved_to_the_grant_whose_secret_signed_the_request(client, event, grant):
    from eventyay.base.models import Event, Organizer

    other_organizer = Organizer.objects.create(name="Other Organizer", slug="otherorg")
    other_event = Event.objects.create(
        organizer=other_organizer,
        name="Other Event",
        slug=event.slug,
        date_from=event.date_from,
        date_to=event.date_to,
        currency="USD",
        locale="en",
        email="other@example.com",
    )
    # Created after `grant`, so a selector that always picks the first grant for the slug would get this wrong.
    VoxbentoOAuthGrant.objects.create(event=other_event, webhook_secret_key="whsec-other")
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": event.slug, "data": {}})
    view_handler = "interpretation.views_webhooks.VoxbentoWebhookReceiverView.handle_interpreter_joined"

    with patch(view_handler) as handler:
        response = _post_raw(client, body, _sign(body, secret="whsec-other"))

    assert response.status_code == 200
    handler.assert_called_once_with(other_event, {})


def test_event_type_that_is_not_a_string_is_a_bad_request(client, event, grant):
    body = json.dumps({"event_type": ["booth.interpreter.joined"], "event_slug": event.slug, "data": {}})

    response = _post_raw(client, body, _sign(body))

    assert response.status_code == 400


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


def test_oversized_body_is_rejected_before_any_signature_work(client, event, grant):
    body = json.dumps(
        {"event_type": "x", "event_slug": event.slug, "data": {"pad": "a" * views_webhooks.MAX_BODY_BYTES}}
    )

    signature = _sign(body)
    with patch("interpretation.views_webhooks.hmac.new") as hmac_new:
        response = _post_raw(client, body, signature)

    assert response.status_code == 413
    hmac_new.assert_not_called()


def test_only_a_bounded_number_of_grants_are_checked_per_request(client, event, grant):
    from eventyay.base.models import Event, Organizer

    other_organizer = Organizer.objects.create(name="Other Organizer", slug="otherorg")
    other_event = Event.objects.create(
        organizer=other_organizer,
        name="Other Event",
        slug=event.slug,
        date_from=event.date_from,
        date_to=event.date_to,
        currency="USD",
        locale="en",
        email="other@example.com",
    )
    VoxbentoOAuthGrant.objects.create(event=other_event, webhook_secret_key="whsec-other")
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": event.slug, "data": {}})

    with patch.object(views_webhooks, "MAX_GRANTS_PER_SLUG", 1):
        response = _post_raw(client, body, _sign(body, secret="whsec-other"))

    assert response.status_code == 401


def test_unknown_slug_still_does_an_hmac_so_timing_does_not_reveal_connected_slugs(client, event, grant):
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": "no-such-event", "data": {}})

    signature = _sign(body)
    with patch("interpretation.views_webhooks.hmac.new", wraps=hmac.new) as hmac_new:
        response = _post_raw(client, body, signature)

    assert response.status_code == 401
    assert hmac_new.call_count == 1


def test_webhook_is_ignored_when_the_organizer_disconnects_while_it_is_being_handled(
    client, event, connected_room, interpretation, grant
):
    real_find = views_webhooks.VoxbentoWebhookReceiverView._find_verified_grant

    def find_then_disconnect(self, *args, **kwargs):
        found = real_find(self, *args, **kwargs)
        VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(is_disconnected=True)
        return found

    with (
        patch.object(views_webhooks.VoxbentoWebhookReceiverView, "_find_verified_grant", find_then_disconnect),
        patch(NOTIFY_TARGET) as notify,
    ):
        response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    interpretation.refresh_from_db()
    assert response.status_code == 200
    assert interpretation.status != RoomInterpretation.STATUS_RUNNING
    notify.assert_not_called()


def test_webhook_is_rejected_when_the_secret_changes_while_it_is_being_handled(
    client, event, connected_room, interpretation, grant
):
    real_find = views_webhooks.VoxbentoWebhookReceiverView._find_verified_grant

    def find_then_reconnect(self, *args, **kwargs):
        found = real_find(self, *args, **kwargs)
        VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(webhook_secret_key="whsec-new")
        return found

    with (
        patch.object(views_webhooks.VoxbentoWebhookReceiverView, "_find_verified_grant", find_then_reconnect),
        patch(NOTIFY_TARGET) as notify,
    ):
        response = _post_webhook(client, event, connected_room, "booth.transcription.started", session_id="sess-1")

    interpretation.refresh_from_db()
    assert response.status_code == 401
    assert interpretation.status != RoomInterpretation.STATUS_RUNNING
    notify.assert_not_called()


def test_hitting_the_grant_cap_is_logged(client, event, grant, caplog):
    body = json.dumps({"event_type": "booth.interpreter.joined", "event_slug": event.slug, "data": {}})

    with patch.object(views_webhooks, "MAX_GRANTS_PER_SLUG", 1), caplog.at_level("WARNING"):
        _post_raw(client, body, _sign(body))

    assert any("only the first 1 are checked" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("interpreter,age", [("manual", 0), ("voxbento", 3900)])
def test_ignore_unrelated_or_expired_presence(client, event, connected_room, interpretation, grant, interpreter, age):
    interpretation.interpreter = interpreter
    interpretation.save(update_fields=["interpreter"])
    _post_webhook(
        client,
        event,
        connected_room,
        "booth.interpreter.joined",
        participant_id="old",
        occurred_at=(timezone.now() - timedelta(seconds=age)).isoformat(),
    )
    interpretation.refresh_from_db()
    assert not interpretation.backend_config.get("active_interpreters")
