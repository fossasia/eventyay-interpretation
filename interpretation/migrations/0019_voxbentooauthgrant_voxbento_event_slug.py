import django.db.models
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("interpretation", "0018_roominterpretation_enable_transcription_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="voxbentooauthgrant",
            name="voxbento_event_slug",
            field=django.db.models.CharField(blank=True, max_length=255),
        ),
    ]
