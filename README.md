# MelDrama — Backend Django

API de l'application MelDrama : comptes (connexion par email), catalogue de séries, règle des épisodes gratuits et abonnements.
Le paiement GeniusPay, les notifications push et la diffusion vidéo protégée viendront dans les prochaines étapes.

## Installation (Windows, PowerShell)

```powershell
cd C:\Users\DELL\Documents\meldrama
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env        # puis modifier SECRET_KEY dans .env
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

- Administration : http://127.0.0.1:8000/admin/
- Lancer les tests : `python manage.py test`

### Données de test

```powershell
python manage.py seed_demo              # 5 séries, 12 épisodes chacune, catégories et bannières
python manage.py seed_demo --reset      # repart de zéro pour ces 5 séries
python manage.py seed_demo --episodes 30 --video-url https://ton-cdn/test/master.m3u8
```

Les affiches et bannières sont générées automatiquement. Remplace-les ensuite (ainsi que les vidéos)
dans l'admin : Catalogue → Séries, Épisodes, Bannières.

Les migrations créent automatiquement les deux offres (Hebdomadaire 500 XAF / 7 jours, Mensuel 1 500 XAF / 30 jours)
et le réglage « 2 épisodes gratuits par série ». Tout est modifiable dans l'admin.

En développement, les emails (codes de réinitialisation) s'affichent dans le terminal de `runserver`.

## Endpoints

Authentification : en-tête `Authorization: Bearer <access>`.

### Comptes — `/api/auth/`

| Méthode | URL | Accès | Corps | Rôle |
|---|---|---|---|---|
| POST | `register/` | public | `email`, `password`, `full_name` (facultatif) | Inscription, renvoie `access`, `refresh`, `user` |
| POST | `login/` | public | `email`, `password` | Connexion, renvoie `access`, `refresh`, `user` |
| POST | `token/refresh/` | public | `refresh` | Nouveau jeton d'accès (le refresh est renouvelé) |
| POST | `logout/` | connecté | `refresh` | Déconnexion de l'appareil |
| GET / PATCH | `me/` | connecté | `full_name`, `phone` | Profil + état de l'abonnement |
| POST | `password/change/` | connecté | `old_password`, `new_password` | Change le mot de passe, déconnecte les autres appareils |
| POST | `password/reset/` | public | `email` | Envoie un code à 6 chiffres par email (valable 15 min) |
| POST | `password/reset/verify/` | public | `email`, `code` | Vérifie le code |
| POST | `password/reset/confirm/` | public | `email`, `code`, `new_password` | Nouveau mot de passe, déconnexion de tous les appareils |

Sécurité de la réinitialisation : la réponse est identique que l'email existe ou non, le code est stocké chiffré (hash),
5 essais maximum par code, une nouvelle demande annule l'ancien code, 5 demandes par heure maximum.

### Catalogue — `/api/catalog/` (public, avec ou sans compte)

| Méthode | URL | Rôle |
|---|---|---|
| GET | `home/` | Accueil complet en un seul appel : bannières, catégories, rangées de séries |
| GET | `recommendations/?watched=a,b&liked=c` | « Recommandé pour toi » (voir la politique ci-dessous) |
| GET | `categories/` | Catégories visibles |
| GET | `banners/` | Bannières actives (selon leurs dates de début et de fin) |
| GET | `series/?category=<slug>&search=<texte>` | Séries publiées, paginées par 20 |
| GET | `series/<slug>/` | Détail + épisodes avec `is_free` et `is_locked` (cadenas) |
| GET | `episodes/<id>/play/` | Adresse de lecture si autorisé |

Réponses de `play/` :
- `200` : `hls_url` de l'épisode ;
- `401` + `"code": "LOGIN_REQUIRED"` : l'app ouvre l'écran de connexion ;
- `403` + `"code": "SUBSCRIPTION_REQUIRED"` : l'app ouvre l'écran d'abonnement.

Après connexion ou paiement, l'app recharge `series/<slug>/` : les cadenas (`is_locked`) sont recalculés par le serveur.

### Abonnements — `/api/subscriptions/`

| Méthode | URL | Accès | Rôle |
|---|---|---|---|
| GET | `plans/` | public | Offres actives et leurs prix |
| GET | `me/` | connecté | `is_active`, `plan`, `end_at` |

Un abonnement est une suite de périodes. L'accès est vérifié à chaque requête (`début <= maintenant < fin`),
donc il se coupe à l'heure exacte d'expiration. Un renouvellement anticipé s'ajoute à la suite de la période en cours.
Pour tester, un administrateur peut offrir une période depuis l'admin (Abonnements → Périodes d'abonnement).

## Politique de recommandation

Détail dans `apps/catalog/recommendations.py`. Chaque série candidate reçoit un score :

| Critère | Poids | Calcul |
|---|---|---|
| Affinité de catégories | ×3 | Séries commencées (2 pts par catégorie), terminées (3 pts), favoris (3 pts) |
| Popularité | ×2 | Nombre de lectures, comparé à la série la plus vue |
| Nouveauté | ×1 | Série publiée il y a moins de 14 jours |

- Une série déjà commencée ou terminée n'est jamais recommandée (elle est dans « Continuer à regarder »).
- Sans historique, on propose les séries populaires et récentes.
- Chaque lecture d'épisode autorisée augmente la popularité de la série et enregistre la progression
  des utilisateurs connectés (Catalogue → Progressions de visionnage dans l'admin).
- « Tu vas aussi adorer » (fiche série) : séries avec le plus de catégories en commun, puis les plus populaires.
- L'accueil affiche une rangée « Tendances » dès que 3 séries ont été regardées.

## Organisation

```
config/                  réglages, URLs
apps/accounts/           utilisateur par email, JWT, réinitialisation par code
apps/catalog/            catégories, séries, épisodes, bannières, règle d'accès (access.py)
apps/subscriptions/      offres, périodes d'abonnement, services (grant_subscription...)
```

## À venir

- Paiement GeniusPay (création du paiement, webhook signé, activation de l'abonnement)
- Notifications push (Firebase) et rappels d'expiration (Celery)
- Upload des vidéos vers S3, encodage MediaConvert et cookies signés CloudFront
- Promotions

## Paiement GeniusPay (Mobile Money et carte bancaire)

### Mise en route
1. Dans GeniusPay (Paramètres → API), copie la clé publique et la clé secrète **sandbox** dans `.env` :
   `GENIUSPAY_API_KEY=pk_sandbox_…` et `GENIUSPAY_API_SECRET=sk_sandbox_…`
2. `python manage.py migrate` (crée les tables et les 23 pays avec leurs opérateurs).
3. Teste un paiement depuis l'app. Sans webhook, l'app vérifie elle-même le paiement auprès du serveur.
4. Quand le serveur est accessible en https : crée le webhook GeniusPay vers
   `https://TON_DOMAINE/api/payments/webhook/geniuspay/` (événements `payment.*`) et mets le secret
   `whsec_…` dans `GENIUSPAY_WEBHOOK_SECRET`. Un secret par environnement (sandbox / production).
5. Planifie `python manage.py sync_payments` toutes les 5 minutes (cron) : filet de sécurité si une notification se perd.

### Parcours
- L'utilisateur choisit **toujours son pays** d'abord. Pays de la liste avec Mobile Money : opérateur + numéro
  (PawaPay, PaiementPro ou Wave selon le pays). Pays hors liste : **carte bancaire uniquement** (Stripe).
- `GET /api/payments/countries/` : pays, opérateurs, préfixes, logos (public, en cache).
- `POST /api/payments/checkout/` `{plan, method, country, operator, phone, series, client_reference}` :
  le montant vient de l'offre en base, jamais de l'app.
- `GET /api/payments/<id>/` : suivi par l'app, revérifié auprès de GeniusPay.

### Traçabilité (admin › Paiements)
- **Revenus** : encaissé, frais, net, par période, offre, série, pays, opérateur et passerelle, courbe 30 jours.
- **Transactions** : chaque tentative avec son historique, les appels GeniusPay et les notifications liées ; export CSV.
- **Notifications GeniusPay** : toutes, y compris les tentatives à fausse signature (trace de sécurité).
- **Appels GeniusPay** : chaque requête et réponse (clés jamais stockées, numéros masqués).
- **Pays / Opérateurs** : préfixes, logos (à charger), couleurs, activation, passerelle.

### Sécurité
- Clés GeniusPay uniquement côté serveur ; carte saisie uniquement sur la page sécurisée.
- Abonnement activé seulement après confirmation par l'API GeniusPay (montant vérifié, une seule fois).
- Webhook : signature HMAC sur le corps brut, fenêtre de 5 min, taille limitée, dédoublonné, environnement vérifié.
- Anti-abus : limites par compte et par IP, 3 paiements en attente max, 15 tentatives par jour, verrou anti double clic.
- Derrière Nginx : `NUM_PROXIES=1` pour lire la vraie IP des clients.



