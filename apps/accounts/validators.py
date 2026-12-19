"""Validation commune des numéros de téléphone et des noms (inscription, profil, tableau de bord)."""

import re

from rest_framework import serializers

PHONE_MIN_DIGITS = 8
PHONE_MAX_DIGITS = 15  # norme internationale E.164
_SEPARATORS = re.compile(r"[\s.\-()]")
_FORBIDDEN_NAME_CHARS = set("<>{}[]\\/@:;=`$")


def normalize_phone(value):
    """Numéro au format international : « +242061234567 » (8 à 15 chiffres), ou « » si vide.

    Espaces, points, tirets et parenthèses sont retirés ; « 00 » en tête devient « + ».
    Tout autre caractère (lettres, symboles, code) est refusé.
    """
    raw = _SEPARATORS.sub("", str(value or "").strip())
    if not raw:
        return ""
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    digits = raw[1:] if raw.startswith("+") else raw
    if not digits.isdigit() or not raw.isascii():
        raise serializers.ValidationError("Numéro invalide : chiffres uniquement, au format international (ex. +242061234567).")
    if not raw.startswith("+") and digits.startswith("0"):
        raise serializers.ValidationError("Ajoute l'indicatif du pays devant ton numéro (ex. +242 06 123 45 67).")
    if not PHONE_MIN_DIGITS <= len(digits) <= PHONE_MAX_DIGITS:
        raise serializers.ValidationError(
            f"Numéro invalide : entre {PHONE_MIN_DIGITS} et {PHONE_MAX_DIGITS} chiffres, indicatif compris."
        )
    return "+" + digits


def clean_full_name(value):
    """Nom affiché : espaces normalisés, sans caractères de code ni noms de spam."""
    from .antibot import spam_name

    value = " ".join(str(value or "").split())[:150]
    if value and (any(c in _FORBIDDEN_NAME_CHARS for c in value) or spam_name(value)):
        raise serializers.ValidationError("Nom invalide : saisis un prénom et un nom.")
    return value
