"""Two-way sync of rooms with a small stand-in for VoxBento's room API."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from django.urls import reverse
from django.utils import timezone
from eventyay.base.models import Room
from i18nfield.strings import LazyI18nString

from interpretation import room_sync, tasks
from interpretation.backends.voxbento import VoxbentoBackend
from interpretation.backends.voxbento_api import create_voxbento_event, subscribe_to_voxbento_webhooks
from interpretation.models import RoomInterpretation, VoxbentoOAuthGrant
from interpretation.room_control import update_room_interpretation
from interpretation.room_sync import ActiveSessionConflict, merge
from interpretation.settings import SETTING_USE_PLUGIN_STREAMS
from interpretation.signals import check_voxbento_connections

pytestmark = pytest.mark.django_db

SECRET = "whsec-test"
WHISPER = {"enable_transcription": True, "transcription_provider": "local", "transcription_model": "base"}


class FakeVoxBento:
    """Keeps rooms like VoxBento and records what was sent."""

    def __init__(self):
        self.rooms: dict[str, dict] = {}
        self.unlinked: dict[int, str] = {}
        self.live: set[str] = set()
        self.puts: list[dict] = []
        self.event_exists = True
        self.token_valid = True
        self.down = False
        self.can_read_rooms = True
        self.next_id = 500

    def respond(self, status, body):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    def _check(self):
        if self.down:
            raise requests.ConnectionError("down")
        if not self.token_valid:
            return self.respond(401, {"detail": "Invalid token"})
        if not self.event_exists:
            return self.respond(404, {"detail": "Event not found"})
        return None

    def get(self, url, **kwargs):
        refused = self._check()
        if refused is not None:
            return refused
        if url.endswith("/rooms"):
            return self.respond(
                200,
                [{"id": key, "display_name": name, "eventyay_room_id": None} for key, name in self.unlinked.items()]
                + [
                    {"id": row["room_id"], "display_name": row["name"], "eventyay_room_id": key}
                    for key, row in self.rooms.items()
                ],
            )
        room_id = url.rsplit("/rooms/", 1)[1]
        if room_id.endswith("/booths"):
            room = self.rooms.get(room_id.split("/")[0], {"target_languages": []})
            return self.respond(200, [{"language_code": code} for code in room["target_languages"]])
        if not self.can_read_rooms:
            return self.respond(405, {"detail": "Method Not Allowed"})
        if room_id not in self.rooms:
            return self.respond(404, {"detail": "Room not found"})
        return self.respond(200, self.show(room_id))

    def put(self, url, json, **kwargs):
        refused = self._check()
        if refused is not None:
            return refused
        room_id = url.rsplit("/", 1)[1]
        self.puts.append(json)
        room = self.rooms.get(room_id)
        if room is None:
            voxbento_id = json.get("room_id")
            name = self.unlinked.pop(voxbento_id, None)
            if voxbento_id is not None and name is None:
                return self.respond(404, {"detail": "No unlinked room with this ID"})
            self.next_id += 1
            room = {"room_id": voxbento_id or self.next_id, "name": name or "", "target_languages": []}
        languages = json.get("target_languages", room["target_languages"])
        if self.live & (set(room["target_languages"]) - set(languages)):
            return self.respond(409, {"detail": "French is live"})
        room.update({key: value for key, value in json.items() if key != "room_id"})
        self.rooms[room_id] = room
        return self.respond(200, self.show(room_id))

    def show(self, room_id):
        room = self.rooms[room_id]
        booths = [{"language": code, "whep_url": f"https://vb/{code}/whep"} for code in room["target_languages"]]
        return {"eventyay_room_id": room_id, "booths": booths, **room}


@pytest.fixture
def voxbento():
    fake = FakeVoxBento()
    api = "interpretation.backends.voxbento_api."
    with (
        patch(api + "requests.get", fake.get),
        patch(api + "requests.put", fake.put),
        patch(api + "get_valid_access_token", return_value="token"),
        patch(api + "get_voxbento_base_url", return_value="https://vb"),
        patch("interpretation.room_sync.get_voxbento_base_url", return_value="https://vb"),
        patch("interpretation.tasks.sync_single_room_to_voxbento.delay") as later,
        patch("interpretation.room_control.notify_video_room_config_changed"),
    ):
        fake.later = later
        yield fake


@pytest.fixture
def grant(event):
    event.settings.set(SETTING_USE_PLUGIN_STREAMS, True)
    return VoxbentoOAuthGrant.objects.create(
        event=event, access_token="token", webhook_secret_key=SECRET, event_provisioned=True, voxbento_event_id="7"
    )


@pytest.fixture
def synced_room(event, room, grant, voxbento):
    """A room with French that both sides have."""
    enable(room, "French")
    voxbento.puts.clear()
    return room


def enable(room, *languages, **extra):
    return update_room_interpretation(
        room,
        room.event,
        {
            "interpreter": "voxbento",
            "room_enabled": True,
            "language_streams": [{"language": language, "youtube_id": ""} for language in languages],
            **extra,
        },
    )


def sync(room):
    return tasks._do_sync_single_room_to_voxbento(room.pk, room.event_id, "upsert")


def run_own(callbacks):
    """Run what the plugin does after a commit. eventyay's own callbacks need a running event loop."""
    for callback in callbacks:
        if callback.__module__.startswith("interpretation."):
            callback()


def interpretation_of(room):
    return RoomInterpretation.objects.get(room=room)


def in_voxbento(voxbento, room):
    return voxbento.rooms[str(room.pk)]


def webhook(client, event, event_type, **data):
    body = json.dumps({"event_type": event_type, "event_slug": event.slug, "data": {"event_slug": event.slug, **data}})
    timestamp = int(time.time())
    signature = hmac.new(SECRET.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return client.post(
        reverse("plugins:interpretation:voxbento_webhook"),
        data=body,
        content_type="application/json",
        HTTP_X_VOXBENTO_SIGNATURE=f"t={timestamp},v1={signature}",
    )


def state(name="Hall", languages=(), **settings):
    empty = {key: "" for group in room_sync.SETTING_GROUPS for key in group}
    return {
        "name": name,
        "target_languages": sorted(languages),
        **{**empty, "enable_transcription": False, "enable_translation": False, **settings},
    }


@pytest.mark.parametrize(
    "ours, theirs, before, expected",
    [
        (["fr", "de"], ["fr", "es"], ["fr"], ["de", "es", "fr"]),  # each side added one
        ([], ["fr", "es"], ["fr"], ["es"]),  # removed here, added there
        (["fr", "de"], [], ["fr"], ["de"]),  # removed there, added here
        (["fr"], ["de"], None, ["de", "fr"]),  # first sync removes nothing
    ],
)
def test_languages_changed_on_both_sides_are_merged(ours, theirs, before, expected):
    synced = None if before is None else state(languages=before)
    assert merge(state(languages=ours), state(languages=theirs), synced)["target_languages"] == expected


def test_merge_takes_the_side_that_changed():
    synced = state("Hall", source_language="en")
    assert merge(synced, state("Aula", **WHISPER), synced) == state("Aula", **WHISPER)
    assert merge(state("Saal"), state("Aula"), synced)["name"] == "Saal"


def test_first_sync_sends_everything(event, room, grant, voxbento):
    interpretation = enable(room, "French", **WHISPER)
    assert in_voxbento(voxbento, room) == {"room_id": 501, **state("Main Stage", ["fr"], **WHISPER)} | {
        "source_language": None,
        "translation_provider": None,
        "translation_model": None,
    }
    assert interpretation.language_streams[0]["youtube_id"] == "https://vb/fr/whep"
    assert interpretation.backend_config["voxbento_room_id"] == "501"


def test_only_changed_fields_are_sent(synced_room, voxbento):
    sync(synced_room)
    assert voxbento.puts == []
    enable(synced_room, "French", "German")
    assert voxbento.puts == [{"target_languages": ["de", "fr"]}]


def test_changes_made_in_voxbento_arrive(synced_room, voxbento):
    in_voxbento(voxbento, synced_room).update(name="Aula", target_languages=["es", "fr"], **WHISPER)
    sync(synced_room)

    synced_room.refresh_from_db()
    interpretation = interpretation_of(synced_room)
    assert str(synced_room.name) == "Aula"
    assert interpretation.target_languages == ["es", "fr"]
    assert [(s["language"], s["youtube_id"]) for s in interpretation.language_streams] == [
        ("French", "https://vb/fr/whep"),
        ("Spanish", "https://vb/es/whep"),
    ]
    assert interpretation.transcription_model == "base"
    assert voxbento.puts == []


def test_a_save_here_keeps_what_was_added_in_voxbento(synced_room, voxbento):
    in_voxbento(voxbento, synced_room).update(target_languages=["es", "fr"], **WHISPER)
    interpretation = enable(synced_room, "French", "German")
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["de", "es", "fr"]
    assert in_voxbento(voxbento, synced_room)["enable_transcription"] is True
    assert sorted(interpretation.target_languages) == ["de", "es", "fr"]


def test_languages_removed_in_voxbento_leave_the_list(synced_room, voxbento):
    in_voxbento(voxbento, synced_room)["target_languages"] = []
    sync(synced_room)
    interpretation = interpretation_of(synced_room)
    assert (interpretation.target_languages, interpretation.language_streams) == ([], [])


def test_a_language_added_in_voxbento_switches_interpretation_on(event, room, grant, voxbento):
    sync(room)
    in_voxbento(voxbento, room)["target_languages"] = ["fr"]
    sync(room)
    interpretation = interpretation_of(room)
    assert (interpretation.interpreter, interpretation.room_enabled) == ("voxbento", True)


def test_rooms_with_another_interpreter_are_left_alone(synced_room, voxbento):
    RoomInterpretation.objects.filter(room=synced_room).update(interpreter="manual")
    sync(synced_room)
    assert in_voxbento(voxbento, synced_room)["target_languages"] == []
    in_voxbento(voxbento, synced_room)["target_languages"] = ["es"]
    sync(synced_room)
    sync(synced_room)
    assert interpretation_of(synced_room).interpreter == "manual"
    assert interpretation_of(synced_room).target_languages == ["fr"]
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["es"]


def test_rename_here_and_there(synced_room, voxbento):
    synced_room.name = LazyI18nString({"en": "Hall", "de": "Saal"})
    synced_room.save()
    assert in_voxbento(voxbento, synced_room)["name"] == "Hall"
    in_voxbento(voxbento, synced_room)["name"] = "Big hall"
    sync(synced_room)
    synced_room.refresh_from_db()
    assert synced_room.name.data == {"en": "Big hall", "de": "Saal"}


def test_a_save_of_other_fields_keeps_a_name_from_voxbento(synced_room, voxbento):
    in_voxbento(voxbento, synced_room)["name"] = "Aula"
    synced_room.description = "New"
    synced_room.save(update_fields=["description"])
    assert str(Room.objects.get(pk=synced_room.pk).name) == "Aula"


def test_removing_a_live_language_is_refused(synced_room, voxbento):
    voxbento.live = {"fr"}
    RoomInterpretation.objects.filter(room=synced_room).update(target_languages=[], language_streams=[])
    with pytest.raises(ActiveSessionConflict, match="French is live"):
        sync(synced_room)
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["fr"]


def test_a_room_deleted_in_voxbento_is_switched_off_and_not_made_again(synced_room, voxbento):
    voxbento.rooms.clear()
    sync(synced_room)
    synced_room.save()
    interpretation = interpretation_of(synced_room)
    assert (interpretation.room_enabled, interpretation.language_streams) == (False, [])
    assert "voxbento_room_id" not in interpretation.backend_config
    assert voxbento.rooms == {}

    enable(synced_room, "German")
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["de"]


def test_deleting_and_restoring_a_room_here(synced_room, voxbento, django_capture_on_commit_callbacks):
    for deleted, action in ((True, "delete"), (False, "upsert")):
        voxbento.later.reset_mock()
        with django_capture_on_commit_callbacks() as callbacks:
            synced_room.deleted = deleted
            synced_room.save()
        run_own(callbacks)
        voxbento.later.assert_called_once_with(synced_room.pk, synced_room.event_id, action)


def test_an_outage_is_caught_up_later(synced_room, voxbento, django_capture_on_commit_callbacks):
    voxbento.down = True
    with django_capture_on_commit_callbacks() as callbacks:
        enable(synced_room, "French", "German")
    run_own(callbacks)
    voxbento.later.assert_called_with(synced_room.pk, synced_room.event_id, "upsert")
    voxbento.down = False
    in_voxbento(voxbento, synced_room)["target_languages"] = ["es", "fr"]
    sync(synced_room)
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["de", "es", "fr"]


def test_an_older_voxbento_never_removes_languages_here(synced_room, voxbento):
    voxbento.can_read_rooms = False
    in_voxbento(voxbento, synced_room)["target_languages"] = ["es"]
    sync(synced_room)
    assert sorted(interpretation_of(synced_room).target_languages) == ["es", "fr"]


def test_languages_from_the_video_room_settings_are_only_sent(event, room, grant, voxbento):
    event.settings.set(SETTING_USE_PLUGIN_STREAMS, False)
    room.module_config = [{"type": "livestream.native", "config": {"languageUrls": [{"language": "French"}]}}]
    room.save()
    room.refresh_from_db()
    assert in_voxbento(voxbento, room)["target_languages"] == ["fr"]
    assert room.module_config[0]["config"]["languageUrls"][0]["youtube_id"] == "https://vb/fr/whep"
    in_voxbento(voxbento, room)["target_languages"] = ["es", "fr"]
    sync(room)
    assert in_voxbento(voxbento, room)["target_languages"] == ["fr"]


def test_a_revoked_connection_asks_to_connect_again(synced_room, voxbento, grant):
    voxbento.token_valid = False
    synced_room.save()
    grant.refresh_from_db()
    assert grant.needs_reauth is True


def test_a_room_webhook_only_starts_a_sync(client, synced_room, voxbento):
    voxbento.later.reset_mock()
    response = webhook(client, synced_room.event, "room.updated", room_id=501, eventyay_room_id=str(synced_room.pk))
    assert response.status_code == 200
    voxbento.later.assert_called_once_with(synced_room.pk, synced_room.event_id, "upsert")


def test_the_status_follows_voxbento(synced_room, voxbento):
    for is_live, status in ((True, "running"), (True, "running"), (False, "idle")):
        in_voxbento(voxbento, synced_room)["is_live"] = is_live
        sync(synced_room)
        assert interpretation_of(synced_room).status == status


def test_captions_of_one_booth_stopping_keep_the_room_live(client, synced_room, voxbento):
    in_voxbento(voxbento, synced_room)["is_live"] = True
    sync(synced_room)
    booth = f"{synced_room.event.slug}-{in_voxbento(voxbento, synced_room)['room_id']}-fr"
    voxbento.later.side_effect = lambda *args: sync(synced_room)
    webhook(client, synced_room.event, "booth.transcription.stopped", booth_id=booth)
    assert interpretation_of(synced_room).status == "running"
    assert voxbento.puts == []


@pytest.mark.parametrize("event_type", ["booth.live.started", "booth.live.stopped"])
def test_on_air_webhooks_start_a_sync(client, synced_room, voxbento, event_type):
    voxbento.later.reset_mock()
    webhook(client, synced_room.event, event_type, booth_id=f"{synced_room.event.slug}-501-fr")
    voxbento.later.assert_called_once_with(synced_room.pk, synced_room.event_id, "upsert")


def test_a_booth_webhook_never_calls_voxbento_while_it_waits(client, synced_room, voxbento):
    booth = f"{synced_room.event.slug}-501-fr"
    voxbento.down = True
    with patch("interpretation.signals._do_sync_single_room_to_voxbento") as inline:
        for event_type in ("booth.transcription.started", "booth.interpreter.joined", "booth.transcription.stopped"):
            assert webhook(client, synced_room.event, event_type, booth_id=booth, session_id="s").status_code == 200
    inline.assert_not_called()


def test_a_room_made_in_voxbento_is_added_once(client, event, grant, voxbento):
    voxbento.unlinked[77] = "Workshop"
    with patch.object(tasks.add_room_from_voxbento, "delay", tasks.add_room_from_voxbento.run):
        for _delivery in range(2):
            webhook(client, event, "room.created", room_id=77, eventyay_room_id=None, name="Workshop")
    room = Room.objects.get(event=event)
    assert (str(room.name), room.is_unscheduled) == ("Workshop", True)
    assert in_voxbento(voxbento, room)["room_id"] == 77


def test_a_room_that_is_gone_again_is_not_added(event, grant, voxbento):
    tasks.add_room_from_voxbento.run(event.pk, 78, "Gone")
    assert not Room.objects.filter(event=event).exists()


def test_bulk_sync_finds_unlinked_rooms_even_when_no_webhook_arrived(event, grant, room, voxbento):
    voxbento.unlinked[77] = "Workshop"
    with (
        patch.object(tasks.add_room_from_voxbento, "delay", tasks.add_room_from_voxbento.run),
        patch.object(tasks.sync_single_room_to_voxbento, "delay", tasks.sync_single_room_to_voxbento.run),
    ):
        tasks.sync_all_rooms_to_voxbento.run(event.pk)
        tasks.sync_all_rooms_to_voxbento.run(event.pk)
        tasks.add_room_from_voxbento.run(event.pk, 77, "Stale webhook")
    workshop = Room.objects.get(event=event, is_unscheduled=True)
    assert str(workshop.name) == "Workshop"
    assert in_voxbento(voxbento, workshop)["room_id"] == 77
    assert set(voxbento.rooms) == {str(room.pk), str(workshop.pk)}
    assert len([put for put in voxbento.puts if put.get("room_id") == 77]) == 1


def test_bulk_sync_requires_an_explicit_unlinked_room_id(event, grant, room, voxbento):
    rows = [
        {"id": 10, "display_name": "Old server"},
        {"id": 11, "display_name": "Linked elsewhere", "eventyay_room_id": "99"},
        {"id": 12, "display_name": "Unknown", "eventyay_room_id": ""},
        {"id": True, "display_name": "Bad ID", "eventyay_room_id": None},
        {"id": 0, "display_name": "Bad ID", "eventyay_room_id": None},
        {"id": 13, "display_name": "Workshop", "eventyay_room_id": None},
        None,
    ]
    with (
        patch("requests.get", return_value=voxbento.respond(200, rows)),
        patch.object(tasks.add_room_from_voxbento, "delay") as add,
    ):
        tasks.sync_all_rooms_to_voxbento.run(event.pk)
    add.assert_called_once_with(event.pk, 13, "Workshop")
    voxbento.later.assert_called_once_with(room.pk, event.pk, "upsert")


def test_discovery_timeout_still_syncs_local_rooms(event, grant, room, voxbento):
    with patch("requests.get", side_effect=requests.Timeout()) as get:
        tasks.sync_all_rooms_to_voxbento.run(event.pk)
    get.assert_called_once()
    voxbento.later.assert_called_once_with(room.pk, event.pk, "upsert")


def test_pending_link_is_not_upserted_as_a_second_room(event, grant, voxbento):
    voxbento.unlinked[77] = "Workshop"
    with patch("requests.put", side_effect=requests.Timeout()), pytest.raises(requests.Timeout):
        room_sync.link_new_room(event, 77, "Workshop")
    shell = Room.objects.get(event=event)
    sync(shell)
    assert not voxbento.rooms
    with (
        patch.object(tasks.add_room_from_voxbento, "delay", tasks.add_room_from_voxbento.run),
        patch.object(tasks.sync_single_room_to_voxbento, "delay", tasks.sync_single_room_to_voxbento.run),
    ):
        tasks.sync_all_rooms_to_voxbento.run(event.pk)
    assert in_voxbento(voxbento, shell)["room_id"] == 77
    assert Room.objects.filter(event=event).count() == 1


def test_late_creation_does_not_rename_voxbento_or_import_after_disconnect(event, grant, voxbento):
    voxbento.unlinked[77] = "New name"
    with patch.object(tasks.sync_single_room_to_voxbento, "delay", tasks.sync_single_room_to_voxbento.run):
        tasks.add_room_from_voxbento.run(event.pk, 77, "Old name")
    room = Room.objects.get(event=event)
    assert str(room.name) == in_voxbento(voxbento, room)["name"] == "New name"
    grant.is_disconnected = True
    grant.save()
    voxbento.unlinked[81] = "Late"
    tasks.sync_all_rooms_to_voxbento.run(event.pk)
    tasks.add_room_from_voxbento.run(event.pk, 81, "Late")
    assert Room.objects.filter(event=event).count() == 1
    voxbento.later.assert_not_called()


def test_sync_preserves_booths_without_ai_captions(synced_room, voxbento):
    in_voxbento(voxbento, synced_room)["interpreter_only_languages"] = ["fr"]
    RoomInterpretation.objects.filter(room=synced_room).update(
        target_languages=["fr", "de"],
        enable_translation=True,
        translation_provider="openai",
        translation_model="test",
        **WHISPER,
    )
    sync(synced_room)
    assert voxbento.puts[-1]["interpreter_only_languages"] == ["fr"]
    assert voxbento.puts[-1]["target_languages"] == ["de", "fr"]
    assert voxbento.puts[-1]["enable_translation"] is True


def test_reused_remote_id_does_not_resurrect_a_removed_room(client, event, grant, voxbento):
    with (
        patch.object(tasks.add_room_from_voxbento, "delay", tasks.add_room_from_voxbento.run),
        patch.object(tasks.sync_single_room_to_voxbento, "delay", tasks.sync_single_room_to_voxbento.run),
    ):
        voxbento.unlinked[77] = "Before"
        tasks.add_room_from_voxbento.run(event.pk, 77, "Before")
        original = Room.objects.get(event=event)
        voxbento.rooms.clear()
        sync(original)
        assert "voxbento_room_id" not in interpretation_of(original).backend_config
        # Previous plugin versions retained that ID on rooms without booths.
        RoomInterpretation.objects.filter(room=original).update(backend_config={"voxbento_room_id": "77"})
        voxbento.unlinked[77] = "After"
        webhook(client, event, "room.created", room_id=77, eventyay_room_id=None, name="After")
    new = Room.objects.filter(event=event).exclude(pk=original.pk).get()
    assert in_voxbento(voxbento, new)["room_id"] == 77
    assert interpretation_of(original).voxbento_state["removed"] is True


def test_unmapped_booth_does_not_change_a_room_linked_elsewhere(client, synced_room, voxbento):
    assert in_voxbento(voxbento, synced_room)["room_id"] != synced_room.pk
    with patch.object(tasks.sync_all_rooms_to_voxbento, "delay"):
        webhook(
            client,
            synced_room.event,
            "booth.transcription.started",
            booth_id=f"{synced_room.event.slug}-{synced_room.pk}-fr",
            session_id="other",
        )
    assert interpretation_of(synced_room).status == RoomInterpretation.STATUS_IDLE


@pytest.mark.parametrize("interpreter", ["manual", "susi"])
def test_unmapped_booth_cannot_take_over_another_service(client, event, grant, room, voxbento, interpreter):
    with room_sync.paused_sync():
        RoomInterpretation.objects.create(room=room, interpreter=interpreter, room_enabled=True)
    with patch.object(tasks.sync_all_rooms_to_voxbento, "delay"):
        webhook(client, event, "booth.transcription.started", booth_id=f"{event.slug}-{room.pk}-fr", session_id="other")
    row = interpretation_of(room)
    assert (row.status, row.backend_config, row.backend_session_id) == (RoomInterpretation.STATUS_IDLE, {}, "")


@pytest.mark.parametrize("delivered", [False, True])
def test_unlinked_room_can_reuse_a_locally_deleted_rooms_id(client, synced_room, voxbento, delivered):
    event = synced_room.event
    remote_id = in_voxbento(voxbento, synced_room)["room_id"]
    synced_room.deleted = True
    synced_room.save()
    with patch("requests.delete", return_value=voxbento.respond(204, {})):
        tasks.sync_single_room_to_voxbento.run(synced_room.pk, event.pk, "delete")
    voxbento.rooms.clear()
    voxbento.unlinked[remote_id] = "New room"
    with (
        patch.object(tasks.add_room_from_voxbento, "delay", tasks.add_room_from_voxbento.run),
        patch.object(tasks.sync_single_room_to_voxbento, "delay", tasks.sync_single_room_to_voxbento.run),
    ):
        if delivered:
            webhook(client, event, "room.created", room_id=remote_id, eventyay_room_id=None, name="New room")
            assert not voxbento.unlinked
        tasks.sync_all_rooms_to_voxbento.run(event.pk)
    new = Room.objects.get(event=event, deleted=False)
    assert new.pk != synced_room.pk
    assert in_voxbento(voxbento, new)["room_id"] == remote_id


def test_a_successful_put_for_a_different_room_is_not_a_link(event, grant, voxbento):
    with patch("requests.put", return_value=voxbento.respond(200, {"room_id": 91})):
        tasks.add_room_from_voxbento.run(event.pk, 77, "Unlinked")
    assert not Room.objects.filter(event=event).exists()
    voxbento.later.assert_not_called()


def test_import_keeps_same_named_rooms_distinct(event, grant, room, voxbento):
    voxbento.unlinked[77] = str(room.name)
    with patch.object(tasks.sync_single_room_to_voxbento, "delay", tasks.sync_single_room_to_voxbento.run):
        tasks.add_room_from_voxbento.run(event.pk, 77, str(room.name))
    new = Room.objects.filter(event=event).exclude(pk=room.pk).get()
    assert str(new.name) == in_voxbento(voxbento, new)["name"] == "Main Stage (VoxBento)"


def test_missing_remote_room_spares_an_edited_placeholder(event, grant, voxbento):
    def changed(*args, **kwargs):
        room = Room.objects.get(event=event)
        with room_sync.paused_sync():
            room.name = "A local edit"
            room.save()
        return voxbento.respond(404, {})

    with patch("requests.put", side_effect=changed):
        tasks.add_room_from_voxbento.run(event.pk, 77, "Original")
    saved = Room.objects.get(event=event)
    assert str(saved.name) == "A local edit"
    assert not interpretation_of(saved).voxbento_state.get("linking")


@pytest.mark.parametrize(
    "event_type, ended", [("event.deleted", "event_exists"), ("connection.revoked", "token_valid")]
)
@pytest.mark.parametrize("still_there", [True, False])
def test_the_end_of_a_connection_is_checked(client, synced_room, voxbento, grant, event_type, ended, still_there):
    setattr(voxbento, ended, still_there)
    with patch.object(tasks.disconnect_if_ended, "delay", tasks.disconnect_if_ended.run):
        webhook(client, synced_room.event, event_type)
    grant.refresh_from_db()
    assert grant.is_disconnected is not still_there
    assert grant.voxbento_event_id == ("" if event_type == "event.deleted" and not still_there else "7")


def test_an_older_voxbento_gets_only_the_webhooks_it_knows(event, grant, voxbento):
    known = ["booth.transcription.started", "session.status_changed"]
    refused = voxbento.respond(400, {"detail": "Unsupported event types"})
    created = voxbento.respond(201, {"id": 9, "secret_key": "new"})
    api = "interpretation.backends.voxbento_api."
    with (
        patch(api + "requests.post", side_effect=[refused, created]) as post,
        patch(api + "requests.get", return_value=voxbento.respond(200, known)),
    ):
        subscribe_to_voxbento_webhooks(event, force=True)
    assert post.call_args.kwargs["json"]["event_types"] == ["booth.transcription.started"]
    grant.refresh_from_db()
    assert grant.webhook_subscription_id == "9"


def test_connecting_again_tells_a_new_event_from_the_old_one(event, synced_room, voxbento, grant):
    def connect(voxbento_event_id):
        answer = voxbento.respond(201, {"id": voxbento_event_id})
        with patch("interpretation.backends.voxbento_api.requests.post", return_value=answer):
            create_voxbento_event(event)

    connect(7)
    sync(synced_room)
    voxbento.rooms.clear()
    connect(8)  # Deleted there and made again: nothing may be taken as removed.
    sync(synced_room)
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["fr"]

    voxbento.rooms.clear()
    connect(8)  # The same event, whose room was deleted while disconnected.
    sync(synced_room)
    assert voxbento.rooms == {}


def test_regular_check_repairs_the_webhooks(event, grant, voxbento, room):
    with (
        patch("interpretation.tasks.is_webhook_subscription_healthy", return_value=False),
        patch("interpretation.tasks.subscribe_to_voxbento_webhooks") as subscribe,
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as sync_all,
    ):
        tasks.check_voxbento_connection.run(event.pk)
    subscribe.assert_called_once_with(event, force=True)
    sync_all.assert_called_once_with(event.pk)


def test_regular_check_skips_past_and_disconnected_events(event, grant):
    check = check_voxbento_connections.__wrapped__
    with patch("interpretation.signals.check_voxbento_connection.delay") as delay:
        check(None)
        delay.assert_called_once_with(event.pk)
        delay.reset_mock()
        event.date_from = event.date_to = timezone.now() - timedelta(days=5)
        event.save()
        check(None)
        event.date_to = None
        event.date_from = timezone.now()
        event.save()
        VoxbentoOAuthGrant.objects.update(is_disconnected=True)
        check(None)
        delay.assert_not_called()


def legacy_room(room, *entries):
    modules = [{"type": "livestream.native", "config": {"languageUrls": [{"language": "French"}]}}, *entries]
    room.module_config = modules
    room.save()
    room.refresh_from_db()
    return room


def test_the_booth_count_includes_languages_from_voxbento(synced_room, voxbento):
    in_voxbento(voxbento, synced_room)["target_languages"] = ["es", "fr"]
    stale = interpretation_of(synced_room)
    assert VoxbentoBackend().sync_booths(synced_room.event, stale) == 2


def test_stream_urls_go_into_the_room_as_it_is_now(event, room, grant, voxbento):
    event.settings.set(SETTING_USE_PLUGIN_STREAMS, False)
    legacy_room(room)
    stale = Room.objects.get(pk=room.pk)
    chat = {"type": "chat.native", "config": {"volatile": True}}
    fresh = [{"type": "livestream.native", "config": {"languageUrls": [{"language": "French"}]}}, chat]
    Room.objects.filter(pk=room.pk).update(module_config=fresh)  # saved by an organizer during the sync
    room_sync.sync_room(event, stale)
    room.refresh_from_db()
    assert room.module_config[1] == chat
    assert room.module_config[0]["config"]["languageUrls"][0]["youtube_id"] == "https://vb/fr/whep"


def test_a_room_deleted_in_voxbento_stays_deleted_with_video_room_languages(event, room, grant, voxbento):
    event.settings.set(SETTING_USE_PLUGIN_STREAMS, False)
    legacy_room(room)
    voxbento.rooms.clear()
    sync(room)
    sync(room)
    assert voxbento.rooms == {}

    room.module_config[0]["config"]["languageUrls"].append({"language": "German"})
    room.save()
    assert in_voxbento(voxbento, room)["target_languages"] == ["de", "fr"]


def test_a_late_answer_that_the_room_is_gone_keeps_a_newer_change(synced_room, voxbento):
    voxbento.rooms.clear()
    real_get = room_sync.get_voxbento_room

    def late_answer(event, room_id, **kwargs):
        if not late_answer.done:
            late_answer.done = True
            # German is added while the answer is on its way.
            RoomInterpretation.objects.filter(room=synced_room).update(target_languages=["de", "fr"])
            return None
        return real_get(event, room_id, **kwargs)

    late_answer.done = False
    with patch("interpretation.room_sync.get_voxbento_room", late_answer):
        sync(synced_room)
    assert in_voxbento(voxbento, synced_room)["target_languages"] == ["de", "fr"]
    assert interpretation_of(synced_room).room_enabled is True


def test_a_deleted_event_is_not_made_again_for_a_room_never_synced(event, room, grant, voxbento):
    voxbento.event_exists = False
    with patch("interpretation.backends.voxbento_api.create_voxbento_event") as provision:
        sync(room)
    grant.refresh_from_db()
    assert grant.is_disconnected is True
    provision.assert_not_called()
    assert voxbento.puts == []


def test_a_sync_that_cannot_finish_is_tried_again(synced_room, voxbento):
    with patch("interpretation.room_sync._save", return_value=False):
        assert sync(synced_room) is True


def test_an_older_sync_does_not_undo_a_newer_rename(synced_room, voxbento):
    Room.objects.filter(pk=synced_room.pk).update(name="Alpha")
    real_put = voxbento.put

    def put(url, json, **kwargs):
        if not put.done:
            put.done = True
            # Another sync renames the room to Beta and finishes before this request arrives.
            Room.objects.filter(pk=synced_room.pk).update(name="Beta")
            agreed = interpretation_of(synced_room).voxbento_state["synced"]
            RoomInterpretation.objects.filter(room=synced_room).update(
                voxbento_state={"synced": {**agreed, "name": "Beta"}}
            )
            in_voxbento(voxbento, synced_room)["name"] = "Beta"
        return real_put(url, json, **kwargs)

    put.done = False
    with patch("interpretation.backends.voxbento_api.requests.put", put):
        sync(synced_room)
    synced_room.refresh_from_db()
    assert (str(synced_room.name), in_voxbento(voxbento, synced_room)["name"]) == ("Beta", "Beta")


def test_an_older_voxbento_refuses_to_remove_a_live_language(event, room, grant, voxbento):
    voxbento.can_read_rooms = False
    voxbento.rooms[str(room.pk)] = {"room_id": 501, "name": "Main Stage", "target_languages": ["fr"]}
    voxbento.live = {"fr"}
    RoomInterpretation.objects.bulk_create(
        [RoomInterpretation(room=room, interpreter="voxbento", room_enabled=True, target_languages=["de"])]
    )
    with pytest.raises(ActiveSessionConflict):
        sync(room)


def test_a_repeated_room_webhook_keeps_the_linked_room(event, grant, voxbento):
    voxbento.unlinked[77] = "Workshop"
    tasks.add_room_from_voxbento.run(event.pk, 77, "Workshop")
    room = Room.objects.get(event=event)
    sync(room)
    in_voxbento(voxbento, room)["name"] = "Atelier"
    voxbento.puts.clear()
    tasks.add_room_from_voxbento.run(event.pk, 77, "Workshop")
    assert voxbento.puts == []

    voxbento.rooms.clear()
    tasks.add_room_from_voxbento.run(event.pk, 77, "Workshop")
    assert Room.objects.filter(pk=room.pk).exists()


@pytest.mark.parametrize("restored", [True, False])
def test_a_late_delete_spares_a_restored_room(synced_room, voxbento, restored):
    Room.objects.filter(pk=synced_room.pk).update(deleted=not restored)
    with patch("interpretation.tasks.delete_voxbento_room") as delete:
        tasks._do_sync_single_room_to_voxbento(synced_room.pk, synced_room.event_id, "delete")
    assert delete.called is not restored


def test_a_room_webhook_prefers_the_room_in_use(client, synced_room, voxbento):
    Room.objects.filter(pk=synced_room.pk).update(deleted=True)  # deleted here, still linked
    in_use = Room.objects.create(event=synced_room.event, name="New")
    RoomInterpretation.objects.bulk_create(
        [RoomInterpretation(room=in_use, backend_config={"voxbento_room_id": "501"})]
    )
    voxbento.later.reset_mock()
    webhook(client, synced_room.event, "room.updated", room_id=501)
    voxbento.later.assert_called_once_with(in_use.pk, in_use.event_id, "upsert")


def test_an_answer_for_an_old_connection_keeps_the_new_one(synced_room, voxbento, grant):
    VoxbentoOAuthGrant.objects.filter(pk=grant.pk).update(access_token="new")
    room_sync.mark_disconnected(synced_room.event, False, access_token="token")
    voxbento.token_valid = False
    with pytest.raises(room_sync.VoxbentoReauthorizationRequired):
        room_sync.get_voxbento_room(synced_room.event, synced_room.pk, access_token="token")
    grant.refresh_from_db()
    assert (grant.access_token, grant.is_disconnected, grant.needs_reauth) == ("new", False, False)
