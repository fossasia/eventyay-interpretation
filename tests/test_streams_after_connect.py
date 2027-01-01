"""Connecting VoxBento makes its languages show in the video rooms without a second, hidden switch."""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import Mock, patch

import pytest

from interpretation.models import VoxbentoOAuthGrant
from interpretation.settings import (
    SETTING_USE_PLUGIN_STREAMS,
    use_plugin_language_streams,
    use_plugin_streams_after_connect,
)

from .test_oauth_event_binding import attempt, callback  # noqa: F401

pytestmark = pytest.mark.django_db

HIDDEN_NOTICE = b"video rooms still show the languages from their own room settings"


def test_connecting_shows_the_languages_in_the_video_rooms(organizer_client, event, attempt):  # noqa: F811
    voxbento_slug = organizer_client.session[f"voxbento_oauth_state:{attempt}"]["voxbento_event_slug"]
    token = Mock()
    token.json.return_value = {"access_token": "a", "refresh_token": "r", "event": voxbento_slug}
    with (
        patch("interpretation.views_oauth.requests.post", return_value=token),
        patch("interpretation.views_oauth._get_cache_lock", return_value=nullcontext()),
        patch("interpretation.views_oauth.sync_voxbento_connection.delay"),
    ):
        assert callback(organizer_client, attempt, code="code").context["success"] is True

    event.settings.flush()
    assert use_plugin_language_streams(event) is True


def test_an_organizers_choice_stays(event):
    event.settings.set(SETTING_USE_PLUGIN_STREAMS, False)
    use_plugin_streams_after_connect(event)
    assert use_plugin_language_streams(event) is False


def test_languages_from_the_room_settings_stay(event, room):
    room.module_config = [
        {"type": "livestream.youtube", "config": {"languageUrls": [{"language": "German", "youtube_id": "abc"}]}}
    ]
    room.save()
    use_plugin_streams_after_connect(event)
    assert use_plugin_language_streams(event) is False


def test_the_page_says_when_the_languages_are_hidden(organizer_client, event, dashboard_url):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="a")
    page = organizer_client.get(dashboard_url)
    assert HIDDEN_NOTICE in page.content

    form = page.context["event_settings_form"]
    organizer_client.post(
        dashboard_url,
        {
            form["interpretation_is_enabled"].html_name: "on",
            form["interpretation_use_plugin_streams"].html_name: "on",
            page.context["event_settings_save_key"]: "1",
        },
    )
    event.settings.flush()
    assert use_plugin_language_streams(event) is True
    assert HIDDEN_NOTICE not in organizer_client.get(dashboard_url).content
