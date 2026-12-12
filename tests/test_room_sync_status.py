"""Per-room VoxBento sync failure state (#171)."""

from __future__ import annotations

import pytest

from interpretation import tasks
from interpretation.models import RoomSyncStatus, VoxbentoOAuthGrant
from interpretation.tasks import _sanitize_reason


@pytest.fixture
def two_rooms(event):
    from eventyay.base.models import Room

    room_a = Room.objects.create(event=event, name="Room A")
    room_b = Room.objects.create(event=event, name="Room B")
    VoxbentoOAuthGrant.objects.create(event=event, access_token="t", event_provisioned=True)
    return room_a, room_b


def _sync(event, room, monkeypatch, response):
    monkeypatch.setattr(tasks, "sync_voxbento_room", lambda *a, **k: response)
    monkeypatch.setattr("interpretation.backends.voxbento_api.get_voxbento_room_langs", lambda *a, **k: {"fr"})
    return tasks._do_sync_single_room_to_voxbento(room.id, event.id, "upsert")


OK = {"room_id": "1"}
CONFLICT = {"error": 409, "detail": "Booth fr has an active session"}


@pytest.mark.django_db
def test_conflict_marks_only_that_room(event, two_rooms, monkeypatch):
    room_a, room_b = two_rooms
    with pytest.raises(tasks.ActiveSessionConflict):
        _sync(event, room_a, monkeypatch, CONFLICT)
    _sync(event, room_b, monkeypatch, OK)

    assert RoomSyncStatus.objects.get(room=room_a).reason == "Booth fr has an active session"
    assert not RoomSyncStatus.objects.filter(room=room_b).exists()


@pytest.mark.django_db
def test_another_rooms_success_keeps_the_failure_and_its_own_success_clears_it(event, two_rooms, monkeypatch):
    room_a, room_b = two_rooms
    with pytest.raises(tasks.ActiveSessionConflict):
        _sync(event, room_a, monkeypatch, CONFLICT)

    _sync(event, room_b, monkeypatch, OK)
    assert RoomSyncStatus.objects.filter(room=room_a).exists()

    _sync(event, room_a, monkeypatch, OK)
    assert not RoomSyncStatus.objects.filter(room=room_a).exists()


@pytest.mark.django_db
def test_exhausted_retries_mark_only_that_room(event, two_rooms, monkeypatch):
    from celery.exceptions import MaxRetriesExceededError

    room_a, room_b = two_rooms
    monkeypatch.setattr(tasks, "_do_sync_single_room_to_voxbento", lambda *a, **k: True)
    monkeypatch.setattr(
        tasks.sync_single_room_to_voxbento, "retry", lambda *a, **k: (_ for _ in ()).throw(MaxRetriesExceededError())
    )

    tasks.sync_single_room_to_voxbento.apply(args=(room_a.id, event.id, "upsert")).get()

    assert RoomSyncStatus.objects.filter(room=room_a).exists()
    assert not RoomSyncStatus.objects.filter(room=room_b).exists()


def test_reason_is_one_short_printable_line():
    assert _sanitize_reason("a\n\tb\x00c   d") == "a b c d"
    long = _sanitize_reason("start-" + "x" * 500 + "-end")
    assert len(long) == 200 and long.startswith("start-x") and long.endswith("…")
    assert _sanitize_reason(None) == ""


@pytest.mark.django_db
def test_overview_shows_failed_room_and_reason(organizer_client, dashboard_url, two_rooms):
    room_a, _room_b = two_rooms
    RoomSyncStatus.objects.create(room=room_a, reason="<b>Booth fr</b> busy")

    content = organizer_client.get(dashboard_url).content.decode()

    assert "Room A" in content
    assert "&lt;b&gt;Booth fr&lt;/b&gt; busy" in content
    assert "Room B</strong>" not in content


@pytest.mark.django_db
def test_a_sync_that_sent_no_request_keeps_the_failure(event, two_rooms, monkeypatch):
    room_a, _room_b = two_rooms
    with pytest.raises(tasks.ActiveSessionConflict):
        _sync(event, room_a, monkeypatch, CONFLICT)

    _sync(event, room_a, monkeypatch, None)

    assert RoomSyncStatus.objects.filter(room=room_a).exists()


@pytest.mark.django_db
def test_overview_hides_failures_of_deleted_rooms(organizer_client, dashboard_url, two_rooms):
    room_a, _room_b = two_rooms
    RoomSyncStatus.objects.create(room=room_a, reason="stale")
    room_a.deleted = True
    room_a.save(update_fields=["deleted"])

    assert "Room A" not in organizer_client.get(dashboard_url).content.decode()


@pytest.mark.django_db
def test_a_slower_success_does_not_clear_a_newer_failure(event, two_rooms, monkeypatch):
    room_a, _room_b = two_rooms

    def success_while_a_newer_sync_fails(*args, **kwargs):
        RoomSyncStatus.objects.create(room=room_a, reason="newer sync was rejected")
        return OK

    monkeypatch.setattr(tasks, "sync_voxbento_room", success_while_a_newer_sync_fails)
    tasks._do_sync_single_room_to_voxbento(room_a.id, event.id, "upsert")

    assert RoomSyncStatus.objects.get(room=room_a).reason == "newer sync was rejected"


def _http_error(status, body=b""):
    import requests

    response = requests.Response()
    response.status_code = status
    response._content = body
    return requests.HTTPError(response=response)


def _raise(error):
    def fail(*args, **kwargs):
        raise error

    return fail


@pytest.mark.django_db
def test_a_permanent_rejection_is_stored_with_its_reason_and_not_retried(event, two_rooms, monkeypatch):
    room_a, room_b = two_rooms
    error = _http_error(422, b'{"detail": "Language xx is not supported"}')
    monkeypatch.setattr(tasks, "sync_voxbento_room", _raise(error))

    needs_retry = tasks._do_sync_single_room_to_voxbento(room_a.id, event.id, "upsert")

    assert needs_retry is False
    assert RoomSyncStatus.objects.get(room=room_a).reason == (
        "VoxBento rejected the sync (HTTP 422): Language xx is not supported"
    )
    assert not RoomSyncStatus.objects.filter(room=room_b).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("status", [401, 408, 429, 500, 503])
def test_a_retryable_http_error_is_retried_without_a_status(event, two_rooms, monkeypatch, status):
    room_a, _room_b = two_rooms
    monkeypatch.setattr(tasks, "sync_voxbento_room", _raise(_http_error(status)))

    assert tasks._do_sync_single_room_to_voxbento(room_a.id, event.id, "upsert") is True
    assert not RoomSyncStatus.objects.filter(room=room_a).exists()


@pytest.mark.django_db
def test_sync_booths_reports_a_rejection_instead_of_a_count(event, two_rooms, monkeypatch):
    from types import SimpleNamespace

    from interpretation.backends.voxbento import VoxbentoBackend

    room_a, _room_b = two_rooms
    error = _http_error(422, b'{"detail": "Language xx is not supported"}')
    monkeypatch.setattr(tasks, "sync_voxbento_room", _raise(error))
    interpretation = SimpleNamespace(room=room_a, room_id=room_a.id, target_languages=["fr"])

    with pytest.raises(Exception, match="Language xx is not supported"):
        VoxbentoBackend().sync_booths(event, interpretation)


@pytest.mark.django_db
def test_a_rejection_for_a_deleted_room_is_not_stored(event, two_rooms):
    room_a, _room_b = two_rooms
    tasks._mark_room_sync_failed(room_a.id + 1000, "no such room")

    assert not RoomSyncStatus.objects.exists()


@pytest.mark.django_db
def test_a_success_with_an_empty_body_still_clears_the_failure(event, two_rooms, monkeypatch):
    room_a, _room_b = two_rooms
    with pytest.raises(tasks.ActiveSessionConflict):
        _sync(event, room_a, monkeypatch, CONFLICT)

    _sync(event, room_a, monkeypatch, {})

    assert not RoomSyncStatus.objects.filter(room=room_a).exists()
