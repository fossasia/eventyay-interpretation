from __future__ import annotations

import django.db.models
from django.db import migrations


def populate_legacy_voxbento_slugs(apps, schema_editor):
    grant_model = apps.get_model("interpretation", "VoxbentoOAuthGrant")
    for grant in grant_model.objects.filter(voxbento_event_slug="").select_related("event").iterator():
        grant.voxbento_event_slug = grant.event.slug
        grant.save(update_fields=["voxbento_event_slug"])


class Migration(migrations.Migration):
    dependencies = [
        ("interpretation", "0020_roominterpretation_voxbento_state"),
    ]

    operations = [
        migrations.AddField(
            model_name="voxbentooauthgrant",
            name="voxbento_event_slug",
            field=django.db.models.CharField(
                blank=True,
                db_default="",
                db_index=True,
                default="",
                max_length=255,
            ),
        ),
        migrations.RunPython(populate_legacy_voxbento_slugs, migrations.RunPython.noop),
    ]
