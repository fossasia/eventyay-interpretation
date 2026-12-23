# SPDX-FileCopyrightText: 2026-present FOSSASIA <https://fossasia.org>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import requests

from interpretation.backends import voxbento_api


def _make_event(subscription_id: str = "sub-1") -> SimpleNamespace:
    grant = MagicMock()
    grant.id = 1
    grant.webhook_scope_denied = False
    grant.webhook_subscription_id = subscription_id
    grant.webhook_subscription_failed = False
    return SimpleNamespace(id=42, slug="ev-42", voxbento_oauth_grant=grant)


def test_verify_webhook_subscription_healthy_skips_resubscribe(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    resp = MagicMock()
    resp.json.return_value = [{"id": "sub-1", "is_active": True}]
    monkeypatch.setattr(voxbento_api.requests, "get", lambda *_a, **_kw: resp)

    resub = MagicMock()
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is True
    resub.assert_not_called()


def test_verify_webhook_subscription_resubscribes_when_inactive_or_missing(monkeypatch):
    event = _make_event("sub-1")
    monkeypatch.setattr(voxbento_api, "get_voxbento_base_url", lambda _e: "https://vox.example")
    monkeypatch.setattr(voxbento_api, "get_valid_access_token", lambda _id: "tok")

    resp = MagicMock()
    resp.json.return_value = [{"id": "sub-1", "is_active": False}]
    monkeypatch.setattr(voxbento_api.requests, "get", lambda *_a, **_kw: resp)

    resub = MagicMock()
    monkeypatch.setattr(voxbento_api, "subscribe_to_voxbento_webhooks", resub)

    assert voxbento_api.verify_webhook_subscription(event) is True
    resub.assert_called_once_with(event, force=True)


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
