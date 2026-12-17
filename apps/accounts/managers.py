from django.contrib.auth.base_user import BaseUserManager


class UserManager(BaseUserManager):
    """Gestionnaire d'utilisateurs : l'email remplace le nom d'utilisateur."""

    use_in_migrations = True

    def get_by_natural_key(self, email):
        # Connexion insensible à la casse : Jacques@Gmail.com == jacques@gmail.com
        return self.get(email__iexact=email)

    def _create_user(self, email, password, **extra_fields):
        if not email:
            raise ValueError("L'adresse email est obligatoire.")
        email = self.normalize_email(email).lower()
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        # Créé sur le serveur par l'administrateur : adresse considérée comme confirmée.
        from django.utils import timezone

        extra_fields.setdefault("email_verified_at", timezone.now())
        if not extra_fields.get("is_staff") or not extra_fields.get("is_superuser"):
            raise ValueError("Un super-utilisateur doit avoir is_staff=True et is_superuser=True.")
        return self._create_user(email, password, **extra_fields)
