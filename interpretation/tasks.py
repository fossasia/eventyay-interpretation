from __future__ import annotations

import logging

import redis
import requests
from celery import shared_task
from celery.exceptions import MaxRetriesExceededError
from eventyay.base.models import Event, Room

from .backends.voxbento_api import (
    create_voxbento_event,
    delete_voxbento_room,
    is_webhook_subscription_healthy,
    subscribe_to_voxbento_webhooks,
)
from .room_sync import ActiveSessionConflict, is_connection_ended, link_new_room, mark_disconnected, sync_room
from .settings import is_interpretation_enabled

PLUGIN_MODULE = "interpretation"

logger = logging.getLogger(__name__)


def _mark_connection_failure_flags(event_id: int) -> None:
    try:
        from .models import VoxbentoOAuthGrant

        grant = VoxbentoOAuthGrant.objects.filter(event_id=event_id).first()
        if grant:
            update_fields = []
            if not grant.event_provisioned:
                grant.event_provisioning_failed = True
                update_fields.append("event_provisioning_failed")
            if not grant.webhook_subscription_id:
                grant.webhook_subscription_failed = True
                update_fields.append("webhook_subscription_failed")
            if update_fields:
                grant.save(update_fields=update_fields)
    except Exception as err:
        logger.error(f"Failed to update grant failure flags for event {event_id}: {err}")


def _retry_connection(task, exc: Exception, event_id: int) -> None:
    """Retry task with backoff; on exhaustion mark failure flags and re-raise."""
    if task.request.retries >= task.max_retries:
        logger.error(f"Max retries exceeded syncing VoxBento connection for event {event_id}: {exc}")
        _mark_connection_failure_flags(event_id)
        raise exc
    try:
        task.retry(exc=exc)
    except (MaxRetriesExceededError, requests.RequestException, redis.exceptions.LockError):
        logger.error(f"Max retries exceeded syncing VoxBento connection for event {event_id}: {exc}")
        _mark_connection_failure_flags(event_id)
        raise


@shared_task(bind=True, max_retries=5, retry_backoff=True)
def sync_voxbento_connection(self, event_id: int) -> None:
    """
    Background task to sync the VoxBento OAuth connection.
    """
    try:
        event = Event._base_manager.get(pk=event_id)
        grant = getattr(event, "voxbento_oauth_grant", None)
        if not grant:
            return

        # Provision Event
        try:
            create_voxbento_event(event)
        except requests.RequestException as e:
            if (
                isinstance(e, requests.HTTPError)
                and e.response is not None
                and e.response.status_code < 500
                and e.response.status_code not in (408, 429)
            ):
                raise
            _retry_connection(self, e, event_id)

        # Reload grant to ensure we have latest flags
        grant.refresh_from_db()
        if not grant.event_provisioned or grant.event_provisioning_failed:
            logger.error(f"Event provisioning failed for event {event_id}. Halting task chain.")
            _mark_connection_failure_flags(event_id)
            return

        # Subscribe Webhooks
        try:
            subscribe_to_voxbento_webhooks(event)
        except requests.RequestException as e:
            if (
                isinstance(e, requests.HTTPError)
                and e.response is not None
                and e.response.status_code < 500
                and e.response.status_code not in (408, 429)
            ):
                logger.error(f"VoxBento webhook failed {e.response.status_code}: {e.response.text}")
                from .models import VoxbentoOAuthGrant

                VoxbentoOAuthGrant.objects.filter(id=grant.id, webhook_subscription_id__isnull=True).update(
                    webhook_subscription_failed=True
                )
            else:
                _retry_connection(self, e, event_id)

        # Reload grant to ensure we have latest webhook flags
        grant.refresh_from_db()
        if (not grant.webhook_subscription_id and not grant.webhook_scope_denied) or grant.webhook_subscription_failed:
            logger.error(f"Webhook subscription failed for event {event_id}. Halting task chain.")
            _mark_connection_failure_flags(event_id)
            return

        # Bulk Sync Rooms
        sync_all_rooms_to_voxbento.delay(event_id)

    except Event.DoesNotExist:
        logger.warning(f"Event {event_id} does not exist. Cannot sync VoxBento connection.")
        return
    except MaxRetriesExceededError:
        logger.error(f"Max retries exceeded syncing VoxBento connection for event {event_id}")
        _mark_connection_failure_flags(event_id)
    except (requests.RequestException, redis.exceptions.LockError) as e:
        logger.warning(f"Transient error syncing VoxBento connection for event {event_id}: {e}")
        _retry_connection(self, e, event_id)


@shared_task(bind=True, max_retries=5, retry_backoff=True)
def sync_voxbento_event_organizers(self, event_id: int) -> None:
    """Re-send the Eventyay organizer team without re-subscribing webhooks or syncing rooms."""
    try:
        event = Event._base_manager.get(pk=event_id)
    except Event.DoesNotExist:
        logger.warning(f"Event {event_id} does not exist. Cannot sync VoxBento organizers.")
        return

    grant = getattr(event, "voxbento_oauth_grant", None)
    if not grant or grant.is_disconnected or grant.needs_reauth or not grant.event_provisioned:
        return
    if PLUGIN_MODULE not in event.get_plugins() or not is_interpretation_enabled(event):
        return

    try:
        create_voxbento_event(event, mark_provisioning_failed=False)
    except (requests.RequestException, redis.exceptions.LockError) as e:
        if (
            isinstance(e, requests.HTTPError)
            and e.response is not None
            and e.response.status_code < 500
            and e.response.status_code not in (408, 429)
        ):
            logger.error(f"VoxBento organizer sync failed with status {e.response.status_code}")
            return
        logger.warning(f"Could not sync VoxBento organizers for event {event_id}: {e}")
        if self.request.retries >= self.max_retries:
            logger.error(f"Max retries exceeded syncing VoxBento organizers for event {event_id}")
            raise e
        self.retry(exc=e, countdown=10 * 2**self.request.retries)


@shared_task(bind=True, max_retries=5, retry_backoff=True)
def sync_all_rooms_to_voxbento(self, event_id: int) -> None:
    try:
        event = Event._base_manager.get(pk=event_id)
        grant = getattr(event, "voxbento_oauth_grant", None)
        if not grant or grant.event_provisioning_failed:
            return

        rooms = list(event.rooms.filter(deleted=False))
        for room in rooms:
            sync_single_room_to_voxbento.delay(room.id, event.id, "upsert")

    except Exception as e:
        logger.error(f"Failed to bulk sync rooms for event {event_id}: {e}", exc_info=True)


def _do_sync_single_room_to_voxbento(room_id: int, event_id: int, action: str, room_being_saved=None) -> bool:
    """Sync one room now. Returns True when VoxBento could not be reached and the caller should try again.

    ``room_being_saved`` is the room when its new values are not in the database yet.
    """
    try:
        event = Event._base_manager.get(pk=event_id)
        grant = getattr(event, "voxbento_oauth_grant", None)
        if not grant or grant.event_provisioning_failed or grant.is_disconnected or grant.needs_reauth:
            return False

        if action == "delete":
            # A retry may come after the room was restored here. Rows deleted for good are deleted there too.
            if Room.objects.filter(pk=room_id, deleted=False).exists():
                return False
            delete_voxbento_room(event, room_id)
            return False

        room = room_being_saved or Room.objects.get(id=room_id)
        if room.deleted:
            return False
        try:
            if not sync_room(event, room, being_saved=room_being_saved is not None):
                return True
        except ActiveSessionConflict:
            logger.error("VoxBento refused to sync room %s due to active session. Aborting.", room_id)
            grant.room_sync_failed = True
            grant.save(update_fields=["room_sync_failed"])
            raise

        # On success, clear the sync failure flag if it was previously set
        if grant.room_sync_failed:
            grant.room_sync_failed = False
            grant.save(update_fields=["room_sync_failed"])
        return False
    except (Event.DoesNotExist, Room.DoesNotExist):
        if action != "delete":
            logger.warning(f"Entity does not exist for upsert room {room_id}")
        return False
    except requests.RequestException as e:
        logger.warning(f"Request exception when syncing room {room_id}: {e}")
        return True


@shared_task(bind=True, max_retries=5, retry_backoff=True)
def sync_single_room_to_voxbento(self, room_id: int, event_id: int, action: str) -> None:
    try:
        needs_retry = _do_sync_single_room_to_voxbento(room_id, event_id, action)
    except ActiveSessionConflict:
        return
    if needs_retry:
        try:
            # 10 seconds to about 3 minutes. Without a countdown, Celery waits 3 minutes each time.
            self.retry(countdown=10 * 2**self.request.retries)
        except MaxRetriesExceededError:
            logger.error(f"Max retries exceeded syncing room {room_id}")
            try:
                event = Event._base_manager.get(pk=event_id)
                if hasattr(event, "voxbento_oauth_grant"):
                    grant = event.voxbento_oauth_grant
                    grant.room_sync_failed = True
                    grant.save(update_fields=["room_sync_failed"])
            except Event.DoesNotExist:
                pass


@shared_task(bind=True, max_retries=5, retry_backoff=True)
def add_room_from_voxbento(self, event_id: int, voxbento_room_id: int, name: str) -> None:
    """Add a room that was created in VoxBento."""
    try:
        event = Event._base_manager.get(pk=event_id)
        room = link_new_room(event, voxbento_room_id, name)
    except Event.DoesNotExist:
        return
    except requests.RequestException as e:
        logger.warning(f"Could not link VoxBento room {voxbento_room_id} of event {event_id}: {e}")
        self.retry(exc=e, countdown=10 * 2**self.request.retries)
    if room:
        sync_single_room_to_voxbento.delay(room.pk, event_id, "upsert")


@shared_task(bind=True, max_retries=5, retry_backoff=True)
def disconnect_if_ended(self, event_id: int, event_deleted: bool) -> None:
    event = Event._base_manager.filter(pk=event_id).first()
    grant = getattr(event, "voxbento_oauth_grant", None)
    if not grant or grant.is_disconnected:
        return
    try:
        refused_token = is_connection_ended(event)
        if refused_token is not None:
            mark_disconnected(event, event_deleted, access_token=refused_token)
    except requests.RequestException as e:
        self.retry(exc=e, countdown=10 * 2**self.request.retries)


@shared_task
def check_voxbento_connection(event_id: int) -> None:
    """Repair the webhooks and compare all linked rooms, in case a webhook got lost.

    A room made in VoxBento whose room.created webhook got lost is not found here. VoxBento's room list does not
    say which of its rooms are linked, so an organizer adds such a room in eventyay.
    """
    event = Event._base_manager.filter(pk=event_id).first()
    grant = getattr(event, "voxbento_oauth_grant", None)
    if not grant or grant.is_disconnected or grant.needs_reauth or not grant.event_provisioned:
        return
    try:
        if not grant.webhook_scope_denied and not is_webhook_subscription_healthy(event):
            subscribe_to_voxbento_webhooks(event, force=True)
    except requests.RequestException as e:
        logger.warning(f"Could not check the VoxBento webhooks of event {event_id}: {e}")
    sync_all_rooms_to_voxbento.delay(event_id)
