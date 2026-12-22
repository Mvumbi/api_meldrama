"""Test manuel du portefeuille FCF de Reeserva (recharge, retrait, statut), demandé par Reeserva.

À lancer sur le VPS (seule IP autorisée pour la clé live) :
    .venv/bin/python3 manage.py reeserva_fcf_test recharge --country CG --operator AIRTEL_CG --phone 242061234567 --amount 100
    .venv/bin/python3 manage.py reeserva_fcf_test status --id <transactionId>
    .venv/bin/python3 manage.py reeserva_fcf_test withdraw --country CG --operator AIRTEL_CG --phone 242061234567 --amount 100 --name "Jean Dupont"

Sécurité :
- la clé API n'est jamais affichée ; le numéro est masqué dans l'affichage et dans la trace en base ;
- Reeserva n'accepte pas de clé anti-doublon sur ces routes : confirmation obligatoire avant l'envoi,
  verrou de 2 minutes par numéro et aucun renvoi automatique ;
- montant limité (100 à 5 000) : c'est un test, pas un encaissement.
"""
import json
import re
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from apps.payments import reeserva

MIN_TEST, MAX_TEST = 100, 5000
LOCK_SECONDS = 120


def mask(phone):
    return f"+{phone[:5]}•••{phone[-2:]}" if len(phone) > 8 else "•••"


class Command(BaseCommand):
    help = "Teste les routes FCF de Reeserva (recharge du portefeuille, retrait, statut)."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["recharge", "withdraw", "status"])
        parser.add_argument("--country", default="CG", help="Code pays ISO (ex. CG)")
        parser.add_argument("--operator", default="", help="Code opérateur Reeserva (ex. AIRTEL_CG, MTN_CG)")
        parser.add_argument("--phone", default="", help="Numéro international sans + (ex. 242061234567)")
        parser.add_argument("--amount", type=int, default=MIN_TEST)
        parser.add_argument("--otp", default="", help="Code OTP reçu (opérateurs qui le demandent)")
        parser.add_argument("--name", default="", help="Nom du bénéficiaire (retrait)")
        parser.add_argument("--id", default="", help="transactionId (statut)")
        parser.add_argument("--wait", type=int, default=120, help="Secondes de suivi du statut après l'envoi (0 = aucun)")
        parser.add_argument("--yes", action="store_true", help="Ne pas demander de confirmation")

    # ------------------------------------------------------------------ outils
    def ok(self, msg):
        self.stdout.write(self.style.SUCCESS(msg))

    def warn(self, msg):
        self.stdout.write(self.style.WARNING(msg))

    def fail(self, exc):
        """Affiche l'erreur Reeserva complète (sans secret) pour la transmettre à leur support."""
        self.stdout.write(self.style.ERROR(f"Échec : HTTP {exc.status or '-'} · code {exc.code or '-'}"))
        self.stdout.write(f"Message : {exc}")
        payload = getattr(exc, "payload", None)
        if isinstance(payload, dict) and payload:
            safe = json.dumps(payload, ensure_ascii=False, default=str)
            safe = re.sub(r"\d{8,}", lambda m: mask(m.group()), safe)[:1500]
            self.stdout.write(f"Réponse : {safe}")
        raise CommandError("Test interrompu.")

    def check_common(self, opts):
        if not reeserva.is_configured():
            raise CommandError("REESERVA_API_KEY absente du .env.")
        self.stdout.write(f"Clé : mode {reeserva.key_mode()} (longueur {len(reeserva.settings.REESERVA_API_KEY)})")
        country = opts["country"].strip().upper()
        operator = opts["operator"].strip().upper()
        phone = re.sub(r"\D", "", opts["phone"])
        amount = opts["amount"]
        if not re.fullmatch(r"[A-Z]{2}", country):
            raise CommandError("--country doit être un code ISO à 2 lettres (ex. CG).")
        if not re.fullmatch(r"[A-Z0-9_]{2,30}", operator):
            raise CommandError("--operator est obligatoire (ex. AIRTEL_CG ou MTN_CG).")
        if not 9 <= len(phone) <= 15:
            raise CommandError("--phone doit être le numéro international sans + (ex. 242061234567).")
        if not MIN_TEST <= amount <= MAX_TEST:
            raise CommandError(f"--amount doit être entre {MIN_TEST} et {MAX_TEST} pour un test.")
        return country, operator, phone, amount

    def confirm(self, opts, text):
        if opts["yes"]:
            return
        answer = input(f"{text}\nTape OUI pour confirmer : ").strip()
        if answer != "OUI":
            raise CommandError("Annulé.")

    def lock(self, action, phone):
        key = f"fcf-test:{action}:{phone}"
        if not cache.add(key, "1", LOCK_SECONDS):
            raise CommandError(f"Une demande {action} vient déjà d'être envoyée à ce numéro : attends 2 minutes.")

    def follow(self, tx_id, seconds):
        if not tx_id or seconds <= 0:
            return
        self.stdout.write(f"Suivi du statut pendant {seconds} s (Ctrl+C pour arrêter)…")
        end = time.monotonic() + seconds
        last = None
        while time.monotonic() < end:
            try:
                data = reeserva.get_payment(tx_id)
            except reeserva.ReeservaError as exc:
                self.warn(f"Statut indisponible : HTTP {exc.status or '-'} · {exc}")
                time.sleep(5)
                continue
            status = str(data.get("status") or "").upper()
            if status != last:
                self.stdout.write(f"  {time.strftime('%H:%M:%S')}  statut = {status or '?'}")
                last = status
            if status in {"COMPLETED", "FAILED", "REVERSED"}:
                reason = data.get("failureReason") or data.get("failure_reason") or data.get("message") or ""
                if status == "COMPLETED":
                    self.ok("Résultat : COMPLETED (réussi).")
                else:
                    self.stdout.write(self.style.ERROR(f"Résultat : {status} {('· ' + str(reason)) if reason else ''}"))
                return
            time.sleep(3)
        self.warn("Toujours en attente à la fin du suivi. Relance plus tard : reeserva_fcf_test status --id " + tx_id)

    # ------------------------------------------------------------------ actions
    def handle(self, *args, **opts):
        action = opts["action"]
        if action == "status":
            tx_id = opts["id"].strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", tx_id):
                raise CommandError("--id invalide.")
            try:
                data = reeserva.get_payment(tx_id)
            except reeserva.ReeservaError as exc:
                self.fail(exc)
            self.stdout.write(f"Statut : {str(data.get('status') or '?').upper()}")
            for field in ("amount", "currency", "operator", "failureReason", "createdAt", "updatedAt"):
                if data.get(field) not in (None, ""):
                    self.stdout.write(f"  {field} : {data[field]}")
            return

        country, operator, phone, amount = self.check_common(opts)
        if action == "recharge":
            self.confirm(opts, f"Recharge FCF : {amount} ({country}) via {operator}, demande envoyée au {mask(phone)}.")
            self.lock("recharge", phone)
            started = time.monotonic()
            try:
                data = reeserva.fcf_recharge(country=country, amount=amount, phone=f"+{phone}",
                                             operator=operator, otp_code=opts["otp"].strip())
            except reeserva.ReeservaError as exc:
                self.fail(exc)
            self.ok(f"Demande acceptée en {time.monotonic() - started:.1f} s.")
            tx_id = str(data.get("transactionId") or data.get("id") or "")
            self.stdout.write(f"transactionId : {tx_id or '(absent)'}")
            ins = data.get("paymentInstructions")
            if isinstance(ins, dict):
                self.stdout.write(f"Instructions : type={ins.get('type')} · code={ins.get('raw') or '-'} · "
                                  f"{ins.get('amount') or ''} {ins.get('currency') or ''}")
            else:
                self.stdout.write("Instructions : aucune (le client valide directement sur son téléphone).")
            self.stdout.write("→ Valide maintenant la demande sur le téléphone (code secret).")
            self.follow(tx_id, opts["wait"])
            return

        # retrait : de l'argent réel quitte le portefeuille
        self.confirm(opts, f"RETRAIT FCF : {amount} ({country}) envoyé au {mask(phone)} via {operator}. "
                           "Cet argent quitte ton portefeuille.")
        self.lock("withdraw", phone)
        try:
            data = reeserva.fcf_withdraw(country=country, amount=amount, phone=f"+{phone}",
                                         operator=operator, recipient_name=opts["name"].strip())
        except reeserva.ReeservaError as exc:
            self.fail(exc)
        tx_id = str(data.get("transactionId") or data.get("id") or "")
        self.ok(f"Retrait accepté. transactionId : {tx_id or '(absent)'}")
        self.follow(tx_id, opts["wait"])
