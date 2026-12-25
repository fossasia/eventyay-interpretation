from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
import redis
import requests
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from eventyay.base.models import Event, Organizer, Team

from interpretation import tasks
from interpretation.backends.voxbento_api import create_voxbento_event
from interpretation.models import VoxbentoOAuthGrant

pytestmark = pytest.mark.django_db

User = get_user_model()


def create_event(organizer, slug):
    return Event.objects.create(
        organizer=organizer,
        name=slug,
        slug=slug,
        date_from=timezone.now() + timedelta(days=30),
        currency="USD",
        plugins="interpretation",
    )


def create_team(organizer, *, can_change_event_settings=True, all_events=True):
    return Team.objects.create(
        organizer=organizer,
        name="Sync Team",
        can_change_event_settings=can_change_event_settings,
        all_events=all_events,
    )


def create_user(email, **kwargs):
    return User.objects.create_user(
        email=email,
        password="test",
        fullname=email.split("@", 1)[0],
        locale="en",
        **kwargs,
    )


def reverse_manager(instance, field_name):
    from_field = Team._meta.get_field(field_name)
    return getattr(instance, from_field.remote_field.get_accessor_name())


@pytest.fixture
def organizer_sync():
    with patch("interpretation.signals.sync_voxbento_event_organizers.delay") as delay:
        yield delay


def test_member_changes_queue_after_commit(event, team, user, organizer_sync, django_capture_on_commit_callbacks):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    for action in ("add", "remove", "clear"):
        organizer_sync.reset_mock()
        member = create_user(f"{action}-member@example.com")
        if action != "add":
            with django_capture_on_commit_callbacks(execute=True):
                team.members.add(member)
            organizer_sync.reset_mock()

        manager = team.members
        with django_capture_on_commit_callbacks(execute=True):
            if action == "add":
                manager.add(member)
            elif action == "remove":
                manager.remove(member)
            else:
                manager.clear()
            organizer_sync.assert_not_called()

        organizer_sync.assert_called_once_with(event.pk)

    for action in ("add", "remove", "clear"):
        organizer_sync.reset_mock()
        member = create_user(f"reverse-{action}@example.com")
        if action == "add":
            reverse_members = reverse_manager(member, "members")
        else:
            with django_capture_on_commit_callbacks(execute=True):
                team.members.add(member)
            organizer_sync.reset_mock()
            reverse_members = reverse_manager(member, "members")

        with django_capture_on_commit_callbacks(execute=True):
            if action == "add":
                reverse_members.add(team)
            elif action == "remove":
                reverse_members.remove(team)
            else:
                reverse_members.clear()
            organizer_sync.assert_not_called()

        organizer_sync.assert_called_once_with(event.pk)


@pytest.mark.parametrize(("before", "after"), [(False, True), (True, False)])
def test_permission_changes_sync_old_or_new_coverage(
    event, organizer, before, after, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer, can_change_event_settings=before)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    team.can_change_event_settings = after

    with django_capture_on_commit_callbacks(execute=True):
        team.save(update_fields=["can_change_event_settings"])

    organizer_sync.assert_called_once_with(event.pk)


def test_saving_unrelated_or_unchanged_team_fields_does_not_queue(
    event, organizer, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)

    with django_capture_on_commit_callbacks(execute=True):
        team.name = "Renamed"
        team.save(update_fields=["name"])
        team.save(update_fields=["can_change_event_settings"])

    organizer_sync.assert_not_called()


@pytest.mark.parametrize("all_events", [True, False])
def test_all_events_changes_sync_union_of_previous_and_new_scope(
    event, organizer, all_events, organizer_sync, django_capture_on_commit_callbacks
):
    other_event = create_event(organizer, "second-event")
    team = create_team(organizer, all_events=not all_events)
    team.limit_events.add(event)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    VoxbentoOAuthGrant.objects.create(event=other_event, access_token="token", event_provisioned=True)
    team.all_events = all_events

    with django_capture_on_commit_callbacks(execute=True):
        team.save(update_fields=["all_events"])

    assert {call.args[0] for call in organizer_sync.call_args_list} == {event.pk, other_event.pk}


def test_forward_member_change_uses_persisted_team_scope(
    event, organizer, user, organizer_sync, django_capture_on_commit_callbacks
):
    other_event = create_event(organizer, "second-event")
    team = create_team(organizer, all_events=False)
    team.limit_events.add(event)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    VoxbentoOAuthGrant.objects.create(event=other_event, access_token="token", event_provisioned=True)
    team.all_events = True

    with django_capture_on_commit_callbacks(execute=True):
        team.members.add(user)

    assert {call.args[0] for call in organizer_sync.call_args_list} == {event.pk}


def test_forward_limit_event_change_uses_persisted_team_scope(
    event, organizer, organizer_sync, django_capture_on_commit_callbacks
):
    other_event = create_event(organizer, "second-event")
    team = create_team(organizer, all_events=False)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    VoxbentoOAuthGrant.objects.create(event=other_event, access_token="token", event_provisioned=True)
    team.all_events = True

    with django_capture_on_commit_callbacks(execute=True):
        team.limit_events.add(event)

    assert {call.args[0] for call in organizer_sync.call_args_list} == {event.pk}


@pytest.mark.parametrize("update_fields", [["organizer"], ["organizer_id"]])
def test_team_organizer_reassignment_syncs_old_and_new_organizers(
    event, organizer, update_fields, organizer_sync, django_capture_on_commit_callbacks
):
    new_organizer = Organizer.objects.create(name="Second Organizer", slug="second-org")
    new_event = create_event(new_organizer, "second-organizer-event")
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    VoxbentoOAuthGrant.objects.create(event=new_event, access_token="token", event_provisioned=True)
    team.organizer = new_organizer

    with django_capture_on_commit_callbacks(execute=True):
        team.save(update_fields=update_fields)

    assert {call.args[0] for call in organizer_sync.call_args_list} == {event.pk, new_event.pk}


@pytest.mark.parametrize(
    ("action", "reverse"),
    [
        ("add", False),
        ("add", True),
        ("remove", False),
        ("remove", True),
        ("clear", False),
        ("clear", True),
    ],
)
def test_limit_event_changes_queue_for_each_direction(
    event, organizer, action, reverse, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer, all_events=False)
    if action != "add":
        team.limit_events.add(event)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    manager = reverse_manager(event, "limit_events") if reverse else team.limit_events

    with django_capture_on_commit_callbacks(execute=True):
        if action == "add":
            manager.add(team if reverse else event)
        elif action == "remove":
            manager.remove(team if reverse else event)
        else:
            manager.clear()

    organizer_sync.assert_called_once_with(event.pk)


def test_team_delete_syncs_its_connected_events(event, organizer, organizer_sync, django_capture_on_commit_callbacks):
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)

    with django_capture_on_commit_callbacks(execute=True):
        team.delete()

    organizer_sync.assert_called_once_with(event.pk)


def test_unconnected_events_and_unrelated_team_changes_are_skipped(
    event, organizer, user, organizer_sync, django_capture_on_commit_callbacks
):
    other_event = create_event(organizer, "unconnected-event")
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    team.members.add(user)
    organizer_sync.reset_mock()

    new_member = create_user("new@example.com")
    with django_capture_on_commit_callbacks(execute=True):
        team.members.add(new_member)
    organizer_sync.assert_called_once_with(event.pk)
    assert other_event.pk not in {call.args[0] for call in organizer_sync.call_args_list}

    organizer_sync.reset_mock()
    unrelated = create_team(organizer, can_change_event_settings=False)
    with django_capture_on_commit_callbacks(execute=True):
        unrelated.members.add(new_member)
        unrelated.name = "Renamed"
        unrelated.save(update_fields=["name"])
    organizer_sync.assert_not_called()


def test_limit_events_are_ignored_when_team_covers_all_events(
    event, organizer, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer, all_events=True)

    with django_capture_on_commit_callbacks(execute=True):
        team.limit_events.add(event)

    organizer_sync.assert_not_called()


def test_disconnected_grants_are_not_queued(event, organizer, user, organizer_sync, django_capture_on_commit_callbacks):
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True, is_disconnected=True)

    with django_capture_on_commit_callbacks(execute=True):
        team.members.add(user)

    organizer_sync.assert_not_called()


def test_unprovisioned_grants_are_skipped_by_signal_and_task(
    event, organizer, user, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=False)

    with django_capture_on_commit_callbacks(execute=True):
        team.members.add(user)

    organizer_sync.assert_not_called()
    with patch("interpretation.tasks.create_voxbento_event") as provision:
        tasks.sync_voxbento_event_organizers.run(event.pk)
    provision.assert_not_called()


def test_broker_error_does_not_abort_commit_callbacks(event, team, organizer_sync, django_capture_on_commit_callbacks):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    organizer_sync.side_effect = RuntimeError("broker unavailable")
    subsequent_callback = Mock()
    new_member = create_user("broker-test@example.com")

    with django_capture_on_commit_callbacks(execute=True):
        team.members.add(new_member)
        transaction.on_commit(subsequent_callback)

    organizer_sync.assert_called_once_with(event.pk)
    subsequent_callback.assert_called_once_with()


def test_inactive_plugin_events_are_not_queued(
    event, organizer, user, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    event.plugins = ""
    event.save(update_fields=["plugins"])

    with django_capture_on_commit_callbacks(execute=True):
        team.members.add(user)

    organizer_sync.assert_not_called()


def test_disabled_interpretation_events_are_not_queued(
    event, organizer, user, organizer_sync, django_capture_on_commit_callbacks
):
    team = create_team(organizer)
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)

    with (
        patch("interpretation.signals.is_interpretation_enabled", return_value=False),
        django_capture_on_commit_callbacks(execute=True),
    ):
        team.members.add(user)

    organizer_sync.assert_not_called()


def test_organizer_task_skips_when_plugin_is_inactive(event):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    event.plugins = ""
    event.save(update_fields=["plugins"])

    with patch("interpretation.tasks.create_voxbento_event") as provision:
        tasks.sync_voxbento_event_organizers.run(event.pk)

    provision.assert_not_called()


def test_organizer_task_skips_when_interpretation_is_disabled(event):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)

    with (
        patch("interpretation.tasks.is_interpretation_enabled", return_value=False),
        patch("interpretation.tasks.create_voxbento_event") as provision,
    ):
        tasks.sync_voxbento_event_organizers.run(event.pk)

    provision.assert_not_called()


def test_organizer_task_only_reuses_event_provisioning(event):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)

    with (
        patch("interpretation.tasks.create_voxbento_event") as provision,
        patch("interpretation.tasks.subscribe_to_voxbento_webhooks") as subscribe,
        patch("interpretation.tasks.sync_all_rooms_to_voxbento.delay") as sync_rooms,
    ):
        tasks.sync_voxbento_event_organizers.run(event.pk)

    provision.assert_called_once_with(event, mark_provisioning_failed=False)
    subscribe.assert_not_called()
    sync_rooms.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        requests.HTTPError(response=Mock(status_code=500, text="server error")),
        requests.ConnectionError("connection failed"),
        redis.exceptions.LockError("lock failed"),
    ],
)
def test_organizer_task_retries_transient_errors(event, error):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    task = tasks.sync_voxbento_event_organizers
    task.push_request(retries=2)

    try:
        with (
            patch("interpretation.tasks.create_voxbento_event", side_effect=error),
            patch.object(task, "retry") as retry,
        ):
            task.run(event.pk)

        retry.assert_called_once_with(exc=error, countdown=40)
    finally:
        task.pop_request()


def test_organizer_task_does_not_retry_non_retryable_http_errors(event):
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    error = requests.HTTPError(response=Mock(status_code=400, text="bad request"))

    with (
        patch("interpretation.tasks.create_voxbento_event", side_effect=error),
        patch.object(tasks.sync_voxbento_event_organizers, "retry") as retry,
    ):
        tasks.sync_voxbento_event_organizers.run(event.pk)

    retry.assert_not_called()


def test_non_retryable_organizer_error_does_not_mark_provisioning_failed(event):
    grant = VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    response = Mock(status_code=400)
    response.raise_for_status.side_effect = requests.HTTPError(response=response)

    with (
        patch(
            "interpretation.backends.voxbento_api.get_voxbento_base_url",
            return_value="https://voxbento.test",
        ),
        patch("interpretation.backends.voxbento_api.get_valid_access_token", return_value="access-token"),
        patch("interpretation.backends.voxbento_api.requests.post", return_value=response),
        patch.object(tasks.sync_voxbento_event_organizers, "retry") as retry,
    ):
        tasks.sync_voxbento_event_organizers.run(event.pk)

    grant.refresh_from_db()
    assert grant.event_provisioned
    assert not grant.event_provisioning_failed
    retry.assert_not_called()


def test_organizer_task_handles_retry_exhaustion(event):
    grant = VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)
    error = requests.ConnectionError("connection failed")
    task = tasks.sync_voxbento_event_organizers
    task.push_request(retries=task.max_retries)

    try:
        with (
            patch("interpretation.tasks.create_voxbento_event", side_effect=error),
            patch.object(task, "retry") as retry,
            pytest.raises(requests.ConnectionError, match="connection failed"),
        ):
            task.run(event.pk)

        retry.assert_not_called()
    finally:
        task.pop_request()

    grant.refresh_from_db()
    assert not grant.event_provisioning_failed
    assert not grant.webhook_subscription_failed


def test_provisioning_sends_deduplicated_active_team_emails(event, team, user):
    another = create_user("Organizer@Example.com")
    inactive = create_user("inactive@example.com", is_active=False)
    no_email = create_user("")
    team.members.add(another, inactive, no_email)
    duplicate_team = create_team(event.organizer)
    duplicate_team.members.add(user, another)
    restricted_team = create_team(event.organizer, can_change_event_settings=False)
    restricted_team.members.add(create_user("restricted@example.com"))
    scoped_event = create_event(event.organizer, "scoped-event")
    scoped_team = create_team(event.organizer, all_events=False)
    scoped_team.limit_events.add(scoped_event)
    scoped_team.members.add(create_user("scoped@example.com"))
    VoxbentoOAuthGrant.objects.create(event=event, access_token="token", event_provisioned=True)

    response = Mock(status_code=201)
    response.json.return_value = {"id": "voxbento-event"}
    with (
        patch("interpretation.backends.voxbento_api.get_voxbento_base_url", return_value="https://voxbento.test"),
        patch("interpretation.backends.voxbento_api.get_valid_access_token", return_value="access-token"),
        patch("interpretation.backends.voxbento_api.requests.post", return_value=response) as post,
    ):
        create_voxbento_event(event)

    payload = post.call_args.kwargs["json"]
    assert set(payload["organizer_emails"]) == {user.email.lower().strip(), another.email.lower().strip()}
