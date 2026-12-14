from django.db import migrations


def add_pricing_permission(apps, schema_editor):
    """Le rôle Administrateur (système) reçoit la nouvelle permission « tarifs »."""
    Role = apps.get_model("backoffice", "Role")
    for role in Role.objects.filter(is_system=True, name="Administrateur"):
        codes = list(role.permissions or [])
        if "pricing.manage" not in codes:
            codes.append("pricing.manage")
            role.permissions = codes
            role.save(update_fields=["permissions"])


def remove_pricing_permission(apps, schema_editor):
    Role = apps.get_model("backoffice", "Role")
    for role in Role.objects.all():
        codes = [c for c in (role.permissions or []) if c != "pricing.manage"]
        if codes != role.permissions:
            role.permissions = codes
            role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [("backoffice", "0002_default_roles")]

    operations = [migrations.RunPython(add_pricing_permission, remove_pricing_permission)]
