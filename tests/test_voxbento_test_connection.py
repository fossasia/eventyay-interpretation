from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
import redis.exceptions
import requests
from django.utils import timezone

from interpretation.forms import verify_voxbento_connection
from interpretation.models import VoxbentoOAuthGrant


def _response(status_code, body=b"{}"):
    response = requests.Response()
    response.status_code = status_code
    response._content = body
    return response


@pytest.fixture
def grant(event):
    event.settings.set("interpretation_voxbento_base_url", "https://voxbento.test")
    return VoxbentoOAuthGrant.objects.create(
        event=event,
        access_token="access",
        refresh_token="refresh",
        expires_at=timezone.now() + timedelta(hours=1),
    )


@pytest.fixture
def click_test(grant):
    """Click Test connection and return (succeeded, message, mocked GET)."""

    def click(answer=None, refresh=None):
        with (
            patch("requests.get", side_effect=[answer]) as get,
            patch("requests.post", side_effect=[refresh]),
            patch("interpretation.forms.messages") as messages,
        ):
            verify_voxbento_connection(grant.event, request=None)
        assert messages.success.called != messages.error.called
        shown = messages.success if messages.success.called else messages.error
        return messages.success.called, str(shown.call_args.args[1]), get

    return click


@pytest.mark.django_db
def test_success_needs_an_answer_from_voxbento(click_test, grant):
    succeeded, message, get = click_test(_response(200))

    assert succeeded
    assert "Successfully connected" in message
    assert get.call_args.args[0] == f"https://voxbento.test/api/v1/events/{grant.event.slug}"
    assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer access"}
    # Following a redirect to a login page would end in a 200 and look like success.
    assert get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "answer, expected",
    [
        (requests.ConnectionError("refused"), "can't be reached"),
        (requests.Timeout("timed out"), "can't be reached"),
        (_response(503), "can't be reached"),
        (_response(302), "can't be reached"),
        (_response(401), "connect to VoxBento again"),
        (_response(403), "doesn't have access"),
        (_response(404), "try again in a moment"),
    ],
)
def test_failure_says_what_went_wrong(click_test, answer, expected):
    succeeded, message, _ = click_test(answer)

    assert not succeeded
    assert expected in message


@pytest.mark.django_db
def test_expired_token_is_refreshed_before_the_check(click_test, grant):
    VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(expires_at=timezone.now() - timedelta(days=1))
    refreshed = _response(200, b'{"access_token": "new", "refresh_token": "new-refresh", "expires_in": 3600}')

    succeeded, _, get = click_test(_response(200), refresh=refreshed)

    assert succeeded
    assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer new"}


@pytest.mark.django_db
def test_rejected_refresh_token_asks_to_reconnect(click_test, grant):
    VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(expires_at=timezone.now() - timedelta(days=1))

    succeeded, message, get = click_test(refresh=_response(400))

    assert not succeeded
    assert "connect to VoxBento again" in message
    get.assert_not_called()


@pytest.mark.django_db
def test_disconnected_event_asks_to_reconnect(click_test, grant):
    VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(is_disconnected=True)

    succeeded, message, get = click_test()

    assert not succeeded
    assert "connect to VoxBento again" in message
    get.assert_not_called()


@pytest.mark.django_db
def test_rejected_token_is_flagged_for_reauthorization(click_test, grant):
    succeeded, _, _ = click_test(_response(401))

    grant.refresh_from_db()
    assert not succeeded
    assert grant.needs_reauth


@pytest.mark.django_db
def test_rejected_token_does_not_flag_a_newer_connection(grant):
    from interpretation.backends.voxbento_api import check_voxbento_oauth_connection
    from interpretation.backends.voxbento_credentials import VoxbentoError

    def reconnect_meanwhile(*args, **kwargs):
        VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(access_token="newer")
        return _response(401)

    with patch("requests.get", side_effect=reconnect_meanwhile), pytest.raises(VoxbentoError):
        check_voxbento_oauth_connection(grant.event, grant)

    grant.refresh_from_db()
    assert not grant.needs_reauth


@pytest.mark.django_db
def test_grant_deleted_during_the_test_asks_to_reconnect(grant):
    gone = patch(
        "interpretation.backends.voxbento_api.get_valid_access_token",
        side_effect=VoxbentoOAuthGrant.DoesNotExist,
    )
    with gone, patch("interpretation.forms.messages") as messages:
        verify_voxbento_connection(grant.event, request=None)

    assert messages.error.called
    assert "connect to VoxBento again" in str(messages.error.call_args.args[1])


@pytest.mark.django_db
def test_redis_down_during_token_refresh_says_try_later(grant):
    redis_down = patch(
        "interpretation.backends.voxbento_api.get_valid_access_token",
        side_effect=redis.exceptions.ConnectionError,
    )
    with redis_down, patch("interpretation.forms.messages") as messages:
        verify_voxbento_connection(grant.event, request=None)

    assert messages.error.called
    assert "can't be reached right now" in str(messages.error.call_args.args[1])
