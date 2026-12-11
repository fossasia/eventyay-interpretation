import django.db.models.deletion
from django.db import migrations, models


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
        migrations.RemoveField(
            model_name="voxbentooauthgrant",
            name="room_sync_failed",
        ),
    ]
