"""Rapport PDF des transactions (A4 paysage, logo MelDrama, synthèse + détail).

Généré avec ReportLab (`pip install reportlab`). Les polices standard (Helvetica) suffisent :
aucun fichier de police n'est nécessaire sur le serveur.
"""

from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path

from django.utils import timezone

from apps.payments.models import Transaction

MAX_ROWS = 2000
LOGO_PATH = Path(__file__).resolve().parent / "static" / "backoffice" / "logo-pdf.png"

BRAND = "#E0262B"
BRAND_2 = "#FF8A00"
INK = "#15151D"
MUTED = "#6B6B7B"
LINE = "#E6E6EE"
SOFT = "#F6F6F9"
STATUS_COLORS = {
    "completed": "#1E8E4F",
    "failed": "#C62828",
    "cancelled": "#8A8A99",
    "expired": "#8A8A99",
    "pending": "#B26A00",
    "processing": "#B26A00",
    "refunded": "#3D5A80",
}


def money(amount, currency=""):
    """Montant enregistré → texte. Les dollars (carte) sont en centimes : 82 → « 0,82 USD »."""
    if currency == "USD":
        value = f"{(amount or 0) / 100:,.2f}".replace(",", " ").replace(".", ",")
        return f"{value} USD"
    value = f"{int(amount or 0):,}".replace(",", " ")
    return f"{value} {currency}".strip()


def _local(dt, fmt="%d/%m/%Y %H:%M"):
    return timezone.localtime(dt).strftime(fmt) if dt else "—"


def _country_label(t: Transaction) -> str:
    if t.country_id:
        return t.country.name
    return t.country_code or "—"


def build_transactions_pdf(transactions, *, period_label: str, filters_label: str, generated_by: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    )

    rows = list(transactions[: MAX_ROWS + 1])
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]

    # ------------------------------------------------------------ Synthèse
    completed = [t for t in rows if t.status == Transaction.STATUS_COMPLETED]
    finished = [t for t in rows if t.status in (
        Transaction.STATUS_COMPLETED, Transaction.STATUS_FAILED, Transaction.STATUS_CANCELLED, Transaction.STATUS_EXPIRED,
    )]
    success_rate = f"{100 * len(completed) / len(finished):.1f} %".replace(".", ",") if finished else "—"
    by_currency = defaultdict(lambda: {"amount": 0, "fees": 0, "net": 0, "count": 0})
    for t in completed:
        c = by_currency[t.currency]
        c["amount"] += t.amount or 0
        c["fees"] += t.fees or 0
        c["net"] += t.net_amount or 0
        c["count"] += 1
    status_counts = Counter(t.get_status_display() for t in rows)
    method_counts = Counter(t.get_method_display() for t in completed)
    country_rev = defaultdict(lambda: defaultdict(int))
    for t in completed:
        country_rev[_country_label(t)][t.currency] += t.amount or 0
    series_rev = defaultdict(lambda: defaultdict(int))
    for t in completed:
        series_rev[t.series.title if t.series_id else "Sans série (abonnement direct)"][t.currency] += t.amount or 0

    # ------------------------------------------------------------ Styles
    ink, muted, brand = colors.HexColor(INK), colors.HexColor(MUTED), colors.HexColor(BRAND)
    base = ParagraphStyle("base", fontName="Helvetica", fontSize=8.5, leading=11, textColor=ink)
    small = ParagraphStyle("small", parent=base, fontSize=7.5, leading=9.5, textColor=muted)
    h1 = ParagraphStyle("h1", parent=base, fontName="Helvetica-Bold", fontSize=18, leading=22)
    h2 = ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=11.5, leading=15, spaceBefore=6, spaceAfter=6)
    kpi_label = ParagraphStyle("kl", parent=small, textColor=muted)
    kpi_value = ParagraphStyle("kv", parent=base, fontName="Helvetica-Bold", fontSize=14, leading=18)
    right = ParagraphStyle("right", parent=base, alignment=TA_RIGHT)
    cell = ParagraphStyle("cell", parent=base, fontSize=7.6, leading=9.6, alignment=TA_LEFT)
    cell_r = ParagraphStyle("cellr", parent=cell, alignment=TA_RIGHT)
    cell_head = ParagraphStyle("ch", parent=cell, fontName="Helvetica-Bold", textColor=colors.white)

    buffer = BytesIO()
    page = landscape(A4)
    margin = 14 * mm
    doc = SimpleDocTemplate(
        buffer, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=26 * mm, bottomMargin=16 * mm,
        title="MelDrama — Rapport des transactions", author="MelDrama", subject=period_label,
    )
    width = page[0] - 2 * margin
    generated_at = timezone.localtime().strftime("%d/%m/%Y à %H:%M")

    def decorate(canvas, doc_):
        canvas.saveState()
        w, h = page
        # Bandeau de couleur en haut
        canvas.setFillColor(brand)
        canvas.rect(0, h - 4 * mm, w, 4 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.HexColor(BRAND_2))
        canvas.rect(w * 0.7, h - 4 * mm, w * 0.3, 4 * mm, stroke=0, fill=1)
        # Logo + nom
        if LOGO_PATH.exists():
            canvas.drawImage(str(LOGO_PATH), margin, h - 20 * mm, width=12 * mm, height=12 * mm, mask="auto")
        canvas.setFont("Helvetica-Bold", 13)
        canvas.setFillColor(ink)
        canvas.drawString(margin + 15 * mm, h - 13 * mm, "Mel")
        canvas.setFillColor(brand)
        canvas.drawString(margin + 15 * mm + canvas.stringWidth("Mel", "Helvetica-Bold", 13), h - 13 * mm, "Drama")
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(muted)
        canvas.drawString(margin + 15 * mm, h - 17.5 * mm, "Rapport des transactions")
        canvas.drawRightString(w - margin, h - 13 * mm, period_label)
        canvas.drawRightString(w - margin, h - 17.5 * mm, f"Généré le {generated_at}")
        # Pied de page
        canvas.setStrokeColor(colors.HexColor(LINE))
        canvas.line(margin, 11 * mm, w - margin, 11 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.drawString(margin, 7 * mm, "MelDrama — Document confidentiel, réservé à l'usage interne.")
        canvas.drawRightString(w - margin, 7 * mm, f"Page {doc_.page}")
        canvas.restoreState()

    story = []
    story.append(Paragraph("Rapport des transactions", h1))
    story.append(Paragraph(f"Période : <b>{period_label}</b> &nbsp;·&nbsp; Filtres : {filters_label} "
                           f"&nbsp;·&nbsp; Généré par {generated_by}", small))
    story.append(Spacer(1, 8))

    # ------------------------------------------------------------ Cartes de chiffres clés
    revenue_lines = "<br/>".join(money(v["amount"], cur) for cur, v in sorted(by_currency.items())) or "0"
    net_lines = "<br/>".join(money(v["net"] or (v["amount"] - v["fees"]), cur) for cur, v in sorted(by_currency.items())) or "0"
    fees_lines = "<br/>".join(money(v["fees"], cur) for cur, v in sorted(by_currency.items())) or "0"
    cards = [
        ("Transactions", f"{len(rows):,}".replace(",", " ")),
        ("Ventes réussies", f"{len(completed):,}".replace(",", " ")),
        ("Taux de réussite", success_rate),
        ("Montant encaissé", revenue_lines),
        ("Frais", fees_lines),
        ("Net", net_lines),
    ]
    card_cells = [[Paragraph(label, kpi_label), Paragraph(value, kpi_value)] for label, value in cards]
    kpi_table = Table([[c for c in card_cells]], colWidths=[width / len(cards)] * len(cards))
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(SOFT)),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor(LINE)),
        ("INNERGRID", (0, 0), (-1, -1), 0.6, colors.white),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
    ]))
    story.append(kpi_table)
    story.append(Spacer(1, 10))

    # ------------------------------------------------------------ Répartitions
    def mini_table(title, data, col_titles):
        body = [[Paragraph(f"<b>{t}</b>", cell) for t in col_titles]]
        for label, value in data:
            body.append([Paragraph(str(label), cell), Paragraph(str(value), cell_r)])
        if len(body) == 1:
            body.append([Paragraph("Aucune donnée", small), Paragraph("", cell)])
        t = Table(body, colWidths=[width / 4 * 0.62 - 4, width / 4 * 0.38 - 4])
        t.setStyle(TableStyle([
            ("LINEBELOW", (0, 0), (-1, 0), 0.8, ink),
            ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.HexColor(LINE)),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ]))
        return [Paragraph(title, h2), t]

    def multi_currency(d):
        return " + ".join(money(v, c) for c, v in sorted(d.items()))

    blocks = [
        mini_table("Par statut", status_counts.most_common(), ["Statut", "Nombre"]),
        mini_table("Ventes par moyen de paiement", method_counts.most_common(), ["Moyen", "Ventes"]),
        mini_table(
            "Revenus par pays",
            sorted(((k, multi_currency(v)) for k, v in country_rev.items()),
                   key=lambda x: -sum(country_rev[x[0]].values()))[:8],
            ["Pays", "Montant"],
        ),
        mini_table(
            "Revenus par série",
            sorted(((k, multi_currency(v)) for k, v in series_rev.items()),
                   key=lambda x: -sum(series_rev[x[0]].values()))[:8],
            ["Série", "Montant"],
        ),
    ]
    grid = Table([[b for b in blocks]], colWidths=[width / 4] * 4)
    grid.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(KeepTogether(grid))
    story.append(Spacer(1, 12))

    # ------------------------------------------------------------ Détail
    story.append(Paragraph("Détail des transactions", h2))
    header = ["Date", "Client", "Offre / Série", "Moyen", "Pays", "Référence", "Montant", "Statut"]
    data = [[Paragraph(h, cell_head) for h in header]]
    status_styles = []
    for i, t in enumerate(rows, start=1):
        client = f"{t.user.full_name or ''}<br/><font color='{MUTED}'>{t.user.email}</font>" if t.user.full_name else t.user.email
        offer = t.plan.name if t.plan_id else "—"
        if t.series_id:
            offer += f"<br/><font color='{MUTED}'>{t.series.title}</font>"
        method = t.get_method_display() + (f"<br/><font color='{MUTED}'>{t.operator.name}</font>" if t.operator_id else "")
        ref = (t.reference or str(t.public_id))[:18]
        color = STATUS_COLORS.get(t.status, MUTED)
        data.append([
            Paragraph(_local(t.created_at), cell),
            Paragraph(client, cell),
            Paragraph(offer, cell),
            Paragraph(method, cell),
            Paragraph(_country_label(t), cell),
            Paragraph(f"<font face='Courier' size='7'>{ref}</font>", cell),
            Paragraph(f"<b>{money(t.amount, t.currency)}</b>", cell_r),
            Paragraph(f"<font color='{color}'><b>{t.get_status_display()}</b></font>", cell),
        ])
        if i % 2 == 0:
            status_styles.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor(SOFT)))
    if len(data) == 1:
        data.append([Paragraph("Aucune transaction pour cette période et ces filtres.", small)] + [""] * 7)
    col = [0.11, 0.2, 0.17, 0.12, 0.1, 0.11, 0.1, 0.09]
    detail = Table(data, colWidths=[width * c for c in col], repeatRows=1)
    detail.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), ink),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.HexColor(LINE)),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        *status_styles,
    ]))
    story.append(detail)
    if truncated:
        story.append(Spacer(1, 6))
        story.append(Paragraph(
            f"Le rapport est limité aux {MAX_ROWS} transactions les plus récentes. "
            "Réduisez la période ou ajoutez des filtres pour obtenir le reste.", small,
        ))

    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
    return buffer.getvalue()
