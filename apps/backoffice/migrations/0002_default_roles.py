from django.db import migrations

DEFAULT_ROLES = [
    {
        "name": "Administrateur",
        "description": "Accès complet au tableau de bord, à l'équipe et aux rôles.",
        "permissions": [
            "dashboard.view", "analytics.view", "series.view", "series.manage", "transactions.view",
            "reports.export", "users.view", "users.manage", "staff.manage", "roles.manage", "audit.view",
        ],
        "is_system": True,
    },
    {
        "name": "Comptable",
        "description": "Ventes, revenus et export des rapports.",
        "permissions": ["dashboard.view", "transactions.view", "reports.export", "series.view"],
        "is_system": False,
    },
    {
        "name": "Gestionnaire de contenu",
        "description": "Séries (publication) et audience.",
        "permissions": ["dashboard.view", "series.view", "series.manage", "analytics.view"],
        "is_system": False,
    },
    {
        "name": "Support client",
        "description": "Consultation des utilisateurs et de leurs paiements.",
        "permissions": ["dashboard.view", "users.view", "transactions.view"],
        "is_system": False,
    },
]


def create_roles(apps, schema_editor):
    Role = apps.get_model("backoffice", "Role")
    for data in DEFAULT_ROLES:
        Role.objects.get_or_create(name=data["name"], defaults=data)


def remove_roles(apps, schema_editor):
    Role = apps.get_model("backoffice", "Role")
    Role.objects.filter(name__in=[r["name"] for r in DEFAULT_ROLES], members__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("backoffice", "0001_initial")]
    operations = [migrations.RunPython(create_roles, remove_roles)]
