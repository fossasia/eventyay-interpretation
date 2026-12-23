from unittest.mock import MagicMock, patch

import pytest
import requests

from interpretation.backends.registry import (
    INTERPRETER_VOXBENTO,
    get_backend,
    is_registered_interpreter,
)
from interpretation.backends.voxbento import VoxbentoBackend
from interpretation.backends.voxbento_credentials import (
    clear_voxbento_credentials,
    get_voxbento_api_key,
    get_voxbento_base_url,
    get_voxbento_server_url,
    is_voxbento_configured,
    save_voxbento_credentials,
    voxbento_server_host,
)
from interpretation.backends.voxbento_oauth import (
    VoxbentoReauthorizationRequired,
    VoxbentoRoomRejected,
    VoxbentoTemporarilyUnavailable,
)
from interpretation.models import VoxbentoOAuthGrant
from interpretation.tasks import _do_sync_single_room_to_voxbento, sync_single_room_to_voxbento


@pytest.fixture
def empty_event(event):
    """An event with no credentials."""
    return event


def test_voxbento_backend_is_registered():
    assert is_registered_interpreter(INTERPRETER_VOXBENTO)
    backend = get_backend(INTERPRETER_VOXBENTO)
    assert isinstance(backend, VoxbentoBackend)
    assert backend.id == INTERPRETER_VOXBENTO


def test_voxbento_credentials_facade(empty_event):
    from eventyay.base.settings import GlobalSettingsObject

    GlobalSettingsObject().settings.delete("voxbento_base_url")

    assert not is_voxbento_configured(empty_event)

    save_voxbento_credentials(empty_event, "https://voxbento.test", "vb_12345")

    assert is_voxbento_configured(empty_event)
    assert get_voxbento_base_url(empty_event) == "https://voxbento.test"
    assert get_voxbento_api_key(empty_event) == "vb_12345"
    assert voxbento_server_host(empty_event) == "voxbento.test"

    clear_voxbento_credentials(empty_event)
    assert not is_voxbento_configured(empty_event)
    assert get_voxbento_base_url(empty_event) == ""
    assert get_voxbento_api_key(empty_event) == ""


def test_voxbento_backend_start(empty_event):
    backend = get_backend(INTERPRETER_VOXBENTO)

    class DummyInterpretation:
        room_id = 42

    empty_event.slug = "my-event"
    interpretation = DummyInterpretation()

    # The start method for voxbento should return a composite ID
    session_id = backend.start(empty_event, interpretation, stream_url="")
    assert session_id == "my-event-42"


def test_voxbento_backend_sync_booths_reraises_temporarily_unavailable(empty_event):
    backend = get_backend(INTERPRETER_VOXBENTO)

    class DummyInterpretation:
        room_id = 42
        room = None
        target_languages = []

    with (
        patch("interpretation.tasks._do_sync_single_room_to_voxbento", return_value=True),
        pytest.raises(VoxbentoTemporarilyUnavailable),
    ):
        backend.sync_booths(empty_event, DummyInterpretation())


@pytest.mark.parametrize(
    "base_url, in_container, docker_desktop, expected",
    [
        ("http://localhost:8001", True, True, "http://host.docker.internal:8001"),
        ("http://localhost:8001", True, False, "http://localhost:8001"),
        ("http://localhost:8001", False, True, "http://localhost:8001"),
        ("https://voxbento.test/base", True, True, "https://voxbento.test/base"),
        ("http://user:secret@localhost:8001/base", True, True, "http://user:secret@host.docker.internal:8001/base"),
        ("http://localhost/base", True, True, "http://host.docker.internal/base"),
        ("http://localhost:99999", True, True, "http://host.docker.internal:99999"),
    ],
)
def test_requests_from_a_container_reach_the_machine(
    empty_event, monkeypatch, base_url, in_container, docker_desktop, expected
):
    def resolve(host):
        if not docker_desktop:
            raise OSError
        return "192.0.2.1"

    credentials = "interpretation.backends.voxbento_credentials."
    monkeypatch.setattr(credentials + "get_voxbento_base_url", lambda event: base_url)
    monkeypatch.setattr(credentials + "os.path.exists", lambda path: in_container)
    monkeypatch.setattr(credentials + "socket.gethostbyname", resolve)
    assert get_voxbento_server_url(empty_event) == expected


def test_an_unusable_base_url_is_an_error_answer(empty_event):
    from interpretation.api import RoomInterpretationViewSet
    from interpretation.backends.voxbento_credentials import VoxbentoError

    view = RoomInterpretationViewSet()
    view.event = empty_event
    with patch(
        "interpretation.backends.voxbento_credentials.get_voxbento_server_url", side_effect=VoxbentoError("bad")
    ):
        assert view._make_voxbento_request("GET", "api/v1/x") == (None, False, {"detail": "bad", "status": 400})


@pytest.mark.django_db
def test_do_sync_single_room_422_raises_and_sets_flag(event, connected_room):
    grant = VoxbentoOAuthGrant.objects.create(event=event)
    resp = MagicMock(status_code=422, text="Unprocessable")
    resp.json.return_value = {"detail": "Unsupported language: Persian"}
    exc = requests.HTTPError(response=resp)

    with patch("interpretation.tasks.sync_room", side_effect=exc):
        with pytest.raises(VoxbentoRoomRejected, match="Unsupported language: Persian"):
            _do_sync_single_room_to_voxbento(connected_room.id, event.id, "upsert")

    grant.refresh_from_db()
    assert grant.room_sync_failed is True


@pytest.mark.django_db
def test_do_sync_single_room_500_retries(event, connected_room):
    grant = VoxbentoOAuthGrant.objects.create(event=event)
    resp = MagicMock(status_code=500, text="Internal Server Error")
    exc = requests.HTTPError(response=resp)

    with patch("interpretation.tasks.sync_room", side_effect=exc):
        assert _do_sync_single_room_to_voxbento(connected_room.id, event.id, "upsert") is True

    grant.refresh_from_db()
    assert grant.room_sync_failed is False


@pytest.mark.parametrize("failure", [VoxbentoRoomRejected("bad"), VoxbentoReauthorizationRequired("expired")])
def test_sync_single_room_task_does_not_retry_permanent_failures(failure):
    with (
        patch("interpretation.tasks._do_sync_single_room_to_voxbento", side_effect=failure) as mock_sync,
        patch.object(sync_single_room_to_voxbento, "retry") as mock_retry,
    ):
        sync_single_room_to_voxbento(1, 1, "upsert")

    mock_sync.assert_called_once_with(1, 1, "upsert")
    mock_retry.assert_not_called()


@pytest.mark.django_db
def test_do_sync_single_room_401_raises_reauth(event, connected_room):
    VoxbentoOAuthGrant.objects.create(event=event)
    error = VoxbentoReauthorizationRequired("VoxBento rejected the access token", access_token="token")

    with patch("interpretation.tasks.sync_room", side_effect=error):
        with pytest.raises(VoxbentoReauthorizationRequired) as raised:
            _do_sync_single_room_to_voxbento(connected_room.id, event.id, "upsert")

    assert raised.value.access_token == "token"


@pytest.mark.django_db
def test_room_interpretation_save_swallows_rejection(connected_room):
    interpretation = connected_room.interpretation
    interpretation.source_language = "de"

    with (
        patch(
            "interpretation.signals._do_sync_single_room_to_voxbento", side_effect=VoxbentoRoomRejected("bad")
        ) as mock_sync,
        patch("interpretation.signals.sync_single_room_to_voxbento.delay") as mock_delay,
    ):
        interpretation.save()

    mock_sync.assert_called_once()
    mock_delay.assert_not_called()


@pytest.mark.django_db
def test_sync_api_returns_400_on_voxbento_room_rejected(organizer_client, event, connected_room):
    url = (
        f"/api/v1/organizers/{event.organizer.slug}/events/{event.slug}/rooms/{connected_room.pk}/interpretation/sync/"
    )
    with patch(
        "interpretation.backends.voxbento.VoxbentoBackend.sync_booths",
        side_effect=VoxbentoRoomRejected("Unsupported language: Persian"),
    ):
        response = organizer_client.post(url)

    assert response.status_code == 400
    assert response.json()["detail"] == "Unsupported language: Persian"


@pytest.mark.django_db
def test_sync_api_returns_401_on_voxbento_reauth(organizer_client, event, connected_room):
    url = (
        f"/api/v1/organizers/{event.organizer.slug}/events/{event.slug}/rooms/{connected_room.pk}/interpretation/sync/"
    )
    with patch(
        "interpretation.backends.voxbento.VoxbentoBackend.sync_booths",
        side_effect=VoxbentoReauthorizationRequired("VoxBento rejected the access token"),
    ):
        response = organizer_client.post(url)

    assert response.status_code == 401
    assert "VoxBento requires reauthorization" in response.json()["detail"]
