from __future__ import annotations

from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from eventyay.base.settings import settings_hierarkey

from .backends.susi_credentials import EVENT_SETTINGS_KEYS as SUSI_EVENT_SETTINGS_KEYS
from .backends.voxbento_credentials import (
    EVENT_SETTINGS_KEYS as VOXBENTO_EVENT_SETTINGS_KEYS,
)
from .settings import SETTING_IS_ENABLED, SETTING_USE_PLUGIN_STREAMS, is_interpretation_enabled

PLUGIN_MODULE = "interpretation"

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
from django.db.models.signals import post_delete, post_save, pre_save
from django.utils.timezone import now
from eventyay.base.models import Room
from eventyay.base.services.event import notify_event_change
from eventyay.base.signals import periodic_task
from eventyay.helpers.periodic import minimum_interval
from rest_framework.exceptions import ValidationError

from .models import RoomInterpretation, VoxbentoOAuthGrant
from .room_sync import ActiveSessionConflict, is_sync_paused
from .tasks import _do_sync_single_room_to_voxbento, check_voxbento_connection, sync_single_room_to_voxbento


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


@receiver(periodic_task, dispatch_uid="interpretation_verify_voxbento_webhooks")
def verify_voxbento_webhooks_periodic(sender, **kwargs):
    from django.core.cache import cache

    from .backends.voxbento_api import verify_webhook_subscription

    if not cache.add("interpretation:verify_voxbento_webhooks", True, timeout=300):
        return

    grants = (
        VoxbentoOAuthGrant.objects.select_related("event")
        .filter(is_disconnected=False, needs_reauth=False, webhook_scope_denied=False)
        .exclude(webhook_subscription_id="")
    )
    for grant in grants:
        if PLUGIN_MODULE in grant.event.get_plugins() and is_interpretation_enabled(grant.event):
            verify_webhook_subscription(grant.event)
