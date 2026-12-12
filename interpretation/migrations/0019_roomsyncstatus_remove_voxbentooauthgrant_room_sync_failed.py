from __future__ import annotations

import django.db.models.deletion
from django.db import migrations, models


def keep_old_failure_flags(apps, schema_editor):
    """The old flag never said which room failed, so mark each of the event's rooms for a re-sync."""
    Grant = apps.get_model("interpretation", "VoxbentoOAuthGrant")
    Room = apps.get_model("base", "Room")
    RoomSyncStatus = apps.get_model("interpretation", "RoomSyncStatus")
    for grant in Grant.objects.filter(room_sync_failed=True):
        for room in Room.objects.filter(event_id=grant.event_id, deleted=False):
            RoomSyncStatus.objects.get_or_create(
                room=room, defaults={"reason": "An earlier sync failed. Retry the sync to check this room."}
            )


class Migration(migrations.Migration):

    dependencies = [
        ("base", "0030_room_is_unscheduled_team_polls_questions"),
        ("interpretation", "0018_roominterpretation_enable_transcription_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="RoomSyncStatus",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("reason", models.CharField(blank=True, max_length=255)),
                ("updated", models.DateTimeField(auto_now=True)),
                (
                    "room",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="voxbento_sync_status",
                        to="base.room",
                    ),
                ),
            ],
            options={
                "verbose_name": "Room sync status",
                "verbose_name_plural": "Room sync statuses",
            },
        ),
        migrations.RunPython(keep_old_failure_flags, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="voxbentooauthgrant",
            name="room_sync_failed",
        ),
    ]
