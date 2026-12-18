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


def send_verification_code(user, code):
    minutes = settings.EMAIL_VERIFICATION_CODE_TTL_MINUTES
    name = user.full_name or "cher utilisateur"
    message = (
        f"Bonjour {name},\n\n"
        f"Bienvenue sur MelDrama ! Voici ton code pour confirmer ton adresse email :\n\n"
        f"    {code}\n\n"
        f"Ce code est valable {minutes} minutes.\n"
        f"Si tu n'as pas créé de compte MelDrama, ignore simplement cet email : "
        f"sans confirmation, le compte sera supprimé automatiquement.\n\n"
        f"L'équipe MelDrama"
    )
    return _send("Ton code de confirmation MelDrama", message, user.email)


def send_account_exists_notice(user):
    """Quelqu'un tente de s'inscrire avec une adresse déjà confirmée : on prévient le titulaire."""
    name = user.full_name or "cher utilisateur"
    message = (
        f"Bonjour {name},\n\n"
        f"Quelqu'un vient d'essayer de créer un compte MelDrama avec ton adresse email. "
        f"Tu as déjà un compte : connecte-toi simplement, ou utilise « Mot de passe oublié » "
        f"si tu ne te souviens plus de ton mot de passe.\n\n"
        f"Si ce n'était pas toi, tu n'as rien à faire : ton compte n'a pas été modifié.\n\n"
        f"L'équipe MelDrama"
    )
    return _send("Tu as déjà un compte MelDrama", message, user.email)


def send_account_locked_notice(user):
    name = user.full_name or "cher utilisateur"
    message = (
        f"Bonjour {name},\n\n"
        f"Ton compte MelDrama a été verrouillé par sécurité : plusieurs tentatives de connexion avec un "
        f"mauvais mot de passe ont eu lieu, même après un premier blocage de 30 minutes.\n\n"
        f"Pour le débloquer toi-même, utilise « Mot de passe oublié » sur le site ou dans l'application : "
        f"tu recevras un code par email et ton compte sera débloqué dès que tu auras choisi un nouveau mot de passe.\n\n"
        f"Si ce n'était pas toi, c'est la bonne chose à faire : ton compte reste protégé.\n\n"
        f"L'équipe MelDrama"
    )
    return _send("Ton compte MelDrama a été verrouillé", message, user.email)
