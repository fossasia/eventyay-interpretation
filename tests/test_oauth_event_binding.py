"""OAuth callbacks bind both local identity and token exchange to the initiating event."""

from __future__ import annotations

import time
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import redis.exceptions
import requests
from django.urls import reverse
from eventyay.base.models import Event, Organizer
from eventyay.base.settings import GlobalSettingsObject

from interpretation.models import VoxbentoOAuthGrant

pytestmark = pytest.mark.django_db


@pytest.fixture
def attempt(organizer_client, event):
    settings = GlobalSettingsObject().settings
    settings.set("voxbento_client_id", "test-client")
    settings.set("voxbento_client_secret", "test-secret")
    settings.set("voxbento_base_url", "https://voxbento.example.com")
    response = organizer_client.get(
        reverse(
            "plugins:interpretation:oauth_connect",
            kwargs={"organizer": event.organizer.slug, "event": event.slug},
        )
    )
    assert response.status_code == 302
    state = parse_qs(urlparse(response["Location"]).query)["state"][0]
    assert organizer_client.session[f"voxbento_oauth_state:{state}"]["event_id"] == event.pk
    return state


def callback(client, state, **params):
    return client.get(reverse("plugins:interpretation:oauth_callback"), {"state": state, **params})


def test_duplicate_slugs_resolve_session_event(organizer_client, event, attempt, django_capture_on_commit_callbacks):
    voxbento_slug = organizer_client.session[f"voxbento_oauth_state:{attempt}"]["voxbento_event_slug"]
    other = Event.objects.create(
        organizer=Organizer.objects.create(name="Other", slug="other"),
        slug=event.slug,
        name="Same slug, different organizer",
        date_from=event.date_from,
        currency="USD",
    )
    token_response = Mock()
    token_response.json.return_value = {
        "access_token": "access-token",
        "refresh_token": "refresh-token",
        "event": voxbento_slug,
    }
    with (
        patch("interpretation.views_oauth.requests.post", return_value=token_response) as exchange,
        patch("interpretation.views_oauth._get_cache_lock", return_value=nullcontext()),
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as sync,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = callback(organizer_client, attempt, code="code")
    assert response.status_code == 200
    assert response.context["success"] is True
    assert exchange.call_args.kwargs["data"]["event"] == voxbento_slug
    assert voxbento_slug != event.slug
    grant = VoxbentoOAuthGrant.objects.get(event=event)
    assert grant.access_token == "access-token"
    assert grant.voxbento_event_slug == voxbento_slug
    assert not VoxbentoOAuthGrant.objects.filter(event=other).exists()
    sync.assert_called_once_with(event.pk)
    with patch("interpretation.views_oauth.requests.post") as exchange:
        assert callback(organizer_client, attempt, code="code").context["success"] is False
    exchange.assert_not_called()


def test_wrong_event_code_rejection_preserves_existing_grant(organizer_client, event, attempt):
    grant = VoxbentoOAuthGrant.objects.create(
        event=event,
        access_token="existing-token",
        voxbento_event_slug=organizer_client.session[f"voxbento_oauth_state:{attempt}"]["voxbento_event_slug"],
    )

    def exchange(url, *, data, timeout, allow_redirects):
        # Model VoxBento's rejection of a code issued for another event.
        assert allow_redirects is False
        assert data["event"] == organizer_client.session[f"voxbento_oauth_state:{attempt}"]["voxbento_event_slug"]
        response = Mock()
        response.raise_for_status.side_effect = requests.HTTPError("Code was issued for another event")
        return response

    with (
        patch("interpretation.views_oauth.requests.post", side_effect=exchange) as post,
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as sync,
    ):
        response = callback(organizer_client, attempt, code="other-event-code")
    assert response.context["success"] is False
    post.assert_called_once()
    grant.refresh_from_db()
    assert grant.access_token == "existing-token"
    sync.assert_not_called()


def test_stale_oauth_attempt_cannot_replace_established_slug(organizer_client, event, attempt):
    grant = VoxbentoOAuthGrant.objects.create(
        event=event,
        access_token="existing-token",
        voxbento_event_slug="established-voxbento-slug",
    )

    with patch("interpretation.views_oauth.requests.post") as exchange:
        response = callback(organizer_client, attempt, code="stale-code")

    assert response.context["success"] is False
    assert "established after this authorization started" in response.context["error_message"]
    exchange.assert_not_called()
    grant.refresh_from_db()
    assert grant.access_token == "existing-token"
    assert grant.voxbento_event_slug == "established-voxbento-slug"


def test_concurrent_oauth_callback_cannot_replace_established_slug(organizer_client, event, attempt):
    token_response = Mock()
    token_response.json.return_value = {"access_token": "stale-access-token"}

    def exchange(url, **kwargs):
        if url.endswith("/oauth/revoke"):
            return Mock()
        VoxbentoOAuthGrant.objects.create(
            event=event,
            access_token="established-access-token",
            voxbento_event_slug="established-voxbento-slug",
        )
        return token_response

    with (
        patch("interpretation.views_oauth.requests.post", side_effect=exchange) as post,
        patch("interpretation.views_oauth._get_cache_lock", return_value=nullcontext()),
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as sync,
    ):
        response = callback(organizer_client, attempt, code="concurrent-code")

    assert response.context["success"] is False
    grant = VoxbentoOAuthGrant.objects.get(event=event)
    assert grant.access_token == "established-access-token"
    assert grant.voxbento_event_slug == "established-voxbento-slug"
    assert post.call_args_list[-1].args[0].endswith("/oauth/revoke")
    assert post.call_args_list[-1].kwargs["data"]["token"] == "stale-access-token"
    sync.assert_not_called()


def test_saved_grant_is_synchronized_if_cache_lock_expires(
    organizer_client, event, attempt, django_capture_on_commit_callbacks
):
    token_response = Mock()
    token_response.json.return_value = {"access_token": "access-token", "refresh_token": "refresh-token"}

    @contextmanager
    def expired_lock():
        yield
        raise redis.exceptions.LockError("lock expired")

    with (
        patch("interpretation.views_oauth.requests.post", return_value=token_response),
        patch("interpretation.views_oauth._get_cache_lock", return_value=expired_lock()),
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as sync,
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = callback(organizer_client, attempt, code="code")

    assert response.context["success"] is True
    assert VoxbentoOAuthGrant.objects.get(event=event).access_token == "access-token"
    sync.assert_called_once_with(event.pk)


def test_unpersisted_oauth_token_is_revoked_when_lock_cannot_be_acquired(organizer_client, event, attempt):
    token_response = Mock()
    token_response.json.return_value = {"access_token": "unpersisted-token"}

    @contextmanager
    def unavailable_lock():
        raise redis.exceptions.LockError("lock unavailable")
        yield

    with (
        patch("interpretation.views_oauth.requests.post", side_effect=[token_response, Mock()]) as post,
        patch("interpretation.views_oauth._get_cache_lock", return_value=unavailable_lock()),
    ):
        response = callback(organizer_client, attempt, code="code")

    assert response.context["success"] is False
    assert not VoxbentoOAuthGrant.objects.filter(event=event).exists()
    assert post.call_count == 2
    assert post.call_args_list[-1].args[0].endswith("/oauth/revoke")
    assert post.call_args_list[-1].kwargs["data"]["token"] == "unpersisted-token"


def test_legacy_grant_keeps_event_slug_on_reconnect(organizer_client, event, django_capture_on_commit_callbacks):
    settings = GlobalSettingsObject().settings
    settings.set("voxbento_client_id", "test-client")
    settings.set("voxbento_client_secret", "test-secret")
    settings.set("voxbento_base_url", "https://voxbento.example.com")
    grant = VoxbentoOAuthGrant.objects.create(event=event, access_token="old-access-token")
    response = organizer_client.get(
        reverse(
            "plugins:interpretation:oauth_connect",
            kwargs={"organizer": event.organizer.slug, "event": event.slug},
        )
    )
    state = parse_qs(urlparse(response["Location"]).query)["state"][0]
    attempt = organizer_client.session[f"voxbento_oauth_state:{state}"]
    assert attempt["voxbento_event_slug"] == event.slug

    token_response = Mock()
    token_response.json.return_value = {"access_token": "new-access-token", "refresh_token": "new-refresh-token"}
    with (
        patch("interpretation.views_oauth.requests.post", return_value=token_response) as exchange,
        patch("interpretation.views_oauth._get_cache_lock", return_value=nullcontext()),
        patch("interpretation.views_oauth.sync_voxbento_connection.delay"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = callback(organizer_client, state, code="code")

    assert response.context["success"] is True
    assert exchange.call_args_list[0].kwargs["data"]["event"] == event.slug
    grant.refresh_from_db()
    assert grant.voxbento_event_slug == event.slug


@pytest.mark.parametrize("invalid", ["expired", "legacy", "mismatch", "unknown", "permission"])
def test_invalid_attempt_never_exchanges_code(organizer_client, event, team, attempt, invalid):
    session = organizer_client.session
    key = f"voxbento_oauth_state:{attempt}"
    data = session[key]
    if invalid == "expired":
        data["timestamp"] = time.time() - 601
    elif invalid == "legacy":
        data.pop("event_id")
    elif invalid == "mismatch":
        data["state"] = "different-state"
    elif invalid == "unknown":
        attempt += "unknown"
    else:
        team.can_change_event_settings = False
        team.save()
    session[key] = data
    session.save()
    with patch("interpretation.views_oauth.requests.post") as exchange:
        response = callback(organizer_client, attempt, code="code")
    assert response.context["success"] is False
    exchange.assert_not_called()
    assert not VoxbentoOAuthGrant.objects.filter(event=event).exists()


def test_denial_consumes_validated_attempt(organizer_client, attempt):
    response = callback(organizer_client, attempt, error="access_denied")
    assert response.context["success"] is False
    assert "cancelled" in response.context["error_message"]
    assert b"Connection cancelled" in response.content
    assert b"Connection Failed" not in response.content
    assert f"voxbento_oauth_state:{attempt}" not in organizer_client.session


def test_connect_requests_all_permissions_at_the_configured_origin(organizer_client, event):
    settings = GlobalSettingsObject().settings
    settings.set("voxbento_client_id", "test-client")
    settings.set("voxbento_client_secret", "test-secret")
    settings.set("voxbento_base_url", "https://voxbento.example.com/")
    response = organizer_client.get(
        reverse("plugins:interpretation:oauth_connect", kwargs={"organizer": event.organizer.slug, "event": event.slug})
    )
    url = urlparse(response["Location"])
    assert (url.scheme, url.netloc) == ("https", "voxbento.example.com")
    assert url.path == "/oauth/authorize"
    query = parse_qs(url.query)
    assert query["require_all_scopes"] == ["true"]
    assert set(query["scope"][0].split()) == {
        "events:read",
        "events:write",
        "rooms:write",
        "booths:read",
        "booths:write",
        "sessions:manage",
        "webhooks:manage",
        "listeners:provision",
    }


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"scope": "booths:read listeners:provision sessions:manage"}, "Event owner"),
        ({"scope": ""}, "Event owner"),
        ({"scope": None}, "Event owner"),
        ({"event": "another-event"}, "different event"),
        ({"refresh_token": ""}, "invalid"),
        ({"access_token": None}, "invalid"),
        ({"expires_in": 0}, "invalid"),
    ],
)
def test_incomplete_exchange_preserves_working_setup(
    organizer_client, event, attempt, change, message, django_capture_on_commit_callbacks
):
    voxbento_slug = organizer_client.session[f"voxbento_oauth_state:{attempt}"]["voxbento_event_slug"]
    grant = VoxbentoOAuthGrant.objects.create(
        event=event,
        voxbento_event_slug=voxbento_slug,
        access_token="working",
        refresh_token="previous",
        event_provisioned=True,
        webhook_subscription_id="51",
        webhook_secret_key="signing-key",
    )
    response = Mock()
    response.json.return_value = {
        "event": voxbento_slug,
        "access_token": "unused",
        "refresh_token": "new",
        **change,
    }
    with (
        patch("interpretation.views_oauth.requests.post", return_value=response) as post,
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as sync,
        django_capture_on_commit_callbacks(execute=True),
    ):
        popup = callback(organizer_client, attempt, code="code")
    assert not popup.context["success"]
    assert message in str(popup.context["error_message"])
    assert "unused" not in popup.content.decode()
    grant.refresh_from_db()
    assert (grant.access_token, grant.refresh_token, grant.webhook_subscription_id) == ("working", "previous", "51")
    assert grant.event_provisioned and grant.webhook_secret_key == "signing-key"
    sync.assert_not_called()
    if change.get("access_token", "unused"):
        assert post.call_args.args[0].endswith("/oauth/revoke")
        assert post.call_args.kwargs["data"]["token"] == "unused"


@pytest.mark.parametrize("release_fails", [False, True])
def test_reconnect_retires_only_the_replaced_grant_after_save(
    organizer_client, event, attempt, django_capture_on_commit_callbacks, release_fails
):
    @contextmanager
    def lock():
        yield
        if release_fails:
            raise redis.exceptions.LockNotOwnedError("Lease expired after save")

    voxbento_slug = organizer_client.session[f"voxbento_oauth_state:{attempt}"]["voxbento_event_slug"]
    grant = VoxbentoOAuthGrant.objects.create(
        event=event,
        voxbento_event_slug=voxbento_slug,
        access_token="working",
        refresh_token="previous",
        event_provisioned=True,
        webhook_subscription_id="51",
        webhook_secret_key="signing-key",
        room_sync_failed=True,
        event_provisioning_failed=True,
        webhook_scope_denied=True,
        webhook_subscription_failed=True,
    )
    response = Mock()
    response.json.return_value = {"event": voxbento_slug, "access_token": "replacement", "refresh_token": "renew"}
    with (
        patch("interpretation.views_oauth._get_cache_lock", return_value=lock()),
        patch("interpretation.views_oauth.requests.post", side_effect=[response, requests.Timeout()]) as post,
        patch("interpretation.views_oauth.sync_voxbento_connection.delay") as sync,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            popup = callback(organizer_client, attempt, code="code")
            assert post.call_count == 1
        assert post.call_args.args[0].endswith("/oauth/revoke")
        assert post.call_args.kwargs["data"]["token"] == "working"
    assert popup.context["success"]
    grant.refresh_from_db()
    assert grant.access_token == "replacement"
    assert not grant.event_provisioned and not grant.event_provisioning_failed
    assert not grant.webhook_scope_denied and not grant.webhook_subscription_failed and not grant.room_sync_failed
    assert grant.webhook_secret_key == "signing-key"
    sync.assert_called_once_with(event.pk)


def test_broker_failure_reports_pending_setup_not_failed_authorization(organizer_client, event, attempt):
    def refresh_and_fail(event_id):
        VoxbentoOAuthGrant.objects.filter(event_id=event_id).update(access_token="rotated")
        raise ConnectionError("private")

    response = Mock()
    response.json.return_value = {"access_token": "replacement", "refresh_token": "renew"}
    with (
        patch("interpretation.views_oauth.requests.post", return_value=response),
        patch("interpretation.views_oauth.transaction.on_commit", side_effect=lambda callback: callback()),
        patch("interpretation.views_oauth.sync_voxbento_connection.delay", side_effect=refresh_and_fail),
    ):
        popup = callback(organizer_client, attempt, code="code")
    assert popup.context["success"]
    assert b"private" not in popup.content
    assert VoxbentoOAuthGrant.objects.get(event=event).event_provisioning_failed


def test_provider_change_requires_fresh_authorization(organizer_client, attempt):
    GlobalSettingsObject().settings.set("voxbento_base_url", "https://other.example.com")
    with patch("interpretation.views_oauth.requests.post") as post:
        popup = callback(organizer_client, attempt, code="code")
    assert not popup.context["success"]
    assert "configuration changed" in str(popup.context["error_message"])
    post.assert_not_called()
