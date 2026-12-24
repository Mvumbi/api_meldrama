"""Rapport PDF des transactions — format A4 portrait, présentation adaptée à un audit.

Contenu : identification du document (numéro, période, filtres, auteur, empreinte SHA-256), synthèse,
encaissements séparés par canal et par devise (Mobile Money / Reeserva : XAF, XOF, CDF ; carte / MaishaPay :
USD), répartitions, détail ligne par ligne, puis bloc de visa. Pagination « Page x sur y ».

Généré avec ReportLab ; polices standard (Helvetica) : aucun fichier de police n'est nécessaire.
"""

import hashlib
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from apps.payments.models import Transaction

MAX_ROWS = 2000
LOGO_PATH = Path(__file__).resolve().parent / "static" / "backoffice" / "logo-pdf.png"
PUBLISHER = "Yebapay Group SAS"

BRAND = "#E0262B"
INK = "#15151D"
MUTED = "#5F6270"
LINE = "#DADCE3"
SOFT = "#F4F5F8"
HEAD = "#1F2430"
STATUS_COLORS = {
    "completed": "#1E7B45",
    "failed": "#B42318",
    "cancelled": "#6B6F7B",
    "expired": "#6B6F7B",
    "pending": "#9A5B00",
    "processing": "#9A5B00",
    "refunded": "#3D5A80",
}

# Canaux d'encaissement : chaque devise n'est comptée qu'avec son moyen de paiement.
CHANNELS = [
    ("Mobile Money", "Reeserva", Transaction.METHOD_MOBILE_MONEY, ("XAF", "XOF", "CDF")),
    ("Carte bancaire", "MaishaPay", Transaction.METHOD_CARD, ("USD",)),
    ("Paiement Chariow", "Chariow", Transaction.METHOD_PARTNER, (settings.CHARIOW_CURRENCY or "USD",)),
]


def money(amount, currency=""):
    """Montant enregistré → texte. Les dollars (carte) sont en centimes : 82 → « 0,82 USD »."""
    if currency == "USD":
        value = f"{(amount or 0) / 100:,.2f}".replace(",", " ").replace(".", ",")
        return f"{value} USD"
    value = f"{int(amount or 0):,}".replace(",", " ")
    return f"{value} {currency}".strip()


def _n(value):
    return f"{int(value or 0):,}".replace(",", " ")


def _local(dt, fmt="%d/%m/%Y %H:%M"):
    return timezone.localtime(dt).strftime(fmt) if dt else "—"


def _country_label(t: Transaction) -> str:
    if t.country_id:
        return t.country.name
    return t.country_code or "—"


def _in_channel(t: Transaction):
    for label, provider, method, currencies in CHANNELS:
        if t.method == method and t.currency in currencies:
            return label, provider
    return None


def _esc(text) -> str:
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_transactions_pdf(transactions, *, period_label: str, filters_label: str, generated_by: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    rows = list(transactions[: MAX_ROWS + 1])
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    now = timezone.localtime()

    # ------------------------------------------------------------ Calculs
    completed = [t for t in rows if t.status == Transaction.STATUS_COMPLETED]
    finished = [t for t in rows if t.status in (
        Transaction.STATUS_COMPLETED, Transaction.STATUS_FAILED, Transaction.STATUS_CANCELLED, Transaction.STATUS_EXPIRED,
    )]
    success_rate = f"{100 * len(completed) / len(finished):.1f} %".replace(".", ",") if finished else "—"

    channel_totals = {
        (label, cur): {"count": 0, "amount": 0, "fees": 0, "net": 0}
        for label, _p, _m, currencies in CHANNELS for cur in currencies
    }
    outside = 0
    for t in completed:
        ch = _in_channel(t)
        if ch is None:
            outside += 1
            continue
        c = channel_totals[(ch[0], t.currency)]
        c["count"] += 1
        c["amount"] += t.amount or 0
        c["fees"] += t.fees or 0
        c["net"] += t.net_amount or max(0, (t.amount or 0) - (t.fees or 0))

    status_counts = Counter(t.get_status_display() for t in rows)
    country_rev = defaultdict(lambda: defaultdict(int))
    for t in completed:
        if _in_channel(t):
            country_rev[_country_label(t)][t.currency] += t.amount or 0

    # Empreinte du contenu : permet de prouver que le rapport n'a pas été modifié.
    fingerprint_src = "\n".join(
        f"{t.public_id}|{t.reference}|{t.status}|{t.amount}|{t.currency}|{t.created_at:%Y%m%d%H%M%S}" for t in rows
    )
    fingerprint = hashlib.sha256(fingerprint_src.encode()).hexdigest()
    doc_number = f"RPT-{now:%Y%m%d-%H%M%S}-{fingerprint[:6].upper()}"

    # ------------------------------------------------------------ Styles
    ink, muted, brand = colors.HexColor(INK), colors.HexColor(MUTED), colors.HexColor(BRAND)
    base = ParagraphStyle("base", fontName="Helvetica", fontSize=8.6, leading=11.4, textColor=ink)
    small = ParagraphStyle("small", parent=base, fontSize=7.4, leading=9.6, textColor=muted)
    title = ParagraphStyle("title", parent=base, fontName="Helvetica-Bold", fontSize=17, leading=21)
    h2 = ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=10.5, leading=14, spaceBefore=10, spaceAfter=5)
    cell = ParagraphStyle("cell", parent=base, fontSize=7.5, leading=9.4, alignment=TA_LEFT)
    cell_r = ParagraphStyle("cellr", parent=cell, alignment=TA_RIGHT)
    cell_b = ParagraphStyle("cellb", parent=cell, fontName="Helvetica-Bold")
    cell_br = ParagraphStyle("cellbr", parent=cell_b, alignment=TA_RIGHT)
    head = ParagraphStyle("head", parent=cell, fontName="Helvetica-Bold", textColor=colors.white)
    head_r = ParagraphStyle("headr", parent=head, alignment=TA_RIGHT)

    page = A4
    margin = 15 * mm
    width = page[0] - 2 * margin
    buffer = BytesIO()

    def grid_style(extra=()):
        return TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(HEAD)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.HexColor(LINE)),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor(LINE)),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            *extra,
        ])

    class NumberedCanvas(rl_canvas.Canvas):
        """Ajoute « Page x sur y » une fois le nombre total de pages connu."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self._decorate(total)
                super().showPage()
            super().save()

        def _decorate(self, total):
            w, h = page
            self.saveState()
            # En-tête
            self.setFillColor(brand)
            self.rect(margin, h - 12 * mm, 18 * mm, 1.2 * mm, stroke=0, fill=1)
            if LOGO_PATH.exists():
                self.drawImage(str(LOGO_PATH), margin, h - 24 * mm, width=9 * mm, height=9 * mm, mask="auto")
            self.setFont("Helvetica-Bold", 11)
            self.setFillColor(ink)
            self.drawString(margin + 11 * mm, h - 18.5 * mm, "MelDrama")
            self.setFont("Helvetica", 7.2)
            self.setFillColor(muted)
            self.drawString(margin + 11 * mm, h - 22.3 * mm, f"Édité par {PUBLISHER}")
            self.drawRightString(w - margin, h - 18.5 * mm, f"Rapport des transactions · {period_label}")
            self.drawRightString(w - margin, h - 22.3 * mm, f"N° {doc_number}")
            self.setStrokeColor(colors.HexColor(LINE))
            self.setLineWidth(0.5)
            self.line(margin, h - 26 * mm, w - margin, h - 26 * mm)
            # Pied de page
            self.line(margin, 14 * mm, w - margin, 14 * mm)
            self.setFont("Helvetica", 6.8)
            self.drawString(margin, 10 * mm, "Document confidentiel — généré automatiquement depuis le tableau de bord MelDrama.")
            self.drawString(margin, 6.8 * mm, f"Empreinte SHA-256 : {fingerprint}")
            self.drawRightString(w - margin, 10 * mm, f"Page {self._pageNumber} sur {total}")
            self.restoreState()

    doc = SimpleDocTemplate(
        buffer, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=31 * mm, bottomMargin=20 * mm,
        title=f"MelDrama — Rapport des transactions {period_label}", author=f"MelDrama · {PUBLISHER}",
        subject=f"Rapport {doc_number}", creator="Tableau de bord MelDrama",
    )

    story = []
    story.append(Paragraph("Rapport des transactions", title))
    story.append(Spacer(1, 6))

    # ------------------------------------------------------------ Identification du document
    ident = [
        ["Numéro du rapport", doc_number, "Période", period_label],
        ["Généré le", now.strftime("%d/%m/%Y à %H:%M"), "Généré par", generated_by],
        ["Filtres appliqués", filters_label, "Transactions incluses", _n(len(rows)) + (" (limite atteinte)" if truncated else "")],
    ]
    t = Table([[Paragraph(a, small), Paragraph(_esc(b), cell_b), Paragraph(c, small), Paragraph(_esc(d), cell_b)]
               for a, b, c, d in ident], colWidths=[width * 0.17, width * 0.33, width * 0.17, width * 0.33])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(SOFT)),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor(LINE)),
        ("LINEBELOW", (0, 0), (-1, -2), 0.3, colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(t)

    # ------------------------------------------------------------ 1. Synthèse
    story.append(Paragraph("1. Synthèse", h2))
    failed = sum(1 for x in rows if x.status == Transaction.STATUS_FAILED)
    open_ = sum(1 for x in rows if x.status in Transaction.OPEN_STATUSES)
    other = len(rows) - len(completed) - failed - open_
    synth = [
        [Paragraph(x, head_r if i else head) for i, x in enumerate(
            ["Indicateur", "Transactions", "Réussies", "Échouées", "Annulées / expirées", "En cours", "Taux de réussite"])],
        [Paragraph("Total", cell_b)] + [Paragraph(v, cell_r) for v in (
            _n(len(rows)), _n(len(completed)), _n(failed), _n(other), _n(open_), success_rate)],
    ]
    st = Table(synth, colWidths=[width * 0.16] + [width * 0.14] * 6)
    st.setStyle(grid_style())
    story.append(st)
    story.append(Paragraph("Taux de réussite = réussies ÷ transactions terminées (réussies, échouées, annulées, expirées).", small))

    # ------------------------------------------------------------ 2. Encaissements par canal et devise
    story.append(Paragraph("2. Encaissements par canal et par devise", h2))
    data = [[Paragraph(x, head_r if i >= 3 else head) for i, x in enumerate(
        ["Canal", "Prestataire", "Devise", "Paiements", "Montant encaissé", "Frais", "Net"])]]
    extra = []
    for label, provider, _m, currencies in CHANNELS:
        start = len(data)
        for cur in currencies:
            c = channel_totals[(label, cur)]
            data.append([
                Paragraph(label, cell_b), Paragraph(provider, cell), Paragraph(cur, cell_b),
                Paragraph(_n(c["count"]), cell_r), Paragraph(money(c["amount"], cur), cell_br),
                Paragraph(money(c["fees"], cur), cell_r), Paragraph(money(c["net"], cur), cell_r),
            ])
        if len(currencies) > 1:
            extra += [("SPAN", (0, start), (0, len(data) - 1)), ("SPAN", (1, start), (1, len(data) - 1)),
                      ("VALIGN", (0, start), (1, len(data) - 1), "MIDDLE")]
        extra.append(("LINEBELOW", (0, len(data) - 1), (-1, len(data) - 1), 0.8, colors.HexColor("#9AA0AE")))
    ct = Table(data, colWidths=[width * 0.16, width * 0.13, width * 0.09, width * 0.11, width * 0.19, width * 0.15, width * 0.17])
    ct.setStyle(grid_style(extra))
    story.append(ct)
    story.append(Paragraph(
        "Chaque devise est totalisée séparément, sans conversion. Mobile Money : franc CFA d’Afrique centrale (XAF), "
        "franc CFA d’Afrique de l’Ouest (XOF), franc congolais (CDF). Carte bancaire : dollar américain (USD).", small))
    if outside:
        story.append(Paragraph(
            f"{_n(outside)} paiement(s) réussi(s) hors de ces canaux (anciens prestataires) figurent dans le détail "
            "mais ne sont pas inclus dans les totaux ci-dessus.", small))

    # ------------------------------------------------------------ 3. Répartitions
    story.append(Paragraph("3. Répartitions", h2))
    half = (width - 6 * mm) / 2

    def small_table(header, items, empty):
        body = [[Paragraph(header[0], head), Paragraph(header[1], head_r)]]
        for label, value in items:
            body.append([Paragraph(_esc(label), cell), Paragraph(value, cell_r)])
        if len(body) == 1:
            body.append([Paragraph(empty, small), Paragraph("", cell)])
        tb = Table(body, colWidths=[half * 0.55, half * 0.45])
        tb.setStyle(grid_style())
        return tb

    status_table = small_table(["Statut", "Transactions"], [(k, _n(v)) for k, v in status_counts.most_common()],
                               "Aucune transaction")
    country_items = sorted(country_rev.items(), key=lambda kv: -len(kv[1]) - sum(kv[1].values()) / 1e9)[:12]
    country_table = small_table(
        ["Pays", "Montant encaissé"],
        [(k, "<br/>".join(money(v, c) for c, v in sorted(cur.items()))) for k, cur in country_items],
        "Aucun encaissement",
    )
    pair = Table([[status_table, country_table]], colWidths=[half + 3 * mm, half + 3 * mm])
    pair.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (0, 0), 6 * mm), ("RIGHTPADDING", (1, 0), (1, 0), 0)]))
    story.append(KeepTogether(pair))

    # ------------------------------------------------------------ 4. Détail
    story.append(Paragraph("4. Détail des transactions", h2))
    header = ["Date", "Référence", "Client", "Offre", "Moyen · pays", "Montant", "Statut"]
    data = [[Paragraph(h, head_r if h == "Montant" else head) for h in header]]
    zebra = []
    for i, t in enumerate(rows, start=1):
        client = _esc(t.user.email)
        if t.user.full_name:
            client = f"{_esc(t.user.full_name)}<br/><font color='{MUTED}'>{client}</font>"
        offer = _esc(t.plan.name if t.plan_id else "—")
        if t.series_id:
            offer += f"<br/><font color='{MUTED}'>{_esc(t.series.title)}</font>"
        method = t.get_method_display()
        if t.operator_id:
            method += f" {_esc(t.operator.name)}"
        method += f"<br/><font color='{MUTED}'>{_esc(_country_label(t))}</font>"
        ref = _esc(t.reference or str(t.public_id))
        color = STATUS_COLORS.get(t.status, MUTED)
        data.append([
            Paragraph(_local(t.created_at, "%d/%m/%Y<br/>%H:%M"), cell),
            Paragraph(f"<font face='Courier' size='6.6'>{ref[:24]}</font>", cell),
            Paragraph(client, cell),
            Paragraph(offer, cell),
            Paragraph(method, cell),
            Paragraph(f"<b>{money(t.amount, t.currency)}</b>", cell_r),
            Paragraph(f"<font color='{color}'><b>{t.get_status_display()}</b></font>", cell),
        ])
        if i % 2 == 0:
            zebra.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor(SOFT)))
    if len(data) == 1:
        data.append([Paragraph("Aucune transaction pour cette période et ces filtres.", small)] + [""] * 6)
        zebra.append(("SPAN", (0, 1), (-1, 1)))
    cols = [0.11, 0.17, 0.24, 0.13, 0.14, 0.12, 0.09]
    detail = Table(data, colWidths=[width * c for c in cols], repeatRows=1)
    detail.setStyle(grid_style(zebra))
    story.append(detail)
    if truncated:
        story.append(Spacer(1, 4))
        story.append(Paragraph(
            f"Le rapport est limité aux {MAX_ROWS} transactions les plus récentes. "
            "Réduisez la période ou ajoutez des filtres pour obtenir le reste.", small))

    # ------------------------------------------------------------ Visa
    story.append(Spacer(1, 14))
    box_w = (width - 8 * mm) / 2
    visa = Table([[
        Paragraph(f"<b>Établi par</b><br/>{_esc(generated_by)}<br/><br/>Date et signature :", cell),
        Paragraph("<b>Vérifié par</b><br/>Nom et fonction :<br/><br/>Date et signature :", cell),
    ]], colWidths=[box_w, box_w], rowHeights=[26 * mm])
    visa.setStyle(TableStyle([
        ("BOX", (0, 0), (0, 0), 0.5, colors.HexColor(LINE)), ("BOX", (1, 0), (1, 0), 0.5, colors.HexColor(LINE)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 6), ("LEFTPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(KeepTogether([
        Paragraph("Visa", h2),
        Paragraph("Les montants proviennent des confirmations des prestataires de paiement (Reeserva, MaishaPay). "
                  "L’empreinte SHA-256 en pied de page permet de vérifier que la liste des transactions n’a pas été modifiée.",
                  small),
        Spacer(1, 6),
        visa,
    ]))

    doc.build(story, canvasmaker=NumberedCanvas)
    return buffer.getvalue()
