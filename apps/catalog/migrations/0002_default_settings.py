from django.db import migrations


def create_settings(apps, schema_editor):
    PlatformSettings = apps.get_model("catalog", "PlatformSettings")
    PlatformSettings.objects.get_or_create(pk=1, defaults={"free_episodes_count": 2})


class Migration(migrations.Migration):
    dependencies = [("catalog", "0001_initial")]

    operations = [migrations.RunPython(create_settings, migrations.RunPython.noop)]
