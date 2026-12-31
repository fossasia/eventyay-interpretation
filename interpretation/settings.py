"""Event-level interpretation settings."""

from __future__ import annotations

from eventyay.base.models import Event

SETTING_IS_ENABLED = "interpretation_is_enabled"
SETTING_USE_PLUGIN_STREAMS = "interpretation_use_plugin_streams"


def is_interpretation_enabled(event: Event) -> bool:
    return event.settings.get(SETTING_IS_ENABLED, default=True, as_type=bool)


def use_plugin_language_streams(event: Event) -> bool:
    if not is_interpretation_enabled(event):
        return False
    return event.settings.get(SETTING_USE_PLUGIN_STREAMS, default=False, as_type=bool)


def rooms_have_own_language_streams(event: Event) -> bool:
    """Whether a room still lists its languages in the video room settings (``languageUrls``)."""
    return any(
        isinstance(module, dict) and (module.get("config") or {}).get("languageUrls")
        for room in event.rooms.filter(deleted=False)
        for module in room.module_config or []
    )


def use_plugin_streams_after_connect(event: Event) -> None:
    """Show the interpretation languages in the video rooms once VoxBento is connected.

    An organizer's own choice stays, and so do rooms that list their languages in the video room settings,
    because attendees would lose those.
    """
    if SETTING_USE_PLUGIN_STREAMS in event.settings._cache() or rooms_have_own_language_streams(event):
        return
    event.settings.set(SETTING_USE_PLUGIN_STREAMS, True)
