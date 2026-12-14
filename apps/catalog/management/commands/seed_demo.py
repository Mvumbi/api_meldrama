"""Crée 5 séries de démonstration pour tester l'application.

    python manage.py seed_demo                 # crée (ou complète) les données de test
    python manage.py seed_demo --reset         # supprime puis recrée les séries de test
    python manage.py seed_demo --episodes 20   # nombre d'épisodes par série (12 par défaut)
    python manage.py seed_demo --update-videos # remplace les vidéos des épisodes de test existants
    python manage.py seed_demo --video-url https://.../master.m3u8

Les affiches et bannières sont générées automatiquement (dégradé + titre).
Tu pourras ensuite remplacer images et vidéos depuis l'admin Django.
"""

import io

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.db import transaction
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from apps.catalog.models import Banner, Category, Episode, PlatformSettings, Series

# Vidéos de test : extraits de 2 minutes de « Tears of Steel » (court-métrage en prises de vue
# réelles, licence Creative Commons, Blender Foundation), servis en HLS par le serveur de démo
# Unified Streaming. vbegin/vend découpent le film à la volée : chaque épisode est un extrait différent.
# Uniquement pour les tests : remplace-les par tes propres vidéos dans l'admin.
DEFAULT_VIDEO_URL = (
    "https://demo.unified-streaming.com/k8s/features/stable/video/tears-of-steel/"
    "tears-of-steel.ism/.m3u8?vbegin={begin}&vend={end}"
)
CLIP_SECONDS = 120  # 2 minutes par épisode
FILM_SECONDS = 720  # durée utile du film : 6 extraits différents


def _episode_video(template, series_index, number):
    """Adresse de la vidéo d'un épisode. Les séries commencent à des extraits différents."""
    if "{begin}" not in template:
        return template
    clips = FILM_SECONDS // CLIP_SECONDS
    begin = ((series_index * 2 + number - 1) % clips) * CLIP_SECONDS
    return template.format(begin=begin, end=begin + CLIP_SECONDS)

CATEGORIES = [
    ("Romance", "romance"),
    ("Vengeance", "vengeance"),
    ("Famille", "famille"),
    ("Milliardaire", "milliardaire"),
    ("Trahison", "trahison"),
]

SERIES = [
    {
        "slug": "l-amant-de-ma-femme",
        "title": "L'amant de ma femme",
        "synopsis": (
            "David pensait avoir le mariage parfait avec Victoria. Jusqu'au soir où un message "
            "lui révèle l'existence de Jonathan, son meilleur ami. Entre aveux interdits et "
            "mensonges, plus rien ne sera comme avant."
        ),
        "categories": ["romance", "trahison"],
        "colors": ((128, 16, 48), (20, 10, 30)),
        "banner": ("L'amant de ma femme", "Un aveu qui va tout détruire"),
    },
    {
        "slug": "la-milliardaire-cachee",
        "title": "La milliardaire cachée",
        "synopsis": (
            "Serveuse dans un maquis de Brazzaville, Grâce découvre le jour de ses 25 ans qu'elle "
            "est l'unique héritière d'un empire pétrolier. Mais ceux qui l'ont humiliée ignorent "
            "encore qui elle est vraiment."
        ),
        "categories": ["milliardaire", "vengeance"],
        "colors": ((184, 120, 20), (40, 18, 8)),
        "banner": ("La milliardaire cachée", "Elle servait leurs tables, elle va acheter leur empire"),
    },
    {
        "slug": "le-retour-de-l-epouse-rejetee",
        "title": "Le retour de l'épouse rejetée",
        "synopsis": (
            "Chassée par sa belle-famille le jour de son mariage, Nadia disparaît. Cinq ans plus "
            "tard, elle revient à Kinshasa, puissante et méconnaissable, bien décidée à leur faire "
            "payer chaque larme."
        ),
        "categories": ["vengeance", "famille"],
        "colors": ((30, 60, 140), (8, 10, 30)),
        "banner": ("Le retour de l'épouse rejetée", "Cinq ans après, elle revient pour se venger"),
    },
    {
        "slug": "mariage-arrange-a-kinshasa",
        "title": "Mariage arrangé à Kinshasa",
        "synopsis": (
            "Pour sauver l'entreprise familiale, Merveille doit épouser un homme qu'elle n'a jamais "
            "vu. Le jour de la cérémonie, elle découvre que c'est l'inconnu qu'elle a giflé la veille."
        ),
        "categories": ["romance", "famille"],
        "colors": ((200, 60, 110), (40, 8, 30)),
        "banner": None,
    },
    {
        "slug": "le-secret-du-pdg",
        "title": "Le secret du PDG",
        "synopsis": (
            "Nouvelle assistante du redoutable PDG Christian Okemba, Sarah découvre un secret qui "
            "pourrait faire tomber tout le groupe. Doit-elle le protéger, ou tomber amoureuse de lui ?"
        ),
        "categories": ["milliardaire", "romance"],
        "colors": ((20, 110, 100), (6, 22, 24)),
        "banner": None,
    },
]


def _font(size):
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow ancien
        return ImageFont.load_default()


def _wrap(draw, text, font, max_width):
    words, lines, line = text.split(), [], ""
    for word in words:
        candidate = f"{line} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _poster(title, subtitle, colors, size):
    width, height = size
    top, bottom = colors
    img = Image.new("RGB", size)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        color = tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3))
        draw.line([(0, y), (width, y)], fill=color)
    # Halo lumineux décoratif
    r = int(min(width, height) * 0.45)
    cx, cy = int(width * 0.72), int(height * 0.28)
    halo = Image.new("L", size, 0)
    ImageDraw.Draw(halo).ellipse([cx - r, cy - r, cx + r, cy + r], fill=55)
    halo = halo.filter(ImageFilter.GaussianBlur(radius=r // 2))
    img.paste((255, 225, 235), mask=halo)

    title_font = _font(int(width * (0.085 if height > width else 0.055)))
    small_font = _font(int(width * (0.04 if height > width else 0.026)))
    margin = int(width * 0.08)
    lines = _wrap(draw, title.upper(), title_font, width - 2 * margin)
    line_h = int(title_font.size * 1.15) if hasattr(title_font, "size") else 40
    y = height - margin - line_h * len(lines) - int(small_font.size * 2.2 if hasattr(small_font, "size") else 40)
    draw.text((margin, y - int(line_h * 0.9)), "MELDRAMA ORIGINAL", font=small_font, fill=(255, 200, 120))
    for line in lines:
        draw.text((margin, y), line, font=title_font, fill=(255, 255, 255))
        y += line_h
    if subtitle:
        draw.text((margin, y + 8), subtitle, font=small_font, fill=(235, 235, 240))

    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=86, optimize=True)
    return ContentFile(buffer.getvalue())


class Command(BaseCommand):
    help = "Crée 5 séries de démonstration (catégories, épisodes, bannières) pour tester l'application."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Supprime d'abord les séries de démonstration.")
        parser.add_argument("--episodes", type=int, default=12, help="Nombre d'épisodes par série (défaut : 12).")
        parser.add_argument(
            "--video-url",
            default=DEFAULT_VIDEO_URL,
            help="Flux HLS des épisodes ({begin} et {end} sont remplacés par l'extrait de chaque épisode).",
        )
        parser.add_argument(
            "--update-videos",
            action="store_true",
            help="Met à jour la vidéo et la durée des épisodes de test déjà créés (images et séries intactes).",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        episodes_count = max(1, min(options["episodes"], 200))
        video_url = options["video_url"]
        slugs = [s["slug"] for s in SERIES]

        if options["reset"]:
            Banner.objects.filter(series__slug__in=slugs).delete()
            deleted, _ = Series.objects.filter(slug__in=slugs).delete()
            self.stdout.write(f"Anciennes données de démonstration supprimées ({deleted} objets).")

        PlatformSettings.load()
        categories = {}
        for order, (name, slug) in enumerate(CATEGORIES):
            categories[slug], _ = Category.objects.get_or_create(
                slug=slug, defaults={"name": name, "order": order, "is_active": True}
            )

        created = 0
        updated_videos = 0
        for series_index, data in enumerate(SERIES):
            series = Series.objects.filter(slug=data["slug"]).first()
            if series is None:
                series = Series(slug=data["slug"], title=data["title"], synopsis=data["synopsis"], is_published=True)
                series.cover_vertical.save(
                    f"{data['slug']}-poster.jpg",
                    _poster(data["title"], "", data["colors"], (720, 1080)),
                    save=False,
                )
                series.cover_horizontal.save(
                    f"{data['slug']}-wide.jpg",
                    _poster(data["title"], "", data["colors"], (1280, 720)),
                    save=False,
                )
                series.save()
                created += 1
            series.categories.set([categories[c] for c in data["categories"]])

            for number in range(1, episodes_count + 1):
                url = _episode_video(video_url, series_index, number)
                duration = CLIP_SECONDS if "{begin}" in video_url else 120
                episode, was_created = Episode.objects.get_or_create(
                    series=series,
                    number=number,
                    defaults={
                        "title": f"Épisode {number}",
                        "duration_seconds": duration,
                        "hls_path": url,
                        "status": Episode.STATUS_READY,
                        "is_published": True,
                    },
                )
                if options["update_videos"] and not was_created:
                    episode.hls_path = url
                    episode.duration_seconds = duration
                    episode.save(update_fields=["hls_path", "duration_seconds"])
                    updated_videos += 1

            if data["banner"] and not Banner.objects.filter(series=series).exists():
                title, subtitle = data["banner"]
                banner = Banner(title=title, subtitle=subtitle, series=series, order=len(Banner.objects.all()))
                banner.image.save(
                    f"{data['slug']}-banner.jpg",
                    _poster(title, subtitle, data["colors"], (1280, 720)),
                    save=False,
                )
                banner.save()

        self.stdout.write(self.style.SUCCESS(
            f"Terminé : {len(SERIES)} séries de démonstration ({created} nouvelles), "
            f"{episodes_count} épisodes chacune, {len(CATEGORIES)} catégories, bannières incluses."
        ))
        if updated_videos:
            self.stdout.write(self.style.SUCCESS(f"{updated_videos} épisodes mis à jour avec les nouvelles vidéos."))
        self.stdout.write(
            "Remplace les images et les vidéos dans l'admin : Catalogue → Séries / Épisodes / Bannières."
        )
