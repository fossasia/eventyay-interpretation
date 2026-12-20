from __future__ import annotations

import importlib
from unittest.mock import Mock, patch

import pytest
import requests
from django.apps import apps

from interpretation.backends.voxbento_api import (
    create_voxbento_event,
    generate_voxbento_event_slug,
    get_voxbento_event_slug,
)
from interpretation.models import VoxbentoOAuthGrant

pytestmark = pytest.mark.django_db


def test_new_event_slugs_are_unique_per_connection():
    assert generate_voxbento_event_slug() != generate_voxbento_event_slug()


def test_legacy_grant_uses_its_event_slug(event):
    grant = VoxbentoOAuthGrant.objects.create(event=event)

    assert get_voxbento_event_slug(event) == event.slug

    grant.voxbento_event_slug = "persisted-voxbento-slug"
    grant.save(update_fields=["voxbento_event_slug"])

    assert get_voxbento_event_slug(event) == "persisted-voxbento-slug"
    event.slug = "renamed-event"
    assert get_voxbento_event_slug(event) == "persisted-voxbento-slug"


def test_migration_persists_legacy_event_slug(event):
    grant = VoxbentoOAuthGrant.objects.create(event=event)
    migration = importlib.import_module("interpretation.migrations.0019_voxbentooauthgrant_voxbento_event_slug")

    migration.populate_legacy_voxbento_slugs(apps, schema_editor=None)

    grant.refresh_from_db()
    assert grant.voxbento_event_slug == event.slug


def test_event_slug_conflict_is_not_treated_as_success(event):
    grant = VoxbentoOAuthGrant.objects.create(
        event=event,
        access_token="access-token",
        voxbento_event_slug="eventyay-conflicting-slug",
    )
    response = Mock(status_code=409)
    response.raise_for_status.side_effect = requests.HTTPError("Slug conflict")

    with (
        patch(
            "interpretation.backends.voxbento_api.get_voxbento_base_url", return_value="https://voxbento.example.com"
        ),
        patch("interpretation.backends.voxbento_api.get_valid_access_token", return_value="access-token"),
        patch("interpretation.backends.voxbento_api.requests.post", return_value=response),
        pytest.raises(requests.HTTPError, match="Slug conflict"),
    ):
        create_voxbento_event(event)

    grant.refresh_from_db()
    assert not grant.event_provisioned
    assert grant.event_provisioning_failed
