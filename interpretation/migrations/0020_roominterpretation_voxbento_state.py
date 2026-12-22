from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("interpretation", "0019_alter_roominterpretation_interpreter"),
    ]

    operations = [
        migrations.AddField(
            model_name="roominterpretation",
            name="voxbento_state",
            field=models.JSONField(
                blank=True,
                default=dict,
                editable=False,
                help_text="What eventyay and VoxBento last agreed on for this room. See room_sync.py.",
            ),
        ),
        migrations.AddField(
            model_name="voxbentooauthgrant",
            name="voxbento_event_id",
            field=models.CharField(blank=True, default="", editable=False, max_length=64),
        ),
    ]
