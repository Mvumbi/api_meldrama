"""Exports PDF des listes du tableau de bord (utilisateurs, abonnements, tarifs), à l'identité MelDrama.

Mise en page commune : bandeau sombre avec le logo et un trait rouge MelDrama, titre, bloc d'identification
(numéro, date, auteur, filtres), cartes de chiffres clés, tableaux à en-tête sombre et lignes alternées,
pied de page « Page x sur y » avec l'empreinte SHA-256 du contenu.

Généré avec ReportLab ; polices standard (Helvetica) : aucun fichier de police n'est nécessaire.
"""

import hashlib
from dataclasses import dataclass, field
from io import BytesIO

from django.utils import timezone

from .reports import BRAND, HEAD, INK, LINE, LOGO_PATH, MUTED, PUBLISHER, SOFT, _esc

DARK = "#0E0E14"
GOLD = "#E8B44A"
GREEN = "#1E7B45"
RED = "#B42318"
AMBER = "#9A5B00"
BLUE = "#3D5A80"


@dataclass
class Cell:
    """Cellule enrichie : texte principal, ligne secondaire grise, couleur et gras éventuels."""

    text: str
    sub: str = ""
    color: str = ""
    bold: bool = False
    mono: bool = False


@dataclass
class Column:
    header: str
    width: float  # part de la largeur utile (les parts sont normalisées)
    align: str = "left"  # left | right | center


@dataclass
class TableSpec:
    heading: str
    columns: list
    rows: list
    empty: str = "Aucun élément."
    note: str = ""


@dataclass
class ListReport:
    title: str
    doc_prefix: str
    subtitle: str = ""
    meta: list = field(default_factory=list)  # [(libellé, valeur)]
    kpis: list = field(default_factory=list)  # [(libellé, valeur, accent)] accent : couleur hexadécimale
    tables: list = field(default_factory=list)  # [TableSpec]
    notes: list = field(default_factory=list)
    landscape: bool = False


def build_list_pdf(report: ListReport) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    now = timezone.localtime()
    page = landscape(A4) if report.landscape else A4
    margin = 14 * mm
    width = page[0] - 2 * margin

    # Empreinte du contenu : prouve que le document n'a pas été modifié.
    flat = []
    for spec in report.tables:
        for row in spec.rows:
            flat.append("|".join(c.text if isinstance(c, Cell) else str(c) for c in row))
    fingerprint = hashlib.sha256("\n".join(flat).encode()).hexdigest()
    doc_number = f"{report.doc_prefix}-{now:%Y%m%d-%H%M%S}-{fingerprint[:6].upper()}"

    ink, muted, brand = colors.HexColor(INK), colors.HexColor(MUTED), colors.HexColor(BRAND)
    base = ParagraphStyle("base", fontName="Helvetica", fontSize=8.6, leading=11.4, textColor=ink)
    small = ParagraphStyle("small", parent=base, fontSize=7.4, leading=9.8, textColor=muted)
    title = ParagraphStyle("title", parent=base, fontName="Helvetica-Bold", fontSize=20, leading=24)
    subtitle = ParagraphStyle("subtitle", parent=base, fontSize=9.5, leading=13, textColor=muted)
    h2 = ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=11, leading=15, spaceBefore=12, spaceAfter=6)
    cell_l = ParagraphStyle("cell", parent=base, fontSize=7.8, leading=10, alignment=TA_LEFT)
    cell_r = ParagraphStyle("cellr", parent=cell_l, alignment=TA_RIGHT)
    cell_c = ParagraphStyle("cellc", parent=cell_l, alignment=TA_CENTER)
    head_l = ParagraphStyle("head", parent=cell_l, fontName="Helvetica-Bold", textColor=colors.white, fontSize=7.6)
    head_r = ParagraphStyle("headr", parent=head_l, alignment=TA_RIGHT)
    head_c = ParagraphStyle("headc", parent=head_l, alignment=TA_CENTER)
    kpi_label = ParagraphStyle("kpil", parent=base, fontSize=7.2, leading=9, textColor=muted)
    kpi_value = ParagraphStyle("kpiv", parent=base, fontName="Helvetica-Bold", fontSize=15, leading=18)
    meta_label = ParagraphStyle("metal", parent=small, fontSize=7.2)
    meta_value = ParagraphStyle("metav", parent=base, fontName="Helvetica-Bold", fontSize=8.4)

    styles = {"left": (cell_l, head_l), "right": (cell_r, head_r), "center": (cell_c, head_c)}

    def render(value, align):
        style = styles.get(align, styles["left"])[0]
        if not isinstance(value, Cell):
            return Paragraph(_esc(value if value not in (None, "") else "—"), style)
        text = _esc(value.text if value.text not in (None, "") else "—")
        if value.mono:
            text = f"<font face='Courier' size='7'>{text}</font>"
        if value.bold:
            text = f"<b>{text}</b>"
        if value.color:
            text = f"<font color='{value.color}'>{text}</font>"
        if value.sub:
            text += f"<br/><font color='{MUTED}' size='6.8'>{_esc(value.sub)}</font>"
        return Paragraph(text, style)

    class NumberedCanvas(rl_canvas.Canvas):
        """Bandeau, pied de page et « Page x sur y » une fois le nombre total de pages connu."""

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
            band = 20 * mm
            self.saveState()
            # Bandeau sombre + trait rouge MelDrama
            self.setFillColor(colors.HexColor(DARK))
            self.rect(0, h - band, w, band, stroke=0, fill=1)
            self.setFillColor(brand)
            self.rect(0, h - band - 1.4 * mm, w, 1.4 * mm, stroke=0, fill=1)
            self.setFillColor(colors.HexColor(GOLD))
            self.rect(0, h - band - 1.4 * mm, 26 * mm, 1.4 * mm, stroke=0, fill=1)
            if LOGO_PATH.exists():
                self.drawImage(str(LOGO_PATH), margin, h - band + 4.5 * mm, width=11 * mm, height=11 * mm, mask="auto")
            self.setFillColor(colors.white)
            self.setFont("Helvetica-Bold", 13)
            self.drawString(margin + 14 * mm, h - band + 10.5 * mm, "MelDrama")
            self.setFont("Helvetica", 7.2)
            self.setFillColor(colors.HexColor("#B9BCC7"))
            self.drawString(margin + 14 * mm, h - band + 6 * mm, f"Tableau de bord · édité par {PUBLISHER}")
            self.setFillColor(colors.white)
            self.setFont("Helvetica-Bold", 9)
            self.drawRightString(w - margin, h - band + 10.5 * mm, report.title)
            self.setFont("Helvetica", 7.2)
            self.setFillColor(colors.HexColor("#B9BCC7"))
            self.drawRightString(w - margin, h - band + 6 * mm, f"N° {doc_number}")
            # Pied de page
            self.setStrokeColor(colors.HexColor(LINE))
            self.setLineWidth(0.5)
            self.line(margin, 13 * mm, w - margin, 13 * mm)
            self.setFillColor(muted)
            self.setFont("Helvetica", 6.8)
            self.drawString(margin, 9 * mm, "Document confidentiel — généré automatiquement depuis le tableau de bord MelDrama.")
            self.drawString(margin, 5.8 * mm, f"Empreinte SHA-256 : {fingerprint}")
            self.setFont("Helvetica-Bold", 7.4)
            self.setFillColor(ink)
            self.drawRightString(w - margin, 9 * mm, f"Page {self._pageNumber} sur {total}")
            self.restoreState()

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=page, leftMargin=margin, rightMargin=margin, topMargin=29 * mm, bottomMargin=19 * mm,
        title=f"MelDrama — {report.title}", author=f"MelDrama · {PUBLISHER}", subject=f"{report.title} {doc_number}",
        creator="Tableau de bord MelDrama",
    )

    story = [Paragraph(_esc(report.title), title)]
    if report.subtitle:
        story += [Spacer(1, 2), Paragraph(_esc(report.subtitle), subtitle)]
    story.append(Spacer(1, 8))

    # ------------------------------------------------------------ Identification
    meta = [("Numéro du document", doc_number), ("Généré le", now.strftime("%d/%m/%Y à %H:%M")), *report.meta]
    pairs = [meta[i:i + 2] for i in range(0, len(meta), 2)]
    meta_rows = []
    for pair in pairs:
        row = []
        for label, value in pair:
            row += [Paragraph(_esc(label), meta_label), Paragraph(_esc(value), meta_value)]
        if len(pair) == 1:
            row += [Paragraph("", meta_label), Paragraph("", meta_value)]
        meta_rows.append(row)
    mt = Table(meta_rows, colWidths=[width * 0.15, width * 0.35, width * 0.15, width * 0.35])
    mt.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(SOFT)),
        ("LINEBEFORE", (0, 0), (0, -1), 2.2, brand),
        ("LINEBELOW", (0, 0), (-1, -2), 0.4, colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(mt)

    # ------------------------------------------------------------ Chiffres clés
    if report.kpis:
        story.append(Spacer(1, 10))
        gap = 3 * mm
        count = len(report.kpis)
        card_w = (width - gap * (count - 1)) / count
        cards, widths, style = [], [], [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]
        for i, (label, value, accent) in enumerate(report.kpis):
            col = i * 2
            accent_color = colors.HexColor(accent or BRAND)
            cards.append([Paragraph(_esc(label).upper(), kpi_label), Spacer(1, 3),
                          Paragraph(f"<font color='{accent or INK}'>{_esc(value)}</font>", kpi_value)])
            widths.append(card_w)
            style += [
                ("BACKGROUND", (col, 0), (col, 0), colors.HexColor("#FFFFFF")),
                ("BOX", (col, 0), (col, 0), 0.6, colors.HexColor(LINE)),
                ("LINEABOVE", (col, 0), (col, 0), 2.4, accent_color),
            ]
            if i < count - 1:
                cards.append("")
                widths.append(gap)
        kt = Table([cards], colWidths=widths)
        kt.setStyle(TableStyle(style))
        story.append(kt)

    # ------------------------------------------------------------ Tableaux
    for spec in report.tables:
        total_ratio = sum(c.width for c in spec.columns) or 1
        col_widths = [width * c.width / total_ratio for c in spec.columns]
        data = [[Paragraph(_esc(c.header), styles.get(c.align, styles["left"])[1]) for c in spec.columns]]
        extra = []
        for i, row in enumerate(spec.rows, start=1):
            data.append([render(value, spec.columns[j].align) for j, value in enumerate(row)])
            if i % 2 == 0:
                extra.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor(SOFT)))
        if len(data) == 1:
            data.append([Paragraph(_esc(spec.empty), small)] + [""] * (len(spec.columns) - 1))
            extra.append(("SPAN", (0, 1), (-1, 1)))
        table = Table(data, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(HEAD)),
            ("LINEBELOW", (0, 0), (-1, 0), 1.4, brand),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.HexColor(LINE)),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor(LINE)),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            *extra,
        ]))
        block = [Paragraph(_esc(spec.heading), h2), table]
        if spec.note:
            block += [Spacer(1, 3), Paragraph(_esc(spec.note), small)]
        # Petits tableaux : gardés entiers sur une page.
        story.append(KeepTogether(block) if len(spec.rows) <= 12 else block[0])
        if len(spec.rows) > 12:
            story += block[1:]

    for note in report.notes:
        story += [Spacer(1, 6), Paragraph(_esc(note), small)]

    doc.build(story, canvasmaker=NumberedCanvas)
    return buffer.getvalue()
