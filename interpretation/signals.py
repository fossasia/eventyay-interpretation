from __future__ import annotations

import logging

from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from eventyay.base.settings import settings_hierarkey

from .backends.susi_credentials import EVENT_SETTINGS_KEYS as SUSI_EVENT_SETTINGS_KEYS
from .backends.voxbento_credentials import (
    EVENT_SETTINGS_KEYS as VOXBENTO_EVENT_SETTINGS_KEYS,
)
from .settings import SETTING_IS_ENABLED, SETTING_USE_PLUGIN_STREAMS, is_interpretation_enabled

PLUGIN_MODULE = "interpretation"
logger = logging.getLogger(__name__)

settings_hierarkey.add_default(SETTING_IS_ENABLED, True, bool)
settings_hierarkey.add_default(SETTING_USE_PLUGIN_STREAMS, False, bool)
for _key in SUSI_EVENT_SETTINGS_KEYS:
    settings_hierarkey.add_default(_key, "", str)
for _key in VOXBENTO_EVENT_SETTINGS_KEYS:
    settings_hierarkey.add_default(_key, "", str)


from collections import OrderedDict

from django import forms
from eventyay.base.forms import SecretKeySettingsField
from eventyay.base.signals import register_global_settings


@receiver(register_global_settings, dispatch_uid="interpretation_global_settings")
def register_voxbento_global_settings(sender, **kwargs):
    return OrderedDict(
        [
            (
                "voxbento_base_url",
                forms.URLField(
                    label=_("VoxBento Base URL"),
                    required=False,
                    help_text=_("The base URL of your VoxBento deployment (e.g. https://voxbento.example.com)."),
                    widget=forms.URLInput(attrs={"placeholder": "https://voxbento.example.com"}),
                ),
            ),
            (
                "voxbento_client_id",
                forms.CharField(
                    label=_("VoxBento Client ID"),
                    required=False,
                    help_text=_("The OAuth Client ID obtained from the VoxBento Developer Dashboard."),
                ),
            ),
            (
                "voxbento_client_secret",
                SecretKeySettingsField(
                    label=_("VoxBento Client Secret"),
                    required=False,
                    help_text=_("The OAuth Client Secret obtained from the VoxBento Developer Dashboard."),
                ),
            ),
        ]
    )


import inspect
import threading
from datetime import timedelta

from asgiref.sync import async_to_sync
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.utils.timezone import now
from eventyay.base.models import Event, Room, Team
from eventyay.base.services.event import notify_event_change
from eventyay.base.signals import periodic_task
from eventyay.helpers.periodic import minimum_interval
from rest_framework.exceptions import ValidationError

from .models import RoomInterpretation, VoxbentoOAuthGrant
from .room_sync import ActiveSessionConflict, is_sync_paused
from .tasks import (
    _do_sync_single_room_to_voxbento,
    check_voxbento_connection,
    sync_single_room_to_voxbento,
    sync_voxbento_event_organizers,
)


def _team_event_ids(team, can_change_event_settings=None, all_events=None, organizer_id=None) -> set[int]:
    can_change = team.can_change_event_settings if can_change_event_settings is None else can_change_event_settings
    if not can_change:
        return set()

    organizer_id = team.organizer_id if organizer_id is None else organizer_id
    includes_all_events = team.all_events if all_events is None else all_events
    events = Event._base_manager.filter(organizer_id=organizer_id)
    if not includes_all_events:
        events = events.filter(pk__in=team.limit_events.values("pk"))
    return set(events.values_list("pk", flat=True))


def _team_event_ids_for_ids(team_ids) -> set[int]:
    event_ids = set()
    teams = Team._base_manager.filter(pk__in=team_ids, can_change_event_settings=True).distinct()
    for team in teams:
        event_ids.update(_team_event_ids(team))
    return event_ids


def _queue_voxbento_organizer_sync(event_ids) -> None:
    event_ids = set(event_ids)
    if not event_ids:
        return

    grants = VoxbentoOAuthGrant.objects.filter(
        event_id__in=event_ids,
        is_disconnected=False,
        needs_reauth=False,
        event_provisioned=True,
    ).select_related("event")
    connected_event_ids = sorted(
        grant.event_id
        for grant in grants
        if PLUGIN_MODULE in grant.event.get_plugins() and is_interpretation_enabled(grant.event)
    )
    for event_id in connected_event_ids:
        transaction.on_commit(lambda event_id=event_id: _enqueue_voxbento_organizer_sync(event_id))


def _enqueue_voxbento_organizer_sync(event_id: int) -> None:
    try:
        sync_voxbento_event_organizers.delay(event_id)
    except Exception:
        logger.exception("Could not queue VoxBento organizer sync for event %s", event_id)


@receiver(pre_save, sender=Team, dispatch_uid="interpretation_team_pre_save")
def team_pre_save(sender, instance, raw=False, update_fields=None, **kwargs):
    instance.__dict__.pop("_interpretation_previous_event_ids", None)
    if raw:
        return
    if not instance.pk:
        return

    previous = (
        Team._base_manager.filter(pk=instance.pk)
        .values("can_change_event_settings", "all_events", "organizer_id")
        .first()
    )
    if not previous:
        return

    changes_scope = update_fields is None or "all_events" in update_fields
    changes_permission = update_fields is None or "can_change_event_settings" in update_fields
    changes_organizer = update_fields is None or bool({"organizer", "organizer_id"} & update_fields)
    current_all_events = instance.all_events if changes_scope else previous["all_events"]
    current_can_change = (
        instance.can_change_event_settings if changes_permission else previous["can_change_event_settings"]
    )
    current_organizer_id = instance.organizer_id if changes_organizer else previous["organizer_id"]
    if (
        previous["can_change_event_settings"] == current_can_change
        and previous["all_events"] == current_all_events
        and previous["organizer_id"] == current_organizer_id
    ):
        return

    instance._interpretation_previous_event_ids = _team_event_ids(
        instance,
        can_change_event_settings=previous["can_change_event_settings"],
        all_events=previous["all_events"],
        organizer_id=previous["organizer_id"],
    )


@receiver(post_save, sender=Team, dispatch_uid="interpretation_team_post_save")
def team_post_save(sender, instance, raw=False, **kwargs):
    if raw:
        return
    previous_event_ids = getattr(instance, "_interpretation_previous_event_ids", None)
    if previous_event_ids is None:
        return

    del instance._interpretation_previous_event_ids
    current_team = Team._base_manager.get(pk=instance.pk)
    _queue_voxbento_organizer_sync(previous_event_ids | _team_event_ids(current_team))


@receiver(pre_delete, sender=Team, dispatch_uid="interpretation_team_pre_delete")
def team_pre_delete(sender, instance, **kwargs):
    instance._interpretation_deleted_event_ids = _team_event_ids(instance)


@receiver(post_delete, sender=Team, dispatch_uid="interpretation_team_post_delete")
def team_post_delete(sender, instance, **kwargs):
    event_ids = instance.__dict__.pop("_interpretation_deleted_event_ids", set())
    _queue_voxbento_organizer_sync(event_ids)


@receiver(m2m_changed, sender=Team.members.through, dispatch_uid="interpretation_team_members_changed")
def team_members_changed(sender, instance, action, reverse, pk_set, **kwargs):
    if action == "pre_clear":
        if reverse:
            teams = Team._base_manager.filter(members=instance, can_change_event_settings=True)
            instance._interpretation_member_clear_event_ids = _team_event_ids_for_ids(
                teams.values_list("pk", flat=True)
            )
        else:
            instance._interpretation_member_clear_event_ids = _team_event_ids(instance)
        return

    if action == "post_clear":
        event_ids = getattr(instance, "_interpretation_member_clear_event_ids", set())
        if hasattr(instance, "_interpretation_member_clear_event_ids"):
            del instance._interpretation_member_clear_event_ids
        _queue_voxbento_organizer_sync(event_ids)
        return

    if action in ("post_add", "post_remove"):
        if not pk_set:
            return
        if reverse:
            _queue_voxbento_organizer_sync(_team_event_ids_for_ids(pk_set))
        else:
            _queue_voxbento_organizer_sync(_team_event_ids_for_ids({instance.pk}))


@receiver(m2m_changed, sender=Team.limit_events.through, dispatch_uid="interpretation_team_limit_events_changed")
def team_limit_events_changed(sender, instance, action, reverse, pk_set, **kwargs):
    if action == "pre_clear":
        if reverse:
            teams = Team._base_manager.filter(
                limit_events=instance,
                organizer_id=instance.organizer_id,
                can_change_event_settings=True,
                all_events=False,
            )
            event_ids = {instance.pk} if teams.exists() else set()
        elif instance.can_change_event_settings and not instance.all_events:
            event_ids = _team_event_ids(instance)
        else:
            event_ids = set()
        instance._interpretation_limit_events_clear_event_ids = event_ids
        return

    if action == "post_clear":
        event_ids = getattr(instance, "_interpretation_limit_events_clear_event_ids", set())
        if hasattr(instance, "_interpretation_limit_events_clear_event_ids"):
            del instance._interpretation_limit_events_clear_event_ids
        _queue_voxbento_organizer_sync(event_ids)
        return

    if action not in ("post_add", "post_remove"):
        return
    if not pk_set:
        return

    if reverse:
        teams = Team._base_manager.filter(
            pk__in=pk_set or set(),
            organizer_id=instance.organizer_id,
            can_change_event_settings=True,
            all_events=False,
        )
        event_ids = {instance.pk} if teams.exists() else set()
    else:
        team = Team._base_manager.filter(pk=instance.pk).first()
        if team is None:
            return
        if team.can_change_event_settings and not team.all_events:
            event_ids = set(
                Event._base_manager.filter(
                    pk__in=pk_set,
                    organizer_id=team.organizer_id,
                ).values_list("pk", flat=True)
            )
        else:
            event_ids = set()
    _queue_voxbento_organizer_sync(event_ids)


def _raise_appropriate_exception(msg: str, event_id: int = None):
    short_msg = msg or "Booth is currently live. Refresh to restore."

    if event_id is not None:
        threading.Timer(1.0, lambda: async_to_sync(notify_event_change)(event_id)).start()

    try:
        from eventyay.features.live.exceptions import ConsumerException

        for frame_record in inspect.stack():
            if "channels/db.py" in frame_record.filename:
                raise ConsumerException(short_msg, short_msg)
    except ImportError:
        pass

    raise ValidationError({"module_config": [short_msg]})


def _sync_now(room, being_saved: bool = False) -> None:
    """Sync while the organizer waits, so that a refused change can be shown. Try again later if VoxBento is down."""
    room_id, event_id = room.pk, room.event_id
    try:
        needs_retry = _do_sync_single_room_to_voxbento(
            room_id, event_id, "upsert", room_being_saved=room if being_saved else None
        )
    except ActiveSessionConflict as e:
        _raise_appropriate_exception(str(e), event_id)
    if needs_retry:
        transaction.on_commit(lambda: sync_single_room_to_voxbento.delay(room_id, event_id, "upsert"))


@receiver(post_save, sender=RoomInterpretation, dispatch_uid="interpretation_room_interp_post_save")
def room_interpretation_post_save(sender, instance, created, **kwargs):
    if is_sync_paused() or PLUGIN_MODULE not in instance.room.event.get_plugins():
        return
    if not is_interpretation_enabled(instance.room.event):
        return
    _sync_now(instance.room)
    # The sync may have taken over changes from VoxBento. Callers show this instance or save it again.
    instance.refresh_from_db()


@receiver(pre_save, sender=Room, dispatch_uid="interpretation_room_pre_save")
def room_pre_save(sender, instance, **kwargs):
    instance._was_deleted = False
    if is_sync_paused() or not instance.pk:
        # New rooms are handled in post_save
        return
    if PLUGIN_MODULE not in instance.event.get_plugins() or not is_interpretation_enabled(instance.event):
        return
    instance._was_deleted = Room.objects.filter(pk=instance.pk, deleted=True).exists()
    if not instance.deleted and not instance._was_deleted:
        _sync_now(instance, being_saved=True)


@receiver(post_save, sender=Room, dispatch_uid="interpretation_room_post_save")
def room_post_save(sender, instance, created, **kwargs):
    was_deleted = getattr(instance, "_was_deleted", False)
    if is_sync_paused() or not (created or instance.deleted != was_deleted):
        return
    if PLUGIN_MODULE not in instance.event.get_plugins() or not is_interpretation_enabled(instance.event):
        return

    room_id, event_id = instance.pk, instance.event_id
    action = "delete" if instance.deleted else "upsert"
    if instance.deleted:
        RoomInterpretation.objects.filter(room_id=room_id).update(voxbento_state={})
    transaction.on_commit(lambda: sync_single_room_to_voxbento.delay(room_id, event_id, action))


@receiver(post_delete, sender=Room, dispatch_uid="interpretation_room_post_delete")
def room_post_delete(sender, instance, **kwargs):
    if is_sync_paused() or PLUGIN_MODULE not in instance.event.get_plugins():
        return

    room_id = instance.id
    event_id = instance.event_id
    transaction.on_commit(lambda: sync_single_room_to_voxbento.delay(room_id, event_id, "delete"))


@receiver(periodic_task, dispatch_uid="interpretation_check_voxbento_connections")
@minimum_interval(minutes_after_success=10)
def check_voxbento_connections(sender, **kwargs):
    """Find changes whose webhook got lost, for example while eventyay was down."""
    yesterday = now() - timedelta(days=1)
    grants = VoxbentoOAuthGrant.objects.filter(is_disconnected=False, needs_reauth=False, event_provisioned=True)
    current = grants.filter(Q(event__date_to__gte=yesterday) | Q(event__date_to=None, event__date_from__gte=yesterday))
    for grant in current.select_related("event"):
        if PLUGIN_MODULE in grant.event.get_plugins() and is_interpretation_enabled(grant.event):
            check_voxbento_connection.delay(grant.event_id)
