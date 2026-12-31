from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from celery.exceptions import Retry
from django.utils import timezone

from interpretation.models import VoxbentoOAuthGrant
from interpretation.tasks import sync_voxbento_connection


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
def connect(grant):
    """Run the connection task against a VoxBento that answers with the given status codes."""

    def run(event_status=201, webhook_response=None, **task_kwargs):
        def post(url, **kwargs):
            return webhook_response if url.endswith("/api/v1/webhooks") else _response(event_status)

        with (
            patch("interpretation.backends.voxbento_api.get_voxbento_base_url", return_value="https://voxbento.test"),
            patch("interpretation.backends.voxbento_api.requests.post", side_effect=post),
            # On a 400 the plugin asks older servers which events they support, then tries once more.
            patch(
                "interpretation.backends.voxbento_api.requests.get", return_value=_response(200, b'["room.created"]')
            ),
            patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as sync_rooms,
            patch.object(sync_voxbento_connection, "retry", side_effect=Retry()) as retry,
        ):
            try:
                sync_voxbento_connection(grant.event_id, **task_kwargs)
            except (Retry, requests.HTTPError):
                pass
        grant.refresh_from_db()
        return sync_rooms, retry

    return run


@pytest.mark.django_db
def test_rooms_sync_when_webhook_subscription_succeeds(connect, grant):
    sync_rooms, _ = connect(webhook_response=_response(201, b'{"id": "7", "secret_key": "whsec_test"}'))

    sync_rooms.assert_called_once_with(grant.event_id)
    assert str(grant.webhook_subscription_id) == "7"
    assert grant.webhook_subscription_failed is False


@pytest.mark.django_db
@pytest.mark.parametrize("status_code", [400, 409])
def test_rooms_sync_when_webhook_subscription_is_rejected(connect, grant, status_code):
    sync_rooms, _ = connect(webhook_response=_response(status_code))

    sync_rooms.assert_called_once_with(grant.event_id)
    assert grant.webhook_subscription_failed is True


@pytest.mark.django_db
@pytest.mark.parametrize("status_code", [429, 503])
def test_rooms_do_not_wait_for_webhook_retries(connect, grant, status_code):
    sync_rooms, _ = connect(webhook_response=_response(status_code))

    sync_rooms.assert_called_once_with(grant.event_id)


@pytest.mark.django_db
def test_rooms_are_queued_once_across_webhook_retries(connect):
    _, retry = connect(webhook_response=_response(503))
    retry_kwargs = retry.call_args.kwargs["kwargs"]

    sync_rooms, _ = connect(webhook_response=_response(503), **retry_kwargs)

    sync_rooms.assert_not_called()


@pytest.mark.django_db
def test_rooms_are_queued_when_event_provisioning_succeeds_on_retry(connect, grant):
    _, retry = connect(event_status=503)
    retry_kwargs = retry.call_args.kwargs["kwargs"]

    sync_rooms, _ = connect(webhook_response=_response(400), **retry_kwargs)

    sync_rooms.assert_called_once_with(grant.event_id)


@pytest.mark.django_db
def test_rooms_sync_when_scope_is_denied_after_an_earlier_webhook_failure(connect, grant):
    VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(webhook_subscription_failed=True)

    sync_rooms, _ = connect(webhook_response=_response(403))

    sync_rooms.assert_called_once_with(grant.event_id)
    assert grant.webhook_scope_denied is True


@pytest.mark.django_db
@pytest.mark.parametrize("status_code", [422, 503])
def test_rooms_do_not_sync_when_event_provisioning_fails(connect, grant, status_code):
    sync_rooms, _ = connect(event_status=status_code)

    sync_rooms.assert_not_called()
    assert grant.event_provisioned is False
