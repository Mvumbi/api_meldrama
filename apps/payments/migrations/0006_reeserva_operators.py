"""Pays et opérateurs Mobile Money couverts par Reeserva qui manquaient (Tchad, Moov Gabon/Mali, Wave Mali,
Afrimoney RDC). Ajout uniquement : les pays et opérateurs existants (modifiés dans l'admin) ne sont pas touchés.
"""

from django.db import migrations

# (code pays, nom, indicatif, devise, chiffres, ordre, [(code, nom, préfixes, couleur)])
ADDITIONS = [
    ("TD", "Tchad", "+235", "XAF", 8, 12, [
        ("airtel", "Airtel Money", "", "#E40000"),
        ("moov", "Moov Money", "", "#0066B3"),
    ]),
    ("GA", "Gabon", "+241", "XAF", 8, 4, [("moov", "Moov Money", "", "#0066B3")]),
    ("ML", "Mali", "+223", "XOF", 8, 9, [
        ("moov", "Moov Money", "", "#0066B3"),
        ("wave", "Wave", "", "#1DC8FF"),
    ]),
    ("CD", "RD Congo", "+243", "CDF", 9, 2, [("afrimoney", "Afrimoney", "", "#F7941D")]),
]


def add(apps, schema_editor):
    Country = apps.get_model("payments", "Country")
    Operator = apps.get_model("payments", "Operator")
    for code, name, dial, currency, digits, order, operators in ADDITIONS:
        country, _ = Country.objects.get_or_create(
            code=code,
            defaults=dict(name=name, dial_code=dial, currency=currency, phone_digits=digits, order=order),
        )
        start = Operator.objects.filter(country=country).count()
        for i, (op_code, op_name, prefixes, color) in enumerate(operators):
            Operator.objects.get_or_create(
                country=country, code=op_code,
                defaults=dict(name=op_name, prefixes=prefixes, color=color, is_active=True, order=start + i),
            )


def remove(apps, schema_editor):
    Operator = apps.get_model("payments", "Operator")
    for code, *_rest, operators in ADDITIONS:
        Operator.objects.filter(country__code=code, code__in=[op[0] for op in operators], transactions__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("payments", "0005_monerails")]
    operations = [migrations.RunPython(add, remove)]
