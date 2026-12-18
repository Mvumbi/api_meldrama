from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0002_email_verification")]

    operations = [
        migrations.AddField(
            model_name="user", name="failed_login_attempts",
            field=models.PositiveSmallIntegerField(default=0, verbose_name="échecs de connexion"),
        ),
        migrations.AddField(
            model_name="user", name="login_locked_until",
            field=models.DateTimeField(blank=True, null=True, verbose_name="bloqué jusqu'au"),
        ),
        migrations.AddField(
            model_name="user", name="lockout_count",
            field=models.PositiveSmallIntegerField(default=0, verbose_name="blocages d'affilée"),
        ),
        migrations.AddField(
            model_name="user", name="locked_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True, verbose_name="compte verrouillé le"),
        ),
        migrations.AddField(
            model_name="user", name="lock_reason",
            field=models.CharField(blank=True, max_length=200, verbose_name="motif du verrouillage"),
        ),
    ]
