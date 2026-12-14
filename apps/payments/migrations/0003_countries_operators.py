"""Pays et opérateurs Mobile Money couverts via GeniusPay (PawaPay, PaiementPro, Wave).

Préfixes = débuts de numéro après l'indicatif. Ils servent à reconnaître l'opérateur et à refuser
un numéro manifestement d'un autre opérateur. Tout reste modifiable dans l'admin
(Paiements › Pays / Opérateurs), logos compris.
"""

from django.db import migrations

# (code, nom, indicatif, devise, chiffres, passerelle MM, ordre, [opérateurs])
# opérateur : (code, nom, préfixes, couleur, actif, passerelle, code_geniuspay)
COUNTRIES = [
    ("CG", "Congo-Brazzaville", "+242", "XAF", 9, "pawapay", 1, [
        ("mtn", "MTN Mobile Money", "06", "#FFCC00", True, "", ""),
        ("airtel", "Airtel Money", "05,04", "#E40000", True, "", ""),
        ("orange", "Orange Money", "", "#FF7900", False, "", ""),
        ("mpesa", "M-Pesa", "", "#4CAF50", False, "", ""),
    ]),
    ("CD", "RD Congo", "+243", "CDF", 9, "pawapay", 2, [
        ("mpesa", "M-Pesa (Vodacom)", "81,82,83", "#E60000", True, "", ""),
        ("airtel", "Airtel Money", "97,98,99", "#E40000", True, "", ""),
        ("orange", "Orange Money", "84,85,89,80", "#FF7900", True, "", ""),
    ]),
    ("CM", "Cameroun", "+237", "XAF", 9, "pawapay", 3, [
        ("mtn", "MTN Mobile Money", "67,650,651,652,653,654,680,681,682,683", "#FFCC00", True, "", "MTN_MOMO_CMR"),
        ("orange", "Orange Money", "69,655,656,657,658,659", "#FF7900", True, "", ""),
    ]),
    ("GA", "Gabon", "+241", "XAF", 8, "pawapay", 4, [
        ("airtel", "Airtel Money", "", "#E40000", True, "", ""),
    ]),
    ("CI", "Côte d'Ivoire", "+225", "XOF", 10, "pawapay", 5, [
        ("orange", "Orange Money", "07", "#FF7900", True, "", ""),
        ("mtn", "MTN Mobile Money", "05", "#FFCC00", True, "", ""),
        ("moov", "Moov Money", "01", "#0066B3", True, "", ""),
        ("wave", "Wave", "", "#1DC8FF", True, "wave", ""),
    ]),
    ("SN", "Sénégal", "+221", "XOF", 9, "pawapay", 6, [
        ("orange", "Orange Money", "77,78", "#FF7900", True, "", ""),
        ("free", "Free Money", "76", "#CD1E25", True, "", ""),
        ("wave", "Wave", "", "#1DC8FF", True, "", ""),
    ]),
    ("BJ", "Bénin", "+229", "XOF", 10, "pawapay", 7, [
        ("mtn", "MTN Mobile Money", "", "#FFCC00", True, "", ""),
        ("moov", "Moov Money", "", "#0066B3", True, "", ""),
    ]),
    ("BF", "Burkina Faso", "+226", "XOF", 8, "paiementpro", 8, [
        ("orange", "Orange Money", "", "#FF7900", True, "", ""),
        ("moov", "Moov Money", "", "#0066B3", True, "", ""),
        ("wave", "Wave", "", "#1DC8FF", True, "", ""),
        ("mobicash", "Mobicash", "", "#F7941D", True, "", ""),
    ]),
    ("ML", "Mali", "+223", "XOF", 8, "paiementpro", 9, [
        ("orange", "Orange Money", "", "#FF7900", True, "", ""),
        ("mobicash", "Mobicash", "", "#F7941D", True, "", ""),
    ]),
    ("TG", "Togo", "+228", "XOF", 8, "paiementpro", 10, [
        ("moov", "Moov Money (Flooz)", "", "#0066B3", True, "", ""),
        ("togocel", "T-Money (Togocel)", "", "#00A651", True, "", ""),
    ]),
    ("NE", "Niger", "+227", "XOF", 8, "paiementpro", 11, [
        ("airtel", "Airtel Money", "", "#E40000", True, "", ""),
    ]),
    ("GN", "Guinée", "+224", "GNF", 9, "paiementpro", 12, [
        ("orange", "Orange Money", "", "#FF7900", True, "", ""),
    ]),
    ("GW", "Guinée-Bissau", "+245", "XOF", 9, "paiementpro", 13, [
        ("orange", "Orange Money", "", "#FF7900", True, "", ""),
    ]),
    ("GH", "Ghana", "+233", "GHS", 9, "pawapay", 14, [
        ("mtn", "MTN Mobile Money", "24,54,55,59,25,53", "#FFCC00", True, "", ""),
        ("telecel", "Telecel Cash (Vodafone)", "20,50", "#E60000", True, "", ""),
    ]),
    ("NG", "Nigeria", "+234", "NGN", 10, "pawapay", 15, [
        ("mtn", "MTN MoMo", "", "#FFCC00", True, "", ""),
    ]),
    ("KE", "Kenya", "+254", "KES", 9, "pawapay", 16, [
        ("mpesa", "M-Pesa (Safaricom)", "", "#4CAF50", True, "", "MPESA_KEN"),
    ]),
    ("RW", "Rwanda", "+250", "RWF", 9, "pawapay", 17, [
        ("mtn", "MTN Mobile Money", "78,79", "#FFCC00", True, "", ""),
        ("airtel", "Airtel Money", "72,73", "#E40000", True, "", ""),
    ]),
    ("UG", "Ouganda", "+256", "UGX", 9, "pawapay", 18, [
        ("mtn", "MTN Mobile Money", "77,78,76", "#FFCC00", True, "", ""),
        ("airtel", "Airtel Money", "70,75,74", "#E40000", True, "", ""),
    ]),
    ("SL", "Sierra Leone", "+232", "SLE", 8, "pawapay", 19, [
        ("orange", "Orange Money", "", "#FF7900", True, "", ""),
    ]),
    ("ZM", "Zambie", "+260", "ZMW", 9, "pawapay", 20, [
        ("mtn", "MTN Mobile Money", "96,76", "#FFCC00", True, "", ""),
        ("zamtel", "Zamtel Kwacha", "95,75", "#00A651", True, "", ""),
    ]),
    ("TZ", "Tanzanie", "+255", "TZS", 9, "pawapay", 21, [
        ("mpesa", "M-Pesa (Vodacom)", "74,75,76", "#E60000", True, "", ""),
        ("airtel", "Airtel Money", "68,69,78", "#E40000", True, "", ""),
        ("tigo", "Tigo Pesa", "65,67,71", "#00377B", True, "", ""),
    ]),
    ("MW", "Malawi", "+265", "MWK", 9, "pawapay", 22, [
        ("airtel", "Airtel Money", "99", "#E40000", True, "", ""),
    ]),
    ("MZ", "Mozambique", "+258", "MZN", 9, "pawapay", 23, [
        ("mpesa", "M-Pesa (Vodacom)", "84,85", "#E60000", True, "", ""),
    ]),
]


def seed(apps, schema_editor):
    Country = apps.get_model("payments", "Country")
    Operator = apps.get_model("payments", "Operator")
    for code, name, dial, currency, digits, gateway, order, operators in COUNTRIES:
        country, _ = Country.objects.get_or_create(
            code=code,
            defaults=dict(
                name=name, dial_code=dial, currency=currency, phone_digits=digits,
                mobile_money_gateway=gateway, order=order,
            ),
        )
        for op_order, (op_code, op_name, prefixes, color, active, op_gateway, provider) in enumerate(operators):
            Operator.objects.get_or_create(
                country=country,
                code=op_code,
                defaults=dict(
                    name=op_name, prefixes=prefixes, color=color, is_active=active,
                    gateway=op_gateway, provider_code=provider, order=op_order,
                ),
            )


def unseed(apps, schema_editor):
    apps.get_model("payments", "Country").objects.filter(code__in=[c[0] for c in COUNTRIES]).delete()


class Migration(migrations.Migration):
    dependencies = [("payments", "0002_transactions")]
    operations = [migrations.RunPython(seed, unseed)]
