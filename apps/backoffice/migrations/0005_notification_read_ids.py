from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("backoffice", "0004_notification_state")]

    operations = [
        migrations.AddField(
            model_name="notificationstate", name="read_ids",
            field=models.JSONField(blank=True, default=list, verbose_name="notifications lues"),
        ),
    ]
