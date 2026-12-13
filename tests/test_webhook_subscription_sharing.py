from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from django.urls import reverse
from django.utils import timezone
from eventyay.base.models import Event
from eventyay.base.settings import GlobalSettingsObject

from interpretation.backends.voxbento_api import subscribe_to_voxbento_webhooks
from interpretation.backends.voxbento_credentials import clear_voxbento_credentials
from interpretation.models import VoxbentoOAuthGrant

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
