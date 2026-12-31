"""Keep a room the same in eventyay and VoxBento, whichever side it was changed on.

Both sides can rename a room, add or remove languages and change the caption settings. After each sync the
values that both sides agree on are saved in ``RoomInterpretation.voxbento_state``. The next sync compares
both sides with them to see who changed what, takes the change over on the other side and sends only the
fields that differ. Whether the room is live is only read from VoxBento. Nothing depends on the order or the
number of syncs: a webhook that arrives twice, late or as the echo of our own request finds nothing left to do.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import requests
from django.db import transaction
from django.db.models import Max
from eventyay.base.models import Event, Room
from i18nfield.strings import LazyI18nString

from .backends import voxbento_api
from .backends.voxbento_api import (
    VoxbentoEventGone,
    VoxbentoRoomReadUnsupported,
    get_voxbento_room,
    get_voxbento_room_langs,
    sync_voxbento_room,
)
from .backends.voxbento_credentials import VoxbentoError, get_voxbento_base_url
from .backends.voxbento_oauth import VoxbentoReauthorizationRequired
from .language_map import language_code_for_name, language_name_for_code
from .models import RoomInterpretation, VoxbentoOAuthGrant
from .settings import use_plugin_language_streams

logger = logging.getLogger(__name__)

# VoxBento checks these together, so they are compared, taken over and sent together.
SETTING_GROUPS = (
    ("enable_transcription", "transcription_provider", "transcription_model"),
    ("source_language",),
    ("enable_translation", "translation_provider", "translation_model"),
)
MAX_NAME_LENGTH = 200
# How often to start over when someone saves the room while VoxBento answers.
MAX_TRIES = 3

_paused: ContextVar[bool] = ContextVar("voxbento_sync_paused", default=False)


class ActiveSessionConflict(Exception):
    """VoxBento refused to remove a language because its booth is live."""


@contextmanager
def paused_sync() -> Iterator[None]:
    """Save a room without sending it to VoxBento, because the change came from there."""
    token = _paused.set(True)
    try:
        yield
    finally:
        _paused.reset(token)


def is_sync_paused() -> bool:
    return _paused.get()


def room_name(event: Event, room: Room) -> str:
    """The room's name in the event's main language, not in the language of whoever saves it."""
    name = room.name
    text = name.localize(event.settings.locale) if isinstance(name, LazyI18nString) else str(name or "")
    return text.strip()[:MAX_NAME_LENGTH] or f"Room {room.pk}"


def _renamed(event: Event, room: Room, text: str):
    """The room's name with the text of the event's main language replaced."""
    name = room.name
    if isinstance(name, LazyI18nString) and isinstance(name.data, dict):
        return LazyI18nString({**name.data, event.settings.locale: text})
    return text


def _with_clean_settings(values: dict) -> dict:
    """Both sides write "not set" differently and may keep the provider of a feature that is off."""
    state = {
        "enable_transcription": bool(values.get("enable_transcription")),
        "enable_translation": bool(values.get("enable_transcription") and values.get("enable_translation")),
        "source_language": values.get("source_language") or "",
    }
    for enabled, *details in (SETTING_GROUPS[0], SETTING_GROUPS[2]):
        for key in details:
            state[key] = (values.get(key) or "") if state[enabled] else ""
    return state


def _legacy_languages(module_config) -> set[str]:
    """Language codes from the video room settings, used while the plugin's own streams are off."""
    return {
        language_code_for_name(entry["language"])
        for module in module_config or []
        if module.get("type") in ("livestream.youtube", "livestream.native")
        for entry in module.get("config", {}).get("languageUrls", [])
        if entry.get("language")
    }


def local_state(event: Event, room: Room, interpretation: RoomInterpretation | None, plugin_streams: bool) -> dict:
    if not plugin_streams:
        languages = _legacy_languages(room.module_config)
    elif interpretation and interpretation.room_enabled and interpretation.interpreter == "voxbento":
        languages = set(interpretation.target_languages or [])
    else:
        languages = set()
    settings = {key: getattr(interpretation, key, None) for group in SETTING_GROUPS for key in group}
    return {
        "name": room_name(event, room),
        "target_languages": sorted(languages),
        **_with_clean_settings(settings),
    }


def merge(local: dict, remote: dict, synced: dict | None) -> dict:
    """Combine both sides, using what they last agreed on to see who changed what.

    A field changed on both sides keeps eventyay's value. Languages are merged one by one, so adding French
    here and German there gives both. The first time there is nothing to compare with, so nothing is removed.
    """
    ours, theirs = set(local["target_languages"]), set(remote["target_languages"])
    if synced:
        before = set(synced["target_languages"])
        languages = (theirs | (ours - before)) - (before - ours)
        merged = {"name": local["name"] if local["name"] != synced["name"] else remote["name"]}
    else:
        languages = ours | theirs
        merged = {"name": local["name"]}
    merged["target_languages"] = sorted(languages)

    for group in SETTING_GROUPS:
        if synced:
            keep_ours = any(local[key] != synced[key] for key in group)
        else:
            keep_ours = any(local[key] for key in group)
        merged.update({key: (local if keep_ours else remote)[key] for key in group})
    return {**merged, **_with_clean_settings(merged)}


def _changes(merged: dict, remote: dict | None) -> dict:
    """The part of the room that VoxBento does not have yet."""
    changes = {key: merged[key] for key in ("name", "target_languages") if not remote or merged[key] != remote[key]}
    for group in SETTING_GROUPS:
        if not remote or any(merged[key] != remote[key] for key in group):
            changes.update({key: None if merged[key] == "" else merged[key] for key in group})
    return changes


def _booth_urls(event: Event, response: dict) -> dict[str, str]:
    """Playback URL per language code. A language with captions only has no booth and so no URL."""
    base_url = get_voxbento_base_url(event).rstrip("/")
    booths = response.get("booths") or []
    if isinstance(booths, dict):
        return dict(booths)
    urls = {}
    for booth in booths:
        code = booth.get("language") or booth.get("language_code")
        url = booth.get("whep_url")
        if not url and booth.get("whip_path"):
            url = f"{base_url}/{booth['whip_path']}/whep"
        if code and url:
            urls[code] = url
    return urls


def _is_voxbento_url(url: str) -> bool:
    """Whether we filled the URL in, unlike a YouTube ID or a stream an organizer entered."""
    return not url or "/whep" in url or "localhost" in url


def _streams(current: list | None, languages: list[str], urls: dict[str, str]) -> list[dict]:
    """The attendees' language list: the entries that stay keep their order, new languages go last."""
    streams, seen = [], set()
    for entry in current or []:
        code = language_code_for_name(entry.get("language") or "")
        if code not in languages or code in seen:
            continue
        seen.add(code)
        if urls.get(code) and _is_voxbento_url(entry.get("youtube_id") or ""):
            entry = {**entry, "youtube_id": urls[code]}
        streams.append(entry)
    for code in languages:
        if code not in seen:
            streams.append({"language": language_name_for_code(code), "youtube_id": urls.get(code, "")})
    return streams


def _fill_legacy_urls(room: Room, urls: dict[str, str]) -> None:
    changed = False
    for module in room.module_config or []:
        if module.get("type") not in ("livestream.youtube", "livestream.native"):
            continue
        for entry in module.get("config", {}).get("languageUrls", []):
            url = urls.get(language_code_for_name(entry.get("language") or ""))
            current = entry.get("youtube_id") or ""
            if url and url != current and _is_voxbento_url(current):
                entry["youtube_id"] = url
                changed = True
    if changed:
        # update() so that this save does not start another sync.
        Room.objects.filter(pk=room.pk).update(module_config=room.module_config)


def _save(
    event: Event,
    room: Room,
    local: dict,
    merged: dict,
    response: dict,
    plugin_streams: bool,
    being_saved: bool,
    is_live: bool | None,
) -> bool:
    """Take over what VoxBento changed and remember the agreed state.

    Returns False when the room was changed here in the meantime, so the caller has to compare again.
    """
    from .room_control import notify_video_room_config_changed

    # bulk_create sends no signals, so this does not start another sync.
    RoomInterpretation.objects.bulk_create([RoomInterpretation(room=room)], ignore_conflicts=True)
    with transaction.atomic():
        row = RoomInterpretation.objects.select_for_update().get(room=room)
        # Locked, so that the stream URLs below go into the room as it is now.
        current = room if being_saved else Room.objects.select_for_update().get(pk=room.pk)
        if local_state(event, current, row, plugin_streams) != local:
            return False

        # Rooms that use another interpreter stay as they are here.
        follows = row.interpreter in (RoomInterpretation.INTERPRETER_NONE, RoomInterpretation.INTERPRETER_VOXBENTO)
        agreed = {key: merged[key] if follows or key == "name" else local[key] for key in merged}
        changes = {key: agreed[key] for group in SETTING_GROUPS for key in group if agreed[key] != local[key]}
        urls = _booth_urls(event, response)
        if plugin_streams:
            if agreed["target_languages"] != local["target_languages"]:
                changes["target_languages"] = agreed["target_languages"]
                if agreed["target_languages"]:
                    changes["interpreter"] = RoomInterpretation.INTERPRETER_VOXBENTO
                    changes["room_enabled"] = True
            if follows and (agreed["target_languages"] or "target_languages" in changes):
                streams = _streams(row.language_streams, agreed["target_languages"], urls)
                if streams != row.language_streams:
                    changes["language_streams"] = streams
        else:
            agreed["target_languages"] = local["target_languages"]

        uses_voxbento = changes.get("interpreter", row.interpreter) == RoomInterpretation.INTERPRETER_VOXBENTO
        if uses_voxbento and is_live is not None:
            status = RoomInterpretation.STATUS_RUNNING if is_live else RoomInterpretation.STATUS_IDLE
            if status != row.status:
                changes["status"] = status
        visible = bool(changes) or agreed["name"] != local["name"]
        voxbento_room_id = str(response.get("room_id") or "")
        if voxbento_room_id and uses_voxbento:
            config = {**(row.backend_config or {}), "voxbento_room_id": voxbento_room_id}
            changes.update({"backend_session_id": voxbento_room_id, "backend_config": config})
        changes["voxbento_state"] = {"synced": agreed}
        changes = {key: value for key, value in changes.items() if getattr(row, key) != value}
        if changes:
            RoomInterpretation.objects.filter(pk=row.pk).update(**changes)

        if agreed["name"] != local["name"]:
            room.name = current.name = _renamed(event, current, agreed["name"])
            if being_saved:
                # The save that is under way may be limited to other fields.
                Room.objects.filter(pk=room.pk).update(name=room.name)
            else:
                with paused_sync():
                    current.save(update_fields=["name"])
        if not plugin_streams:
            _fill_legacy_urls(current, urls)
        if visible:
            transaction.on_commit(lambda: notify_video_room_config_changed(event))
    return True


def forget_room(event: Event, room: Room, local: dict, saved: dict, plugin_streams: bool, being_saved: bool) -> bool:
    """The room was deleted in VoxBento: switch its interpretation off and keep the room itself.

    It is created there again when an organizer picks languages for it. Returns False when the room was changed
    here or synced in the meantime, because the answer may be older than that change.
    """
    from .room_control import notify_video_room_config_changed

    with transaction.atomic():
        row = RoomInterpretation.objects.select_for_update().filter(room=room).first()
        if row is None:
            return True
        current = room if being_saved else Room.objects.get(pk=room.pk)
        if (row.voxbento_state or {}) != saved or local_state(event, current, row, plugin_streams) != local:
            return False
        # The video room settings keep their languages. Only a change to them makes the room again.
        kept = [] if plugin_streams else local["target_languages"]
        changes = {"voxbento_state": {"removed": True, "languages": kept}}
        if "voxbento_room_id" in (row.backend_config or {}):
            config = dict(row.backend_config or {})
            config.pop("voxbento_room_id", None)
            changes["backend_config"] = config
        if row.interpreter == RoomInterpretation.INTERPRETER_VOXBENTO:
            changes.update(
                room_enabled=False,
                target_languages=[],
                language_streams=[],
                backend_session_id="",
                status=RoomInterpretation.STATUS_IDLE,
            )
        RoomInterpretation.objects.filter(pk=row.pk).update(**changes)
        transaction.on_commit(lambda: notify_video_room_config_changed(event))
    logger.info("Room %s was deleted in VoxBento, so its interpretation is off now.", room.pk)
    return True


def mark_disconnected(event: Event, event_deleted: bool, access_token: str) -> None:
    """VoxBento ended the connection. Connecting again continues, or starts anew if the event was deleted there.

    ``access_token`` is the one VoxBento refused. A connection made since then is kept.
    """
    from .room_control import notify_video_room_config_changed

    with transaction.atomic():
        grant = VoxbentoOAuthGrant.objects.select_for_update().filter(event=event).first()
        if grant is None or grant.access_token != access_token:
            logger.info("Event %s was connected to VoxBento again while we asked, so it stays connected.", event.pk)
            return
        VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(
            access_token="",
            refresh_token="",
            is_disconnected=True,
            needs_reauth=False,
            event_provisioned=False,
            webhook_subscription_id=None,
            **({"voxbento_event_id": ""} if event_deleted else {}),
        )
        transaction.on_commit(lambda: notify_video_room_config_changed(event))
    logger.info("VoxBento ended the connection of event %s.", event.pk)


def is_connection_ended(event: Event) -> str | None:
    """Ask VoxBento, because the event may have been connected again since the webhook was sent.

    Returns the access token that VoxBento refused, or None while the connection works.
    """
    grant = VoxbentoOAuthGrant.objects.get(event=event)
    try:
        access_token = voxbento_api.get_valid_access_token(grant.id)
    except VoxbentoReauthorizationRequired:
        return grant.access_token  # VoxBento refused to renew it
    try:
        get_voxbento_room(event, 0, access_token=access_token or "")
    except (VoxbentoEventGone, VoxbentoReauthorizationRequired):
        return access_token
    except VoxbentoRoomReadUnsupported:
        pass
    return None


def forget_synced_state(event: Event) -> None:
    """Compare from scratch the next time, because VoxBento has a new, empty event."""
    RoomInterpretation.objects.filter(room__event=event).update(voxbento_state={})


def _read_remote(event: Event, room: Room, local: dict, synced: dict | None) -> tuple[dict | None, dict]:
    """The room in VoxBento as (comparable state, raw answer). The state is None when it has no such room."""
    try:
        data = get_voxbento_room(event, room.pk)
    except VoxbentoRoomReadUnsupported:
        # An older VoxBento only lists the booths, and an error looks like an empty list. So take over
        # languages that were added there, but never remove one here.
        if not synced:
            return None, {}
        languages = get_voxbento_room_langs(event, room.pk) | set(synced["target_languages"])
        return {**synced, "target_languages": sorted(languages)}, {}
    if data is None:
        return None, {}
    state = {
        "name": data.get("name") or local["name"],
        "target_languages": sorted(data.get("target_languages") or []),
        **_with_clean_settings(data),
    }
    return state, data


def _without_own_echo(remote: dict, sent: dict, synced: dict) -> dict:
    """VoxBento's room, with what our own outdated request just put there taken as unchanged.

    The request went out before a newer sync finished, so it is not a change made in VoxBento.
    """
    remote = dict(remote)
    for group in (("name",), ("target_languages",), *SETTING_GROUPS):
        if all(key in sent and remote[key] == sent[key] != synced[key] for key in group):
            remote.update({key: synced[key] for key in group})
    return remote


def sync_room(event: Event, room: Room, being_saved: bool = False) -> bool:
    """Bring the room to the same state on both sides.

    ``being_saved`` is for a room whose new values are not in the database yet.
    Returns False when the room kept changing here, so that the sync has to be tried again.
    Raises ``ActiveSessionConflict`` when a language can't be removed because its booth is live, and
    ``requests.RequestException`` when VoxBento can't be reached.
    """
    try:
        if not get_voxbento_base_url(event):
            return True
    except VoxbentoError as e:
        logger.warning("Rooms of event %s are not synced: %s", event.pk, e)
        return True
    plugin_streams = use_plugin_language_streams(event)
    sent: dict = {}
    for _attempt in range(MAX_TRIES):
        interpretation = RoomInterpretation.objects.filter(room_id=room.pk).first()
        saved = (interpretation.voxbento_state or {}) if interpretation else {}
        synced = saved.get("synced")
        local = local_state(event, room, interpretation, plugin_streams)
        if saved.get("removed"):
            kept = set(saved.get("languages") or [])
            languages = set(local["target_languages"])
            if languages <= kept:
                if languages != kept:
                    # So that adding a language back counts as a request to make the room again.
                    RoomInterpretation.objects.filter(pk=interpretation.pk).update(
                        voxbento_state={"removed": True, "languages": sorted(languages)}
                    )
                return True

        try:
            remote, response = _read_remote(event, room, local, synced)
        except VoxbentoEventGone as e:
            grant = event.voxbento_oauth_grant
            if grant.event_provisioned:
                mark_disconnected(event, event_deleted=True, access_token=e.access_token)
                return True
            remote, response = None, {}
        else:
            if remote is None and synced:
                if not set(local["target_languages"]) - set(synced["target_languages"]):
                    if forget_room(event, room, local, saved, plugin_streams, being_saved):
                        return True
                    if not being_saved:
                        room.refresh_from_db()
                    continue
                synced = None

        if saved.get("linking") and (
            remote is None or str(response.get("room_id")) != str(interpretation.backend_config.get("voxbento_room_id"))
        ):
            # An interrupted link must be retried by ID, never upserted as a new remote room.
            return True
        if remote is None:
            merged = dict(local)
        else:
            theirs = _without_own_echo(remote, sent, synced) if synced and sent else remote
            merged = merge(local, theirs, synced)
            if saved.get("linking") and room.version == saved.get("initial_version") and not being_saved:
                # A delayed room.created notification can predate a rename in VoxBento.
                if not event.rooms.filter(deleted=False, name__iexact=remote["name"]).exclude(pk=room.pk).exists():
                    merged["name"] = remote["name"]
            if not plugin_streams:
                merged["target_languages"] = local["target_languages"]
        # Only the room itself tells whether it is live, not the answer to a change. Older versions don't say it.
        is_live = response.get("is_live")
        changes = _changes(merged, remote)
        if changes:
            if "target_languages" in changes and response.get("interpreter_only_languages"):
                # Keep existing interpreter booths out of AI translation when editing other languages.
                changes["interpreter_only_languages"] = sorted(
                    set(changes["target_languages"]).intersection(response["interpreter_only_languages"])
                )
            response = sync_voxbento_room(event, room.pk, changes)
            if response.get("error") == 409:
                if remote is not None:
                    live_languages = set(remote["target_languages"])
                else:
                    # An older VoxBento, which can't show the room. Its booths tell which languages it has.
                    live_languages = get_voxbento_room_langs(event, room.pk)
                if live_languages - set(merged["target_languages"]):
                    raise ActiveSessionConflict(
                        response.get("detail", "Cannot remove language while it has an active session running.")
                    )
                logger.warning("VoxBento returned 409 for room %s, but no language is being removed.", room.pk)
                return True
            if not response:
                return True  # not connected
            sent = {key: merged[key] for key in changes if key in merged}
        if _save(event, room, local, merged, response, plugin_streams, being_saved, is_live):
            return True
        if not being_saved:
            room.refresh_from_db()
    logger.warning("Room %s kept changing during the VoxBento sync. It is synced again later.", room.pk)
    return False


def link_new_room(event: Event, voxbento_room_id: int, name: str) -> Room | None:
    """Add a room that was created in VoxBento and link the two.

    It is not part of the schedule until an organizer says so. Returns None when there is nothing to add.
    """
    name = name.strip()[:MAX_NAME_LENGTH] or f"VoxBento {voxbento_room_id}"
    with transaction.atomic():
        # Holds back a second webhook about the same room.
        grant = (
            VoxbentoOAuthGrant.objects.select_for_update()
            .filter(
                event=event,
                is_disconnected=False,
                needs_reauth=False,
                event_provisioned=True,
                event_provisioning_failed=False,
            )
            .first()
        )
        if grant is None or not grant.access_token:
            return None
        # Tombstones on either side can still carry this ID. A new link is conditional
        # on the remote room still being unlinked, even if a delivery predates a deletion.
        room = (
            Room.objects.filter(
                event=event,
                deleted=False,
                interpretation__backend_config__voxbento_room_id=str(voxbento_room_id),
                interpretation__voxbento_state__removed__isnull=True,
            )
            .select_related("interpretation")
            .first()
        )
        if room is not None and not room.interpretation.voxbento_state.get("linking"):
            # Linked and synced already. The webhook's name may be older than the room's, so the sync compares.
            return room
        if room is None:
            if event.rooms.filter(deleted=False, name__iexact=name).exists():
                name = f"{name} (VoxBento)"
            last = event.rooms.filter(deleted=False).aggregate(last=Max("sorting_priority"))["last"] or 0
            with paused_sync():
                room = Room.objects.create(event=event, name=name, is_unscheduled=True, sorting_priority=last + 1)
            # "linking" marks a room that only this link made. The first sync replaces it.
            RoomInterpretation.objects.bulk_create(
                [
                    RoomInterpretation(
                        room=room,
                        backend_config={"voxbento_room_id": str(voxbento_room_id)},
                        voxbento_state={"linking": True, "initial_version": room.version},
                    )
                ]
            )
    try:
        # Send only the link. The subsequent read gets the current name and languages.
        result = sync_voxbento_room(event, room.pk, {"room_id": voxbento_room_id})
    except requests.HTTPError as e:
        if e.response is None or e.response.status_code != 404:
            raise
    else:
        if not result or result.get("error"):
            return None  # Interrupted. Keep the pending link for the next check.
        if str(result.get("room_id")) == str(voxbento_room_id):
            return room
        # An occupied external ID takes precedence over the requested link in VoxBento.
        logger.warning("VoxBento room %s did not link to room %s of event %s", voxbento_room_id, room.pk, event.pk)

    # Only remove an untouched placeholder. Someone may have scheduled or edited it during the PUT.
    with transaction.atomic(), paused_sync():
        row = RoomInterpretation.objects.select_for_update().filter(room=room).first()
        if row and row.voxbento_state.get("linking"):
            placeholder = (
                Room.objects.select_for_update()
                .filter(
                    event=event,
                    pk=room.pk,
                    is_unscheduled=True,
                    version=row.voxbento_state.get("initial_version"),
                )
                .first()
            )
            if placeholder and not row.room_enabled and row.interpreter == RoomInterpretation.INTERPRETER_NONE:
                placeholder.delete()
            else:
                # Keep an edited room eligible for ordinary outbound sync.
                RoomInterpretation.objects.filter(pk=row.pk).update(
                    voxbento_state={},
                    backend_config={
                        key: value for key, value in row.backend_config.items() if key != "voxbento_room_id"
                    },
                )
    return None
