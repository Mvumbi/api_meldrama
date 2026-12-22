"""Emails envoyés aux utilisateurs (codes, alertes de sécurité).

- Chaque email part en version texte ET en version HTML aux couleurs de MelDrama.
- Avec un vrai serveur d'envoi (SMTP, ex. Gmail), l'envoi se fait dans un fil séparé, juste après
  l'enregistrement en base : la réponse de l'API est immédiate et ne dure pas plus longtemps quand
  l'adresse existe (on ne révèle donc pas quelles adresses sont inscrites).
- Une adresse ne reçoit pas plus d'un code par minute ni plus de 6 codes par heure, même si
  quelqu'un change d'adresse IP (anti-bombardement de boîte mail).
"""

import logging
import threading
from html import escape

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db import close_old_connections, transaction

logger = logging.getLogger("apps.accounts")

CODE_COOLDOWN_SECONDS = 60
CODE_MAX_PER_HOUR = 6


def _mask(email):
    name, _, domain = (email or "").partition("@")
    return f"{name[:2]}•••@{domain}" if domain else "•••"


def _deliver(subject, text, html, to_email):
    try:
        message = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, [to_email])
        message.attach_alternative(html, "text/html")
        message.send(fail_silently=False)
        return True
    except Exception as exc:  # noqa: BLE001 - toute erreur d'envoi est journalisée, jamais renvoyée au client
        # Ni le code ni le mot de passe SMTP ne sont journalisés : seulement le type d'erreur.
        logger.error("Échec d'envoi de l'email « %s » à %s : %s", subject, _mask(to_email), exc.__class__.__name__)
        return False


def _async_enabled():
    return getattr(settings, "EMAIL_ASYNC", True) and "smtp" in settings.EMAIL_BACKEND


def _send(subject, text, html, to_email):
    if not to_email:
        return False
    if not _async_enabled():
        return _deliver(subject, text, html, to_email)

    def runner():
        close_old_connections()
        try:
            _deliver(subject, text, html, to_email)
        finally:
            close_old_connections()

    transaction.on_commit(lambda: threading.Thread(target=runner, daemon=True).start())
    return True


def code_allowed(purpose, email):
    """Anti-bombardement : au plus 1 code par minute et 6 par heure pour une même adresse."""
    key = (email or "").strip().lower()
    if not key:
        return False
    if not cache.add(f"mail-cooldown:{purpose}:{key}", 1, CODE_COOLDOWN_SECONDS):
        return False
    hour_key = f"mail-hour:{purpose}:{key}"
    if cache.add(hour_key, 1, 3600):
        return True
    try:
        return cache.incr(hour_key) <= CODE_MAX_PER_HOUR
    except ValueError:
        cache.set(hour_key, 1, 3600)
        return True


# ---------------------------------------------------------------- Mise en page
def _layout(title, paragraphs, code=None, note="", button=None, bullets=None):
    """Gabarit HTML simple, lisible dans Gmail, Outlook et sur téléphone (tableaux + styles en ligne).
    button : (texte, adresse) d'un bouton d'action ; bullets : liste de points courts."""
    body = "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#2b2b33">{escape(p)}</p>' for p in paragraphs
    )
    if bullets:
        body += '<table role="presentation" cellspacing="0" cellpadding="0" style="margin:4px 0 18px">' + "".join(
            '<tr><td style="vertical-align:top;padding:0 10px 10px 0;color:#e0262b;font-size:16px;line-height:1.5">●</td>'
            f'<td style="padding:0 0 10px;font-size:15px;line-height:1.5;color:#2b2b33">{escape(b)}</td></tr>'
            for b in bullets
        ) + "</table>"
    if button:
        label, url = button
        body += (
            '<div style="margin:22px 0 8px;text-align:center">'
            f'<a href="{escape(url, quote=True)}" style="display:inline-block;padding:14px 30px;border-radius:999px;'
            'background:#e0262b;background-image:linear-gradient(90deg,#e0262b,#ff7a1a);color:#ffffff;'
            f'font-size:16px;font-weight:700;text-decoration:none">{escape(label)}</a></div>'
        )
    code_block = ""
    if code:
        code_block = (
            '<div style="margin:22px 0;text-align:center">'
            '<span style="display:inline-block;padding:14px 26px;border-radius:12px;background:#fff1f1;'
            'border:1px solid #f5c2c3;font-size:30px;font-weight:800;letter-spacing:8px;color:#e0262b;'
            f'font-family:Consolas,Menlo,monospace">{escape(code)}</span></div>'
        )
    note_block = (
        f'<p style="margin:18px 0 0;font-size:13px;line-height:1.5;color:#77778a">{escape(note)}</p>' if note else ""
    )
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title></head>
<body style="margin:0;padding:0;background:#f4f4f7;font-family:Segoe UI,Roboto,Helvetica,Arial,sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f4f4f7;padding:28px 12px">
<tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;background:#ffffff;border-radius:16px;overflow:hidden;box-shadow:0 4px 18px rgba(0,0,0,.06)">
<tr><td style="background:linear-gradient(90deg,#e0262b,#ff7a1a);background-color:#e0262b;padding:20px 28px">
<span style="font-size:22px;font-weight:800;color:#ffffff;letter-spacing:.5px">Mel<span style="color:#ffd24a">Drama</span></span>
</td></tr>
<tr><td style="padding:28px">
<h1 style="margin:0 0 16px;font-size:20px;line-height:1.3;color:#15151d">{escape(title)}</h1>
{body}{code_block}{note_block}
</td></tr>
<tr><td style="padding:18px 28px;border-top:1px solid #eeeef3;font-size:12px;line-height:1.5;color:#9a9aab">
L'équipe MelDrama · <a href="https://meldrama.com" style="color:#e0262b;text-decoration:none">meldrama.com</a><br>
Nous ne te demanderons jamais ton mot de passe ni ton code par téléphone ou par message.
</td></tr>
</table></td></tr></table></body></html>"""


def _text(greeting, paragraphs, code=None, note=""):
    parts = [greeting, ""]
    for p in paragraphs:
        parts += [p, ""]
    if code:
        parts += [f"    {code}", ""]
    if note:
        parts += [note, ""]
    parts.append("L'équipe MelDrama — https://meldrama.com")
    return "\n".join(parts)


def _hello(user):
    return f"Bonjour {user.full_name.strip() if (user.full_name or '').strip() else 'cher utilisateur'},"


# ---------------------------------------------------------------- Emails
def send_password_reset_code(user, code):
    minutes = settings.PASSWORD_RESET_CODE_TTL_MINUTES
    title = "Réinitialisation de ton mot de passe"
    lines = [_hello(user), "Voici ton code pour réinitialiser ton mot de passe MelDrama :"]
    note = (f"Ce code est valable {minutes} minutes. Si tu n'as pas demandé cette réinitialisation, "
            "ignore simplement cet email : ton mot de passe reste inchangé.")
    return _send("Ton code de réinitialisation MelDrama", _text(lines[0], lines[1:], code, note),
                 _layout(title, lines, code, note), user.email)


def send_password_changed_notice(user):
    title = "Ton mot de passe a été modifié"
    lines = [
        _hello(user),
        "Le mot de passe de ton compte MelDrama vient d'être modifié. Tu as été déconnecté de tous tes appareils.",
    ]
    note = ("Si tu n'es pas à l'origine de ce changement, réinitialise ton mot de passe immédiatement "
            "avec « Mot de passe oublié » sur le site ou dans l'application.")
    return _send("Ton mot de passe MelDrama a été modifié", _text(lines[0], lines[1:], note=note),
                 _layout(title, lines, note=note), user.email)


def send_verification_code(user, code):
    minutes = settings.EMAIL_VERIFICATION_CODE_TTL_MINUTES
    title = "Confirme ton adresse email"
    lines = [_hello(user), "Bienvenue sur MelDrama ! Voici ton code pour confirmer ton adresse email :"]
    note = (f"Ce code est valable {minutes} minutes. Si tu n'as pas créé de compte MelDrama, ignore cet email : "
            "sans confirmation, le compte sera supprimé automatiquement.")
    return _send("Ton code de confirmation MelDrama", _text(lines[0], lines[1:], code, note),
                 _layout(title, lines, code, note), user.email)


def send_account_exists_notice(user):
    """Quelqu'un tente de s'inscrire avec une adresse déjà confirmée : on prévient le titulaire."""
    title = "Tu as déjà un compte MelDrama"
    lines = [
        _hello(user),
        "Quelqu'un vient d'essayer de créer un compte MelDrama avec ton adresse email. Tu as déjà un compte : "
        "connecte-toi simplement, ou utilise « Mot de passe oublié » si tu ne te souviens plus de ton mot de passe.",
    ]
    note = "Si ce n'était pas toi, tu n'as rien à faire : ton compte n'a pas été modifié."
    return _send("Tu as déjà un compte MelDrama", _text(lines[0], lines[1:], note=note),
                 _layout(title, lines, note=note), user.email)


def send_account_locked_notice(user):
    title = "Ton compte a été verrouillé"
    lines = [
        _hello(user),
        "Ton compte MelDrama a été verrouillé par sécurité : plusieurs tentatives de connexion avec un mauvais "
        "mot de passe ont eu lieu, même après un premier blocage de 30 minutes.",
        "Pour le débloquer toi-même, utilise « Mot de passe oublié » sur le site ou dans l'application : tu recevras "
        "un code par email et ton compte sera débloqué dès que tu auras choisi un nouveau mot de passe.",
    ]
    note = "Si ce n'était pas toi, c'est la bonne chose à faire : ton compte reste protégé."
    return _send("Ton compte MelDrama a été verrouillé", _text(lines[0], lines[1:], note=note),
                 _layout(title, lines, note=note), user.email)


def send_welcome_email(user):
    """Bienvenue, envoyé une seule fois : à la confirmation de l'adresse, ou à la création d'un compte
    Google (l'adresse est alors déjà prouvée). Jamais à une adresse non confirmée."""
    from apps.catalog.models import PlatformSettings

    try:
        free = PlatformSettings.load().free_episodes_count
    except Exception:  # noqa: BLE001 - l'email part quand même, avec une formulation générique
        free = 0
    site = settings.SITE_URL.rstrip("/")
    title = "Bienvenue sur MelDrama !"
    lines = [
        _hello(user),
        "Ton compte est prêt. Merci de nous avoir rejoints ! Sur MelDrama, tu trouves des séries courtes et "
        "intenses, pensées pour être regardées en plein écran sur ton téléphone : amour, trahisons, secrets "
        "de famille et vengeances.",
    ]
    bullets = [
        (f"Les {free} premiers épisodes de chaque série sont gratuits : lance-toi sans attendre."
         if free else "Découvre les premiers épisodes gratuitement."),
        "Ajoute tes séries préférées à « Ma liste » et reprends là où tu t'es arrêté, sur le site comme dans l'application.",
        "Avec Premium, débloque tous les épisodes de toutes les séries, à la semaine, au mois ou à l'année.",
        "Active les notifications pour être prévenu dès qu'une nouvelle série sort.",
    ]
    note = "Une question ? Réponds simplement à cet email, notre équipe te répondra."
    text = _text(lines[0], lines[1:] + [f"• {b}" for b in bullets] + [f"Commencer à regarder : {site}"], note=note)
    html = _layout(title, lines, note=note, button=("Commencer à regarder", site), bullets=bullets)
    return _send("Bienvenue sur MelDrama 🎬", text, html, user.email)


def send_test_email(to_email):
    """Email de test (commande send_test_email) : vérifie la configuration SMTP. Envoi direct, sans fil."""
    title = "Test d'envoi réussi"
    lines = ["Bonjour,", "Si tu lis ce message, l'envoi des emails de MelDrama fonctionne correctement."]
    return _deliver("Test d'envoi MelDrama", _text(lines[0], lines[1:]), _layout(title, lines), to_email)
