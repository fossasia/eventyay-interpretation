# SPDX-FileCopyrightText: 2026-present FOSSASIA <https://fossasia.org>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import requests

from interpretation.backends import voxbento_api

WEBHOOKS_URL = "https://vox.example/api/v1/webhooks"
EXPECTED_HEADERS = {"Authorization": "Bearer tok"}
REQUIRED_EVENTS = list(voxbento_api.WEBHOOK_EVENT_TYPES)


def _make_event(subscription_id: str = "sub-1") -> SimpleNamespace:
    grant = MagicMock()
    grant.id = 1
    grant.webhook_scope_denied = False
    grant.webhook_subscription_id = subscription_id
    grant.webhook_subscription_failed = False
    return SimpleNamespace(id=42, slug="ev-42", voxbento_oauth_grant=grant)


def _make_response(payload):
    resp = MagicMock()
    resp.json.return_value = payload
    return resp


def test_verify_webhook_subscription_healthy_skips_resubscribe(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    get_mock = MagicMock(
        side_effect=[
            _make_response([{"id": "sub-1", "is_active": True, "event_types": REQUIRED_EVENTS}]),
            _make_response(REQUIRED_EVENTS),
        ]
    )
    monkeypatch.setattr(voxbento_api.requests, "get", get_mock)

    resub = MagicMock()
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is True
    assert get_mock.call_args_list[0].args == (WEBHOOKS_URL,)
    assert get_mock.call_args_list[0].kwargs == {"headers": EXPECTED_HEADERS, "timeout": 5.0}
    resub.assert_not_called()


def test_verify_webhook_subscription_resubscribes_when_inactive(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    get_mock = MagicMock(return_value=_make_response([{"id": "sub-1", "is_active": False}]))
    monkeypatch.setattr(voxbento_api.requests, "get", get_mock)

    def _replace(ev, force=False):
        ev.voxbento_oauth_grant.webhook_subscription_id = "sub-2"
        ev.voxbento_oauth_grant.webhook_subscription_failed = False

    resub = MagicMock(side_effect=_replace)
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is True
    get_mock.assert_called_once_with(WEBHOOKS_URL, headers=EXPECTED_HEADERS, timeout=5.0)
    resub.assert_called_once_with(event, force=True)
    assert event.voxbento_oauth_grant.webhook_subscription_id == "sub-2"


def test_verify_webhook_subscription_resubscribes_when_event_types_missing(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    get_mock = MagicMock(
        side_effect=[
            _make_response([{"id": "sub-1", "is_active": True, "event_types": REQUIRED_EVENTS[:1]}]),
            _make_response(REQUIRED_EVENTS),
        ]
    )
    monkeypatch.setattr(voxbento_api.requests, "get", get_mock)

    def _replace(ev, force=False):
        ev.voxbento_oauth_grant.webhook_subscription_id = "sub-2"
        ev.voxbento_oauth_grant.webhook_subscription_failed = False

    resub = MagicMock(side_effect=_replace)
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is True
    resub.assert_called_once_with(event, force=True)


def test_verify_webhook_subscription_noop_recovery_marks_failed(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    get_mock = MagicMock(return_value=_make_response([{"id": "sub-1", "is_active": False}]))
    monkeypatch.setattr(voxbento_api.requests, "get", get_mock)

    resub = MagicMock()
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is False
    resub.assert_called_once_with(event, force=True)
    assert event.voxbento_oauth_grant.webhook_subscription_failed is True
    event.voxbento_oauth_grant.save.assert_called_once_with(update_fields=["webhook_subscription_failed"])


def test_verify_webhook_subscription_marks_failed_on_error(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")
    monkeypatch.setattr(
        voxbento_api.requests,
        "get",
        MagicMock(side_effect=requests.RequestException("network down")),
    )

    assert voxbento_api.verify_webhook_subscription(event) is False
    assert event.voxbento_oauth_grant.webhook_subscription_failed is True
    event.voxbento_oauth_grant.save.assert_called_once_with(update_fields=["webhook_subscription_failed"])


def test_verify_webhook_subscription_marks_failed_when_base_url_missing(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: None)

    assert voxbento_api.verify_webhook_subscription(event) is False
    assert event.voxbento_oauth_grant.webhook_subscription_failed is True
    event.voxbento_oauth_grant.save.assert_called_once_with(update_fields=["webhook_subscription_failed"])


def test_verify_webhook_subscription_healthy_clears_failure_flag(monkeypatch):
    event = _make_event("sub-1")
    event.voxbento_oauth_grant.webhook_subscription_failed = True
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    get_mock = MagicMock(
        side_effect=[
            _make_response([{"id": "sub-1", "is_active": True, "event_types": REQUIRED_EVENTS}]),
            _make_response(REQUIRED_EVENTS),
        ]
    )
    monkeypatch.setattr(voxbento_api.requests, "get", get_mock)

    resub = MagicMock()
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is True
    resub.assert_not_called()
    assert event.voxbento_oauth_grant.webhook_subscription_failed is False
    event.voxbento_oauth_grant.save.assert_called_once_with(update_fields=["webhook_subscription_failed"])


def test_verify_webhook_subscription_marks_failed_when_events_lookup_errors(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    get_mock = MagicMock(
        side_effect=[
            _make_response([{"id": "sub-1", "is_active": True, "event_types": REQUIRED_EVENTS}]),
            requests.RequestException("events endpoint unavailable"),
        ]
    )
    monkeypatch.setattr(voxbento_api.requests, "get", get_mock)

    resub = MagicMock()
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is False
    resub.assert_not_called()
    assert event.voxbento_oauth_grant.webhook_subscription_failed is True
    event.voxbento_oauth_grant.save.assert_called_once_with(update_fields=["webhook_subscription_failed"])
