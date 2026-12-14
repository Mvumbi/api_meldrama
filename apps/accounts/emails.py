import logging

from django.conf import settings
from django.core.mail import send_mail

logger = logging.getLogger("apps.accounts")


def _send(subject, message, to_email):
    try:
        send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [to_email], fail_silently=False)
        return True
    except Exception:  # noqa: BLE001 - on journalise toute erreur d'envoi
        logger.exception("Échec d'envoi de l'email '%s' à %s", subject, to_email)
        return False


def send_password_reset_code(user, code):
    minutes = settings.PASSWORD_RESET_CODE_TTL_MINUTES
    name = user.full_name or "cher utilisateur"
    message = (
        f"Bonjour {name},\n\n"
        f"Voici ton code pour réinitialiser ton mot de passe MelDrama :\n\n"
        f"    {code}\n\n"
        f"Ce code est valable {minutes} minutes.\n"
        f"Si tu n'as pas demandé cette réinitialisation, ignore simplement cet email : "
        f"ton mot de passe reste inchangé.\n\n"
        f"L'équipe MelDrama"
    )
    return _send("Ton code de réinitialisation MelDrama", message, user.email)


def send_password_changed_notice(user):
    name = user.full_name or "cher utilisateur"
    message = (
        f"Bonjour {name},\n\n"
        f"Le mot de passe de ton compte MelDrama vient d'être modifié. "
        f"Tu as été déconnecté de tous tes appareils.\n\n"
        f"Si tu n'es pas à l'origine de ce changement, réinitialise ton mot de passe "
        f"immédiatement depuis l'application.\n\n"
        f"L'équipe MelDrama"
    )
    return _send("Ton mot de passe MelDrama a été modifié", message, user.email)
