"""Catalogue des permissions du tableau de bord.

Chaque rôle reçoit une liste de ces codes. Un code inconnu est ignoré : on ne peut pas
inventer une permission depuis l'API.
"""

PERMISSIONS = [
    # (code, libellé, groupe)
    ("dashboard.view", "Voir le tableau de bord (chiffres clés)", "Tableau de bord"),
    ("analytics.view", "Voir l'audience : visiteurs, pays, villes, appareils", "Audience"),
    ("series.view", "Voir les séries et leurs statistiques", "Séries"),
    ("series.manage", "Créer et modifier les séries et épisodes, envoyer les vidéos, publier", "Séries"),
    ("transactions.view", "Voir les ventes, transactions et revenus", "Ventes"),
    ("reports.export", "Exporter les rapports (PDF, CSV)", "Ventes"),
    ("pricing.manage", "Modifier les prix des abonnements et le taux de change", "Ventes"),
    ("payments.manage", "Gérer les pays et opérateurs Mobile Money, voir les journaux des prestataires", "Ventes"),
    ("users.view", "Voir les utilisateurs inscrits", "Utilisateurs"),
    ("subscriptions.manage", "Offrir ou retirer l'accès Premium à un utilisateur", "Utilisateurs"),
    ("users.manage", "Activer, désactiver, débloquer ou verrouiller des comptes, supprimer les inscriptions robots", "Utilisateurs"),
    ("staff.manage", "Créer des membres de l'équipe et leur attribuer un rôle", "Équipe"),
    ("roles.manage", "Créer, modifier et supprimer des rôles", "Équipe"),
    ("audit.view", "Voir le journal des actions de l'équipe", "Équipe"),
]

ALL_CODES = frozenset(code for code, _label, _group in PERMISSIONS)


def clean_codes(codes) -> list[str]:
    """Garde uniquement les codes connus, sans doublon, dans l'ordre du catalogue."""
    wanted = {str(c) for c in (codes or [])}
    return [code for code, _label, _group in PERMISSIONS if code in wanted]


def catalog_as_list():
    return [{"code": code, "label": label, "group": group} for code, label, group in PERMISSIONS]
