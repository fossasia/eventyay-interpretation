"""Attendee language stream list (YouTube ID or WHEP URL per language).

Mirrors eventyay/webapp/video/src/lib/validators.js and the legacy
``languageUrls`` room-module shape so MediaSource playback keeps working.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from .backends.voxbento_api import get_voxbento_event_slug

ORIGINAL_LANGUAGE = "Original"
MAX_LANGUAGE_STREAMS = 20

_YOUTUBE_ID_RE = re.compile(r"[0-9A-Za-z_-]{11}")
_YOUTUBE_PATH_ID_RE = re.compile(r"/(?:embed|shorts|live|v)/([0-9A-Za-z_-]{11})(?:/|$)")
_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "gaming.youtube.com",
        "youtube-nocookie.com",
        "youtu.be",
    }
)
# Longer values are not parsed as YouTube URLs; this bounds the work per stored source.
MAX_YOUTUBE_URL_LENGTH = 2048


def _first_query_value(query: str, name: str) -> str:
    """Return the first value of ``name`` in a query string without parsing every field."""
    prefix = f"{name}="
    for field in query.split("&"):
        if field.startswith(prefix):
            return field[len(prefix) :]
    return ""


def normalize_youtube_video_id(value: str) -> str | None:
    """Return the video ID from a bare ID or an http(s) YouTube URL, else ``None``.

    Only YouTube hosts are searched, so a WHEP or HLS URL such as
    ``https://cdn.example.org/live/mainstage01/index.m3u8`` is not mistaken for a video ID.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    if _YOUTUBE_ID_RE.fullmatch(raw):
        return raw
    if len(raw) > MAX_YOUTUBE_URL_LENGTH:
        return None
    if raw.startswith("//"):
        raw = f"https:{raw}"
    elif "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = host.removeprefix("www.")
    if host not in _YOUTUBE_HOSTS:
        return None
    if host == "youtu.be":
        first_segment = parsed.path.strip("/").split("/")[0]
        return first_segment if _YOUTUBE_ID_RE.fullmatch(first_segment) else None
    # An embed/shorts/live/v path names the video; a stray ``v`` query parameter does not override it.
    match = _YOUTUBE_PATH_ID_RE.match(parsed.path)
    if match:
        return match.group(1)
    video_id = _first_query_value(parsed.query, "v")
    return video_id if _YOUTUBE_ID_RE.fullmatch(video_id) else None


def normalize_audio_source(audio_source: str) -> str | None:
    """Return YouTube id or absolute URL (WHEP/HLS/etc.), like video validators."""
    if not audio_source:
        return None
    youtube_id = normalize_youtube_video_id(audio_source)
    if youtube_id:
        return youtube_id
    try:
        parsed = urlparse(audio_source.strip())
    except ValueError:
        return None
    if parsed.scheme in {"http", "https", "wss", "ws"} and parsed.netloc:
        return audio_source.strip()
    return None


def is_whep_or_url_source(audio_source: str) -> bool:
    normalized = normalize_audio_source(audio_source)
    if not normalized:
        return False
    return normalize_youtube_video_id(normalized) is None


def is_usable_stream_entry(entry: dict | None, allow_blank: bool = False) -> bool:
    if not entry or not (entry.get("language") or "").strip():
        return False
    language = entry["language"].strip()
    if language == ORIGINAL_LANGUAGE:
        return True
    source = entry.get("youtube_id") or entry.get("audio_source") or ""
    if allow_blank and not source:
        return True
    return bool(normalize_audio_source(source))


def normalize_stream_entry(entry: dict) -> dict:
    language = (entry.get("language") or "").strip()
    raw_source = (entry.get("youtube_id") or entry.get("audio_source") or "").strip()
    normalized_source = normalize_audio_source(raw_source) or ""
    return {
        "language": language,
        "youtube_id": normalized_source,
        "use_video": bool(entry.get("use_video")),
    }


def validate_language_streams(streams) -> list[dict]:
    if streams in (None, ""):
        return []
    if not isinstance(streams, list):
        raise ValidationError(_("Language streams must be a list."))

    cleaned: list[dict] = []
    seen_languages: set[str] = set()
    for raw in streams:
        if not isinstance(raw, dict):
            raise ValidationError(_("Each language stream must be an object."))
        entry = normalize_stream_entry(raw)
        language = entry["language"]
        if not language:
            continue
        if language == ORIGINAL_LANGUAGE:
            raise ValidationError(_("Do not store Original in language streams."))
        if language in seen_languages:
            raise ValidationError(_("Duplicate language: %(language)s") % {"language": language})
        if not entry["youtube_id"]:
            # Allow blank youtube_id so VoxBento can auto-populate it
            pass
        seen_languages.add(language)
        cleaned.append(entry)

    if len(cleaned) > MAX_LANGUAGE_STREAMS:
        raise ValidationError(_("At most %(max)s language streams are allowed.") % {"max": MAX_LANGUAGE_STREAMS})
    return cleaned


def attendee_language_streams(stored_streams: list | None, event=None, room=None) -> list[dict]:
    """Dropdown payload for the video room, always including Original."""
    allow_blank = False
    base_url = None
    grant = None
    has_active_grant = False
    if event and room:
        from .backends.voxbento_credentials import VoxbentoError, get_voxbento_base_url

        try:
            base_url = get_voxbento_base_url(event)
        except (VoxbentoError, ValueError):
            base_url = None

        grant = getattr(event, "voxbento_oauth_grant", None)
        has_active_grant = (
            grant and not getattr(grant, "is_disconnected", False) and bool(getattr(grant, "access_token", ""))
        )
        if base_url and has_active_grant:
            allow_blank = True

    streams = []
    for entry in stored_streams or []:
        if not is_usable_stream_entry(entry, allow_blank=allow_blank):
            continue
        source = entry.get("youtube_id") or entry.get("audio_source") or ""
        if not has_active_grant and base_url and source.startswith(base_url):
            continue
        streams.append(entry)
    normalized = [normalize_stream_entry(entry) for entry in streams]
    if not any(entry["language"] == ORIGINAL_LANGUAGE for entry in normalized):
        normalized.insert(
            0,
            {
                "language": ORIGINAL_LANGUAGE,
                "youtube_id": "",
                "use_video": False,
            },
        )

    # Inject VoxBento WebSockets if event and room are provided
    if event and room:
        from .language_map import language_code_for_name

        has_active_grant = (
            grant and not getattr(grant, "is_disconnected", False) and bool(getattr(grant, "access_token", ""))
        )
        if base_url and has_active_grant:
            parsed = urlparse(base_url)
            scheme = "wss" if parsed.scheme == "https" else "ws"
            ws_base = f"{scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"

            # Use the VoxBento room ID if we have it saved, otherwise fallback to Eventyay's room ID
            v_room_id = str(room.id)
            if hasattr(room, "interpretation") and room.interpretation:
                interp = room.interpretation
                if interp.backend_config and interp.backend_config.get("voxbento_room_id"):
                    v_room_id = str(interp.backend_config["voxbento_room_id"])
                elif interp.backend_session_id and interp.backend_session_id.isdigit():
                    v_room_id = interp.backend_session_id

            voxbento_event_slug = get_voxbento_event_slug(event)

            for entry in normalized:
                if entry["language"] == ORIGINAL_LANGUAGE:
                    booth_id = f"{voxbento_event_slug}-{v_room_id}-floor"
                    entry["caption_ws_url"] = f"{ws_base}/ws/captions/{booth_id}"
                else:
                    lang_code = language_code_for_name(entry["language"])
                    if lang_code:
                        entry["language_code"] = lang_code
                        booth_id = f"{voxbento_event_slug}-{v_room_id}-{lang_code}"
                        entry["caption_ws_url"] = f"{ws_base}/ws/captions/{booth_id}"

    return normalized
