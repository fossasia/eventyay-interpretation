"""Attendee routes must use the right room and expose only public status."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
import requests
from django.utils import timezone
from django_scopes import scope

from interpretation.models import RoomInterpretation, VoxbentoOAuthGrant

pytestmark = pytest.mark.django_db


@pytest.fixture
def attendee_url(event, room):
    with scope(event=event):
        RoomInterpretation.objects.create(
            room=room, interpreter="voxbento", backend_config={"voxbento_room_id": str(room.pk + 100)}
        )
    return f"/api/v1/organizers/{event.organizer.slug}/events/{event.slug}/rooms/{room.pk}/interpretation/"


@pytest.fixture
def voxbento():
    with patch("interpretation.api.RoomInterpretationViewSet._make_voxbento_request") as request:
        yield request


def test_oauth_room_and_listener_use_the_eventyay_id(organizer_client, attendee_url, voxbento, event, room):
    data = {
        "room_id": room.pk + 100,
        "eventyay_room_id": str(room.pk),
        "booths": [{"language": "fr", "is_live": True, "whip_path": "private"}, {"language": "de", "is_live": False}],
    }
    voxbento.return_value = Mock(ok=True, **{"json.return_value": data}), True, None
    result = organizer_client.get(attendee_url + "booth-status/")
    assert result.status_code == 200
    booths = result.json()["booths"]
    assert [(b["language_code"], b["ingest_status"]) for b in booths] == [("fr", "connected"), ("de", "disconnected")]
    assert b"private" not in result.content
    path = f"api/v1/events/{event.slug}/rooms/{room.pk}"
    voxbento.assert_called_once_with("GET", path, legacy_path=f"api/events/{event.slug}/booths")

    voxbento.return_value = Mock(ok=True, **{"json.return_value": {"listener_token": "listen"}}), True, None
    assert organizer_client.post(attendee_url + "listener-token/").json() == {"token": "listen"}
    assert voxbento.call_args.args == ("POST", path + "/listener-token")


def test_legacy_booths_prefer_explicit_mapping_and_do_not_expose_chat(organizer_client, attendee_url, voxbento, room):
    booths = [
        {"room_id": room.pk, "language_code": "wrong"},
        {"room_id": room.pk + 100, "language_code": "de", "participants": ["private"], "chat_messages": ["private"]},
        {"room_id": room.pk + 100, "language_code": "wrong", "eventyay_room_id": "999999"},
        {"room_id": room.pk + 102, "language_code": "fr", "eventyay_room_id": str(room.pk), "type": "ai"},
    ]
    voxbento.return_value = Mock(ok=True, **{"json.return_value": {"booths": booths}}), False, None
    result = organizer_client.get(attendee_url + "booth-status/")
    assert [(b["language_code"], b["type"]) for b in result.json()["booths"]] == [("de", "human"), ("fr", "ai")]
    assert b"private" not in result.content


def test_caption_destinations_are_built_from_the_connection_and_room(
    organizer_client, attendee_url, voxbento, connected_event, room
):
    with scope(event=connected_event):
        VoxbentoOAuthGrant.objects.create(event=connected_event, access_token="granted")
        RoomInterpretation.objects.filter(room=room).update(
            language_streams=[{"language": "French", "caption_ws_url": "wss://unrelated.example/ws/captions/demo"}]
        )
    voxbento.return_value = Mock(ok=True, **{"json.return_value": {"listener_token": "listen"}}), True, None
    result = organizer_client.post(attendee_url + "listener-token/")
    base = f"wss://voxbento.example.com/ws/captions/{connected_event.slug}-{room.pk + 100}"
    assert result.json() == {"token": "listen", "caption_ws_urls": [base + "-floor", base + "-fr"]}
    assert "no-store" in result["Cache-Control"]


@pytest.mark.parametrize("payload", [None, {"eventyay_room_id": "wrong", "booths": [{"language": "fr"}]}])
def test_unusable_provider_reply_has_no_booths_or_token(organizer_client, attendee_url, voxbento, payload):
    voxbento.return_value = Mock(ok=True, **{"json.return_value": payload}), True, None
    assert organizer_client.get(attendee_url + "booth-status/").json() == {"booths": []}
    assert organizer_client.post(attendee_url + "listener-token/").status_code == 502


def test_private_event_does_not_fetch_booths_for_an_anonymous_visitor(client, attendee_url, voxbento):
    assert client.get(attendee_url + "booth-status/").status_code in (401, 403)
    voxbento.assert_not_called()


def test_listener_retries_with_a_reconnected_grant_without_expiring_it(organizer_client, attendee_url, connected_event):
    expires_at = timezone.now() + timedelta(hours=1)
    with scope(event=connected_event):
        grant = VoxbentoOAuthGrant.objects.create(event=connected_event, access_token="previous", expires_at=expires_at)
    seen = []

    def request(method, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        seen.append(kwargs["headers"]["Authorization"])
        if len(seen) == 1:
            grant.access_token = "replacement"
            grant.save(update_fields=["access_token"])
            return Mock(status_code=401)
        return Mock(status_code=200, ok=True, **{"json.return_value": {"listener_token": "listen"}})

    with (
        patch("interpretation.api.requests.request", side_effect=request),
        patch("interpretation.backends.voxbento_oauth.call_voxbento_refresh", side_effect=AssertionError) as refresh,
    ):
        result = organizer_client.post(attendee_url + "listener-token/")
    refresh.assert_not_called()
    assert seen == ["Bearer previous", "Bearer replacement"]
    assert result.json()["token"] == "listen"
    grant.refresh_from_db()
    assert grant.expires_at == expires_at


def test_listener_rejects_redirects_and_hides_transport_details(organizer_client, attendee_url, connected_event):
    with patch("interpretation.api.requests.request") as request:
        request.return_value = Mock(status_code=307, ok=True, **{"json.return_value": {"token": "wrong"}})
        result = organizer_client.post(attendee_url + "listener-token/")
        assert request.call_args.kwargs["allow_redirects"] is False
        assert result.status_code == 502
        request.side_effect = requests.ConnectionError("private host")
        result = organizer_client.post(attendee_url + "listener-token/")
        assert result.status_code == 503
        assert b"private host" not in result.content


@pytest.mark.parametrize("interpreter", ["susi", "voxbento"])
def test_no_caption_destination_without_a_confirmed_voxbento_mapping(
    organizer_client, attendee_url, voxbento, connected_event, room, interpreter
):
    with scope(event=connected_event):
        VoxbentoOAuthGrant.objects.create(event=connected_event, access_token="granted")
        RoomInterpretation.objects.filter(room=room).update(
            interpreter=interpreter,
            backend_config={"voxbento_room_id": "91"} if interpreter == "susi" else {},
            backend_session_id="91",
            language_streams=[{"language": "French"}],
        )
    voxbento.return_value = Mock(ok=True, **{"json.return_value": {"listener_token": "listen"}}), True, None
    assert organizer_client.post(attendee_url + "listener-token/").json() == {"token": "listen"}
