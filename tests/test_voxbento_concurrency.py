from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import redis.exceptions
import requests
from django.urls import reverse
from django.utils import timezone
from django_scopes import scope
from eventyay.base.settings import GlobalSettingsObject

from interpretation.backends.voxbento_credentials import VoxbentoError, clear_voxbento_credentials
from interpretation.backends.voxbento_oauth import VoxbentoReauthorizationRequired, get_valid_access_token
from interpretation.models import VoxbentoOAuthGrant


@pytest.fixture
def empty_event(event):
    return event


@pytest.mark.django_db
@pytest.mark.parametrize("reconnected", [False, True])
def test_refresh_rejection_only_invalidates_the_pair_it_tried(event, reconnected):
    event.settings.set("interpretation_voxbento_base_url", "https://voxbento.test")
    with scope(event=event):
        grant = VoxbentoOAuthGrant.objects.create(event=event, access_token="old", refresh_token="old-refresh")

    def reject(*args):
        if reconnected:
            with scope(event=event):
                VoxbentoOAuthGrant.objects.filter(event=event).update(
                    access_token="replacement", refresh_token="replacement-refresh"
                )
        raise VoxbentoReauthorizationRequired("Old pair revoked")

    with (
        patch("interpretation.backends.voxbento_oauth.call_voxbento_refresh", side_effect=reject),
        pytest.raises(VoxbentoReauthorizationRequired),
    ):
        get_valid_access_token(grant.pk)
    grant.refresh_from_db()
    assert grant.needs_reauth is not reconnected
    assert grant.access_token == ("replacement" if reconnected else "old")


@pytest.mark.django_db
def test_voxbento_disconnect_concurrency(empty_event):

    grant = VoxbentoOAuthGrant(event=empty_event)
    grant.save()

    with patch(
        "interpretation.backends.voxbento_oauth._get_cache_lock",
        side_effect=redis.exceptions.LockError("Lock already held"),
    ):
        with pytest.raises(VoxbentoError, match="The integration is currently syncing"):
            clear_voxbento_credentials(empty_event)


@pytest.mark.django_db
def test_voxbento_refresh_disconnect_concurrency(empty_event):
    gs = type("GS", (), {"settings": {"voxbento_client_id": "test", "voxbento_client_secret": "secret"}})()

    empty_event.settings.set("interpretation_voxbento_base_url", "https://voxbento.test")

    grant = VoxbentoOAuthGrant(
        event=empty_event,
        access_token="old_access",
        refresh_token="old_refresh",
        expires_at=timezone.now() - timedelta(minutes=10),
    )
    grant.save()

    class MockResponse:
        status_code = 200
        ok = True

        def json(self):
            grant.refresh_from_db()
            grant.is_disconnected = True
            grant.save(update_fields=["is_disconnected"])

            return {"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 3600}

    with patch("eventyay.base.settings.GlobalSettingsObject", lambda: gs):
        with patch("requests.post", lambda *args, **kwargs: MockResponse()):
            with pytest.raises(
                VoxbentoReauthorizationRequired, match="Integration disconnected during refresh network call"
            ):
                get_valid_access_token(grant.id)


@pytest.mark.django_db
def test_voxbento_refresh_uses_extended_timeout_and_lock(empty_event):

    gs = type("GS", (), {"settings": {"voxbento_client_id": "test", "voxbento_client_secret": "secret"}})()
    empty_event.settings.set("interpretation_voxbento_base_url", "https://voxbento.test")
    grant = VoxbentoOAuthGrant.objects.create(
        event=empty_event,
        access_token="old_access",
        refresh_token="old_refresh",
        expires_at=timezone.now() - timedelta(minutes=10),
    )

    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(
        {"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 3600}
    ).encode("utf-8")

    with (
        patch("eventyay.base.settings.GlobalSettingsObject", lambda: gs),
        patch("requests.post", return_value=response) as mock_post,
        patch("interpretation.backends.voxbento_oauth._get_cache_lock", return_value=nullcontext()) as mock_lock,
    ):
        token = get_valid_access_token(grant.id)

    assert token == "new_access"
    assert mock_post.call_args.kwargs["timeout"] == (5.0, 15.0)
    mock_lock.assert_called_once_with(f"voxbento:refresh:{grant.id}", timeout=30, blocking_timeout=25)
    grant.refresh_from_db()
    assert grant.access_token == "new_access"
    assert grant.refresh_token == "new_refresh"


@pytest.mark.django_db
def test_disconnect_and_callback_wait_longer_than_refresh_lease(
    organizer_client, event, django_capture_on_commit_callbacks
):

    settings = GlobalSettingsObject().settings
    settings.set("voxbento_client_id", "test-client")
    settings.set("voxbento_client_secret", "test-secret")
    settings.set("voxbento_base_url", "https://voxbento.example.com")

    grant = VoxbentoOAuthGrant.objects.create(event=event, access_token="old", refresh_token="old-r")
    lock_key = f"voxbento:refresh:{grant.id}"

    revoke_response = requests.Response()
    revoke_response.status_code = 200
    with (
        patch("requests.post", return_value=revoke_response) as mock_revoke,
        patch(
            "interpretation.backends.voxbento_oauth._get_cache_lock", return_value=nullcontext()
        ) as mock_disconnect_lock,
    ):
        clear_voxbento_credentials(event)

    mock_revoke.assert_called_once()
    assert mock_revoke.call_args.args[0] == "https://voxbento.example.com/oauth/revoke"
    mock_disconnect_lock.assert_called_once_with(lock_key, timeout=22, blocking_timeout=32)
    grant.refresh_from_db()
    assert grant.is_disconnected is True

    connect_resp = organizer_client.get(
        reverse(
            "plugins:interpretation:oauth_connect",
            kwargs={"organizer": event.organizer.slug, "event": event.slug},
        )
    )
    state = parse_qs(urlparse(connect_resp["Location"]).query)["state"][0]
    token_response = requests.Response()
    token_response.status_code = 200
    token_response.headers["Content-Type"] = "application/json"
    token_response._content = json.dumps(
        {"access_token": "access-token", "refresh_token": "refresh-token", "event": event.slug}
    ).encode("utf-8")

    with (
        patch("interpretation.views_oauth.requests.post", return_value=token_response),
        patch("interpretation.views_oauth._get_cache_lock", return_value=nullcontext()) as mock_callback_lock,
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as mock_sync_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        cb_resp = organizer_client.get(
            reverse("plugins:interpretation:oauth_callback"), {"state": state, "code": "code"}
        )

    assert cb_resp.status_code == 200
    assert cb_resp.context["success"] is True
    mock_callback_lock.assert_called_once_with(lock_key, timeout=10, blocking_timeout=32)
    mock_sync_delay.assert_called_once_with(event.id)
    assert VoxbentoOAuthGrant.objects.filter(event=event).count() == 1
    grant.refresh_from_db()
    assert grant.is_disconnected is False
    assert grant.access_token == "access-token"
    assert grant.refresh_token == "refresh-token"
