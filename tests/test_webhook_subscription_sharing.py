from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from django.urls import reverse
from django.utils import timezone
from django_scopes import scope
from eventyay.base.models import Event
from eventyay.base.settings import GlobalSettingsObject

from interpretation.backends.voxbento_api import (
    WEBHOOK_EVENT_TYPES,
    get_webhook_target_url,
    subscribe_to_voxbento_webhooks,
)
from interpretation.backends.voxbento_credentials import clear_voxbento_credentials
from interpretation.models import VoxbentoOAuthGrant
from interpretation.tasks import check_voxbento_connection, sync_all_rooms_to_voxbento, sync_voxbento_connection

BASE_URL = "https://voxbento.test"


class FakeVoxbento:
    """Keeps one subscription per target URL, like VoxBento does."""

    def __init__(self):
        self.subscription_id = None
        self.next_id = 1
        self.calls = []

    def _response(self, status_code, body=b"{}"):
        response = requests.Response()
        response.status_code = status_code
        response._content = body
        return response

    def post(self, url, **kwargs):
        if url.endswith("/oauth/token"):
            return self._response(200, b'{"access_token": "new", "refresh_token": "new", "expires_in": 3600}')
        if not url.endswith("/api/v1/webhooks"):
            return self._response(200)
        self.calls.append("subscribe")
        if self.subscription_id is None:
            self.subscription_id = self.next_id
            self.next_id += 1
        body = f'{{"id": {self.subscription_id}, "secret_key": "whsec_{self.subscription_id}"}}'
        return self._response(200, body.encode())

    def delete(self, url, **kwargs):
        self.calls.append("delete")
        if url != f"{BASE_URL}/api/v1/webhooks/{self.subscription_id}":
            return self._response(404)
        self.subscription_id = None
        return self._response(204)


@pytest.fixture
def voxbento():
    fake = FakeVoxbento()
    with patch("requests.post", side_effect=fake.post), patch("requests.delete", side_effect=fake.delete):
        yield fake


def _connect(event):
    event.settings.set("interpretation_voxbento_base_url", BASE_URL)
    grant = VoxbentoOAuthGrant.objects.create(
        event=event,
        access_token="access",
        refresh_token="refresh",
        expires_at=timezone.now() + timedelta(hours=1),
        event_provisioned=True,
    )
    subscribe_to_voxbento_webhooks(event)
    grant.refresh_from_db()
    return grant


@pytest.fixture
def grant(event, voxbento):
    return _connect(event)


@pytest.fixture
def other_grant(event, grant, voxbento):
    other = Event.objects.create(
        organizer=event.organizer,
        name="Other Event",
        slug="otherevent",
        date_from=event.date_from,
        date_to=event.date_to,
        currency="USD",
        email="other@example.com",
    )
    return _connect(other)


@pytest.fixture
def reconnect(organizer_client, voxbento):
    """Connect an event again without disconnecting it first, as the "Please reconnect" banner asks."""

    def run(event, sync=True):
        settings = GlobalSettingsObject().settings
        settings.set("voxbento_client_id", "test-client")
        settings.set("voxbento_client_secret", "test-secret")
        settings.set("voxbento_base_url", BASE_URL)
        kwargs = {"organizer": event.organizer.slug, "event": event.slug}
        login = organizer_client.get(reverse("plugins:interpretation:oauth_connect", kwargs=kwargs))
        state = parse_qs(urlparse(login["Location"]).query)["state"][0]
        with (
            patch("interpretation.views_oauth._get_cache_lock", return_value=nullcontext()),
            patch(
                "interpretation.views_oauth.sync_voxbento_connection.delay",
                side_effect=lambda event_id: sync and subscribe_to_voxbento_webhooks(Event.objects.get(pk=event_id)),
            ),
            # Outside tests the view runs without a surrounding transaction, so callbacks run at once.
            patch("interpretation.views_oauth.transaction.on_commit", side_effect=lambda callback: callback()),
        ):
            response = organizer_client.get(
                reverse("plugins:interpretation:oauth_callback"), {"state": state, "code": "code"}
            )
        assert response.context["success"] is True

    return run


@pytest.mark.django_db
def test_disconnect_keeps_subscription_used_by_another_event(voxbento, grant, other_grant):
    assert grant.webhook_subscription_id == other_grant.webhook_subscription_id

    clear_voxbento_credentials(other_grant.event)

    assert voxbento.subscription_id == 1
    other_grant.refresh_from_db()
    assert other_grant.is_disconnected


@pytest.mark.django_db
def test_last_disconnect_deletes_the_subscription(voxbento, grant, other_grant):
    clear_voxbento_credentials(other_grant.event)
    clear_voxbento_credentials(grant.event)

    assert voxbento.subscription_id is None


@pytest.mark.django_db
def test_reconnect_keeps_subscription_used_by_another_event(voxbento, grant, other_grant, reconnect):
    reconnect(other_grant.event)

    assert voxbento.subscription_id == 1
    assert "delete" not in voxbento.calls


@pytest.mark.django_db
def test_reconnect_of_the_only_event_keeps_its_subscription(voxbento, grant, reconnect):
    reconnect(grant.event)

    grant.refresh_from_db()
    assert voxbento.subscription_id == 1
    assert grant.webhook_subscription_id == "1"
    assert grant.webhook_secret_key == "whsec_1"


@pytest.mark.django_db
def test_reconnect_keeps_the_secret_until_the_sync_runs(voxbento, grant, reconnect):
    reconnect(grant.event, sync=False)

    grant.refresh_from_db()
    assert grant.webhook_secret_key == "whsec_1"
    assert grant.webhook_subscription_id is None


@pytest.mark.django_db
def test_replacing_an_old_subscription_keeps_it_for_other_events(voxbento, grant, other_grant):
    # The target URL changed, so VoxBento answers with a new subscription.
    voxbento.subscription_id = 2

    subscribe_to_voxbento_webhooks(grant.event, force=True)

    grant.refresh_from_db()
    assert grant.webhook_subscription_id == "2"
    assert "delete" not in voxbento.calls


def _subscriptions(grant, **overrides):
    subscription = {
        "id": int(grant.webhook_subscription_id),
        "is_active": True,
        "target_url": get_webhook_target_url(),
        "event_types": WEBHOOK_EVENT_TYPES,
        "secret_key": None,  # The list endpoint never reveals the signing key.
        **overrides,
    }
    return [
        Mock(status_code=200, **{"json.return_value": [subscription]}),
        Mock(status_code=200, **{"json.return_value": WEBHOOK_EVENT_TYPES}),
    ]


@pytest.mark.django_db
def test_repair_checks_the_callback_address_without_deleting_an_unrelated_target(voxbento, grant):
    voxbento.subscription_id = 2
    with (
        patch("requests.get", side_effect=_subscriptions(grant, target_url="https://another.example.org/hooks/")),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as rooms,
    ):
        check_voxbento_connection.run(grant.event_id)
    grant.refresh_from_db()
    assert grant.webhook_subscription_id == "2"
    assert grant.webhook_secret_key == "whsec_2"
    assert voxbento.calls == ["subscribe", "subscribe"]
    rooms.assert_called_once_with(grant.event_id)


@pytest.mark.django_db
@pytest.mark.parametrize("periodic", [True, False])
def test_repair_recovers_a_missing_signing_key_even_when_subscription_is_active(voxbento, grant, periodic):
    grant.webhook_secret_key = ""
    grant.save(update_fields=["webhook_secret_key"])
    with (
        patch("requests.get", side_effect=_subscriptions(grant)),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay"),
    ):
        if periodic:
            check_voxbento_connection.run(grant.event_id)
        else:
            subscribe_to_voxbento_webhooks(grant.event)
    grant.refresh_from_db()
    assert grant.webhook_secret_key == "whsec_1"


@pytest.mark.django_db
def test_a_healthy_webhook_is_not_rewritten(voxbento, grant):
    with (
        patch("requests.get", side_effect=_subscriptions(grant)),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as rooms,
    ):
        check_voxbento_connection.run(grant.event_id)
    assert voxbento.calls == ["subscribe"]
    rooms.assert_called_once_with(grant.event_id)


@pytest.mark.django_db
def test_malformed_event_list_does_not_interrupt_reconciliation(voxbento, grant):
    replies = _subscriptions(grant)
    replies[1].json.return_value = None
    with (
        patch("requests.get", side_effect=replies),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as rooms,
    ):
        check_voxbento_connection.run(grant.event_id)
    rooms.assert_called_once_with(grant.event_id)
    grant.refresh_from_db()
    assert grant.webhook_subscription_failed
    assert voxbento.calls == ["subscribe"]


@pytest.mark.django_db
def test_webhook_outage_is_visible_and_room_reconciliation_still_runs(voxbento, grant):
    with (
        patch("requests.get", side_effect=requests.Timeout("outage")),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as rooms,
    ):
        check_voxbento_connection.run(grant.event_id)
        grant.refresh_from_db()
        assert grant.webhook_subscription_failed
        assert grant.webhook_secret_key == "whsec_1"
        rooms.assert_called_once_with(grant.event_id)
    with (
        patch("requests.get", side_effect=_subscriptions(grant)),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay"),
    ):
        check_voxbento_connection.run(grant.event_id)
    grant.refresh_from_db()
    assert not grant.webhook_subscription_failed


@pytest.mark.django_db
@pytest.mark.parametrize("body", [b'{"id":2}', b'{"id":2,"secret_key":"other","event_types":["room.created"]}'])
def test_incomplete_registration_keeps_the_existing_receiver_and_retries_later(voxbento, grant, body):
    with (
        patch("requests.get", side_effect=_subscriptions(grant, is_active=False)),
        patch("requests.post", return_value=voxbento._response(200, body)),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as rooms,
    ):
        check_voxbento_connection.run(grant.event_id)
    grant.refresh_from_db()
    assert grant.webhook_subscription_failed
    assert grant.webhook_subscription_id == "1" and grant.webhook_secret_key == "whsec_1"
    rooms.assert_called_once_with(grant.event_id)


@pytest.mark.django_db
def test_a_late_setup_cannot_reactivate_a_disconnected_grant(voxbento, grant):
    VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(is_disconnected=True)
    subscribe_to_voxbento_webhooks(grant.event, force=True)
    assert voxbento.calls == ["subscribe"]


@pytest.mark.django_db
def test_retry_for_a_failed_subscription_does_not_remove_another_target(voxbento, grant):
    voxbento.subscription_id = 2
    grant.webhook_subscription_failed = True
    grant.save(update_fields=["webhook_subscription_failed"])
    subscribe_to_voxbento_webhooks(grant.event)
    grant.refresh_from_db()
    assert grant.webhook_subscription_id == "2"
    assert voxbento.calls == ["subscribe", "subscribe"]


@pytest.mark.django_db
def test_failed_refresh_during_webhook_repair_keeps_the_reconnect_warning(voxbento, grant):
    grant.expires_at = timezone.now()
    grant.webhook_secret_key = ""
    grant.save(update_fields=["expires_at", "webhook_secret_key"])
    with (
        patch("requests.post", return_value=voxbento._response(400)),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as rooms,
    ):
        check_voxbento_connection.run(grant.event_id)
    grant.refresh_from_db()
    assert grant.needs_reauth and not grant.webhook_subscription_failed
    rooms.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("status_code", [302, 422])
def test_setup_rejection_is_reported_even_when_the_subscription_id_survived(voxbento, grant, status_code):
    grant.webhook_secret_key = ""
    grant.save(update_fields=["webhook_secret_key"])
    with (
        patch("interpretation.tasks.create_voxbento_event"),
        patch("requests.post", return_value=voxbento._response(status_code)),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay"),
    ):
        sync_voxbento_connection.run(grant.event_id)
    grant.refresh_from_db()
    assert grant.webhook_subscription_failed


@pytest.mark.django_db
@pytest.mark.parametrize("flag", ["is_disconnected", "needs_reauth"])
def test_queued_jobs_leave_a_stopped_connection_alone(grant, room, flag):
    with scope(event=grant.event):
        VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(**{flag: True})
    with (
        patch("interpretation.tasks.create_voxbento_event") as provision,
        patch("interpretation.tasks.sync_single_room_to_voxbento.delay") as sync,
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as queue,
    ):
        sync_voxbento_connection.run(grant.event_id)
        sync_all_rooms_to_voxbento.run(grant.event_id)
    provision.assert_not_called()
    sync.assert_not_called()
    queue.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("already_expired", [True, False])
def test_dashboard_retry_does_not_report_a_token_failure_as_a_webhook_failure(
    organizer_client, dashboard_url, voxbento, grant, already_expired
):
    settings = GlobalSettingsObject().settings
    settings.set("voxbento_client_id", "test-client")
    settings.set("voxbento_base_url", BASE_URL)
    grant.needs_reauth = already_expired
    grant.expires_at = timezone.now()
    grant.webhook_secret_key = ""
    grant.save(update_fields=["needs_reauth", "expires_at", "webhook_secret_key"])
    with (
        patch.object(check_voxbento_connection, "delay", check_voxbento_connection.run),
        patch("requests.post", return_value=voxbento._response(400)) as post,
    ):
        response = organizer_client.post(dashboard_url, {"action": "sync_all_rooms"})
    assert response.status_code == 302
    grant.refresh_from_db()
    assert grant.needs_reauth and not grant.webhook_subscription_failed
    if already_expired:
        post.assert_not_called()


@pytest.mark.django_db
def test_redirect_cannot_replace_the_working_webhook(voxbento, grant):
    with (
        patch("requests.get", side_effect=_subscriptions(grant, event_types=[])),
        patch("requests.post", return_value=voxbento._response(302, b'{"id":4,"secret_key":"other"}')),
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay"),
    ):
        check_voxbento_connection.run(grant.event_id)
    grant.refresh_from_db()
    assert grant.webhook_subscription_failed and grant.webhook_subscription_id == "1"
