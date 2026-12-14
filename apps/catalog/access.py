"""Règle d'accès aux épisodes, décidée uniquement côté serveur."""

from apps.subscriptions.services import has_active_subscription

from .models import PlatformSettings

LOGIN_REQUIRED = "LOGIN_REQUIRED"
SUBSCRIPTION_REQUIRED = "SUBSCRIPTION_REQUIRED"


class AccessContext:
    """Calculé une seule fois par requête, puis réutilisé pour chaque épisode affiché."""

    def __init__(self, user):
        self.user = user
        self.free_count = PlatformSettings.load().free_episodes_count
        self.is_subscribed = has_active_subscription(user)

    def is_free(self, episode):
        return episode.number <= self.free_count

    def is_locked(self, episode):
        return not (self.is_free(episode) or self.is_subscribed)

    def denial_reason(self, episode):
        """None si l'épisode peut être lu, sinon le code que l'app utilise pour choisir l'écran."""
        if not self.is_locked(episode):
            return None
        if not (self.user and self.user.is_authenticated):
            return LOGIN_REQUIRED
        return SUBSCRIPTION_REQUIRED
