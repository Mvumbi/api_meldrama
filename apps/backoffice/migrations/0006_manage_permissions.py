from django.db import migrations

NEW = ["payments.manage", "subscriptions.manage"]


def add(apps, schema_editor):
    """Le rôle Administrateur (système) reçoit les nouvelles permissions (paiements, abonnements)."""
    Role = apps.get_model("backoffice", "Role")
    for role in Role.objects.filter(is_system=True, name="Administrateur"):
        codes = list(role.permissions or [])
        missing = [c for c in NEW if c not in codes]
        if missing:
            role.permissions = codes + missing
            role.save(update_fields=["permissions"])


def remove(apps, schema_editor):
    Role = apps.get_model("backoffice", "Role")
    for role in Role.objects.all():
        codes = [c for c in (role.permissions or []) if c not in NEW]
        if codes != role.permissions:
            role.permissions = codes
            role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [("backoffice", "0005_notification_read_ids")]
    operations = [migrations.RunPython(add, remove)]
