"""Réencode les vidéos Bunny des épisodes pour y incruster le filigrane MelDrama.

Le filigrane se règle une fois dans Bunny (Stream → bibliothèque → Encoding → Watermark). Il est
appliqué automatiquement à chaque NOUVELLE vidéo envoyée ; les vidéos déjà en ligne doivent être
réencodées avec cette commande.

    .venv/bin/python3 manage.py bunny_reencode                 # aperçu : liste ce qui sera réencodé (rien n'est envoyé)
    .venv/bin/python3 manage.py bunny_reencode --apply         # réencode, une vidéo à la fois
    .venv/bin/python3 manage.py bunny_reencode --apply --series mariee-au-plombier --limit 3

Sécurité pour les spectateurs :
- une vidéo à la fois : on attend la fin de l'encodage avant de passer à la suivante ;
- un épisode déjà en ligne reste visible pendant le réencodage ;
- arrêt immédiat au premier échec, pour ne jamais toucher à plusieurs épisodes d'un coup ;
- reprise possible : les vidéos déjà réencodées sont mémorisées et sautées (--force pour les refaire).
"""

import time

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.catalog import bunny
from apps.catalog.models import Episode
from apps.catalog.video_status import apply_video_data

DONE_KEY = "bunny-reencoded:{}"


class Command(BaseCommand):
    help = "Réencode les vidéos Bunny des épisodes pour appliquer le filigrane de la bibliothèque."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Lancer réellement les réencodages (sinon : aperçu)")
        parser.add_argument("--series", default="", help="Limiter à une série (slug)")
        parser.add_argument("--limit", type=int, default=0, help="Nombre maximum de vidéos à traiter")
        parser.add_argument("--published-only", action="store_true", help="Seulement les épisodes publiés")
        parser.add_argument("--force", action="store_true", help="Refaire aussi les vidéos déjà réencodées")
        parser.add_argument("--timeout", type=int, default=1800, help="Attente maximale par vidéo, en secondes")
        parser.add_argument("--yes", action="store_true", help="Ne pas demander de confirmation")

    def handle(self, *args, **opts):
        if not bunny.is_configured():
            raise CommandError("Bunny Stream n'est pas configuré (.env).")

        episodes = (
            Episode.objects.exclude(bunny_video_id="")
            .exclude(bunny_video_id__isnull=True)
            .select_related("series")
            .order_by("series__title", "number")
        )
        if opts["series"]:
            episodes = episodes.filter(series__slug=opts["series"].strip())
        if opts["published_only"]:
            episodes = episodes.filter(is_published=True)

        todo = [e for e in episodes if opts["force"] or not cache.get(DONE_KEY.format(e.bunny_video_id))]
        if opts["limit"] > 0:
            todo = todo[: opts["limit"]]

        self.stdout.write(f"{len(todo)} vidéo(s) à réencoder.")
        for ep in todo[:50]:
            self.stdout.write(f"  - {ep.series.title} · épisode {ep.number}{'' if ep.is_published else ' (non publié)'}")
        if len(todo) > 50:
            self.stdout.write(f"  … et {len(todo) - 50} autre(s).")
        if not todo:
            return
        if not opts["apply"]:
            self.stdout.write(self.style.WARNING("Aperçu seulement. Ajoute --apply pour lancer le réencodage."))
            return
        if not opts["yes"]:
            answer = input("Le filigrane est-il bien réglé dans Bunny (Encoding → Watermark) ? Tape OUI pour lancer : ")
            if answer.strip() != "OUI":
                raise CommandError("Annulé.")

        done = 0
        for index, ep in enumerate(todo, start=1):
            label = f"[{index}/{len(todo)}] {ep.series.title} · épisode {ep.number}"
            self.stdout.write(f"{label} : réencodage lancé…")
            try:
                bunny.reencode_video(ep.bunny_video_id)
            except bunny.BunnyError as exc:
                self.stdout.write(self.style.ERROR(f"{label} : refusé par Bunny ({exc})."))
                self.stdout.write("Vérifie que « Keep original files » est activé dans la bibliothèque Bunny.")
                raise CommandError(f"Arrêt après {done} vidéo(s) réencodée(s).")

            result = self.wait_until_encoded(ep, opts["timeout"])
            if result == "failed":
                raise CommandError(f"{label} : l'encodage a échoué chez Bunny. Arrêt après {done} vidéo(s).")
            if result == "timeout":
                self.stdout.write(self.style.WARNING(f"{label} : toujours en cours après {opts['timeout']} s, on continue."))
            else:
                self.stdout.write(self.style.SUCCESS(f"{label} : terminé."))
            cache.set(DONE_KEY.format(ep.bunny_video_id), timezone.now().isoformat(), timeout=None)
            done += 1

        self.stdout.write(self.style.SUCCESS(f"Terminé : {done} vidéo(s) réencodée(s) avec le filigrane."))

    def wait_until_encoded(self, episode, timeout):
        """Attend la fin de l'encodage : 'ok', 'failed' ou 'timeout'. Met à jour durée et miniature."""
        time.sleep(20)  # laisse Bunny mettre la vidéo en file d'attente
        start = time.monotonic()
        end = start + timeout
        last_progress = -1
        started = False  # l'ancien état « terminé » reste visible quelques secondes après la demande
        while time.monotonic() < end:
            try:
                data = bunny.get_video(episode.bunny_video_id) or {}
            except bunny.BunnyError:
                time.sleep(15)
                continue
            state = data.get("status")
            progress = data.get("encodeProgress")
            if progress is not None and progress != last_progress:
                self.stdout.write(f"    encodage : {progress} %")
                last_progress = progress
            if state == bunny.FAILED:
                return "failed"
            if state != bunny.FINISHED or progress not in (None, 100):
                started = True
            elif started or time.monotonic() - start > 120:
                apply_video_data(episode, data)
                return "ok"
            time.sleep(15)
        return "timeout"
