from unittest.mock import patch

import pytest


@pytest.fixture
def empty_event(event):
    return event


@pytest.mark.django_db
def test_voxbento_disconnect_concurrency(empty_event):
    import redis.exceptions

    from interpretation.backends.voxbento_credentials import VoxbentoError, clear_voxbento_credentials
    from interpretation.models import VoxbentoOAuthGrant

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
    from datetime import timedelta

    from django.utils import timezone

    from interpretation.backends.voxbento_oauth import VoxbentoReauthorizationRequired, get_valid_access_token
    from interpretation.models import VoxbentoOAuthGrant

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
    from datetime import timedelta

    from django.utils import timezone

    from interpretation.backends.voxbento_oauth import get_valid_access_token
    from interpretation.models import VoxbentoOAuthGrant

    gs = type("GS", (), {"settings": {"voxbento_client_id": "test", "voxbento_client_secret": "secret"}})()
    empty_event.settings.set("interpretation_voxbento_base_url", "https://voxbento.test")
    grant = VoxbentoOAuthGrant.objects.create(
        event=empty_event,
        access_token="old_access",
        refresh_token="old_refresh",
        expires_at=timezone.now() - timedelta(minutes=10),
    )

    seen = {}

    class MockResponse:
        status_code = 200
        ok = True

        def json(self):
            return {"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 3600}

    def fake_post(url, **kwargs):
        seen["post_timeout"] = kwargs.get("timeout")
        return MockResponse()

    from contextlib import contextmanager

    @contextmanager
    def fake_lock(lock_key, timeout=10, blocking_timeout=8):
        seen["lock_timeout"] = timeout
        seen["lock_blocking_timeout"] = blocking_timeout
        yield

    with (
        patch("eventyay.base.settings.GlobalSettingsObject", lambda: gs),
        patch("requests.post", fake_post),
        patch("interpretation.backends.voxbento_oauth._get_cache_lock", fake_lock),
    ):
        token = get_valid_access_token(grant.id)

    assert token == "new_access"
    assert seen["post_timeout"] == (5.0, 15.0)
    total_timeout = sum(seen["post_timeout"])
    assert seen["lock_timeout"] > total_timeout
    assert seen["lock_blocking_timeout"] > total_timeout
