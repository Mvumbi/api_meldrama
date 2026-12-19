import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_account_lockout"),
    ]

    operations = [
        migrations.CreateModel(
            name="SocialAccount",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("provider", models.CharField(choices=[("google", "Google")], max_length=20, verbose_name="fournisseur")),
                ("uid", models.CharField(max_length=255, verbose_name="identifiant chez le fournisseur")),
                ("email", models.EmailField(blank=True, max_length=254, verbose_name="email chez le fournisseur")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="relié le")),
                ("last_login_at", models.DateTimeField(blank=True, null=True, verbose_name="dernière connexion")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="social_accounts", to=settings.AUTH_USER_MODEL)),
            ],
            options={"verbose_name": "compte relié", "verbose_name_plural": "comptes reliés"},
        ),
        migrations.AddConstraint(
            model_name="socialaccount",
            constraint=models.UniqueConstraint(fields=("provider", "uid"), name="unique_social_account"),
        ),
    ]
