"""Génération du PDF de quitus de cotisation (reportlab, mêmes conventions que
app/routers/programs.py et app/services/member_access.py)."""
import io
import os
from datetime import datetime

from app.models.finance import MemberContribution, Quitus
from app.models.identity import Member
from app.models.lodge import LodgeSettings, MasonicYear

_GRADE_LABELS = {"APPRENTI": "Apprenti", "COMPAGNON": "Compagnon", "MAITRE": "Maître"}
_FUNCTION_LABELS = {
    "VM": "Vénérable Maître",
    "TRESORIER": "Trésorier",
}


def _civility_title(member: Member) -> str:
    return "Sœur" if (member.civility or "").strip().lower() in ("mme", "madame", "mlle") else "Frère"


def _issuer_title(issuer: Member | None) -> str:
    fn = issuer.lodge_function.value if issuer and issuer.lodge_function else None
    return _FUNCTION_LABELS.get(fn, "Trésorier")


def build_quitus_pdf(
    member: Member,
    contribution: MemberContribution,
    year: MasonicYear,
    quitus: Quitus,
    lodge: LodgeSettings | None,
    issuer: Member | None,
) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, HRFlowable,
    )

    TEAL = colors.HexColor("#1a5252")
    GRAY = colors.HexColor("#374151")

    lodge_name = lodge.name if lodge else "Socrate — Raison et Progrès"
    obedience = lodge.obedience if lodge else "Grand Orient de France"
    orient = lodge.orient_city if lodge else ""
    loge_num = f" — R∴L∴ n°{lodge.loge_number}" if lodge and lodge.loge_number else ""
    rite = lodge.rite if lodge and lodge.rite else None

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=2.5 * cm, rightMargin=2.5 * cm,
        topMargin=2.5 * cm, bottomMargin=2.5 * cm,
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("H1", parent=styles["Heading1"], textColor=colors.white, fontSize=15,
                         alignment=TA_CENTER, leading=18)
    sub = ParagraphStyle("Sub", parent=styles["Normal"], textColor=colors.white, fontSize=9.5,
                          alignment=TA_CENTER, leading=13)
    title = ParagraphStyle("Title", parent=styles["Heading1"], textColor=TEAL, fontSize=20,
                            alignment=TA_CENTER, spaceBefore=22, spaceAfter=22, leading=24)
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=12, leading=19,
                           alignment=TA_LEFT, textColor=GRAY, spaceAfter=14)
    small = ParagraphStyle("Small", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#6b7280"),
                            leading=13)
    sign_label = ParagraphStyle("SignLabel", parent=styles["Normal"], fontSize=11, textColor=TEAL,
                                 fontName="Helvetica-Bold", alignment=TA_CENTER)
    sign_name = ParagraphStyle("SignName", parent=styles["Normal"], fontSize=11, textColor=GRAY,
                                alignment=TA_CENTER, spaceBefore=18)

    story = []

    # ── En-tête (bandeau + sceau) ──
    header_text = [
        Paragraph(lodge_name, h1),
        Paragraph(f"Au nom et sous les auspices du {obedience}<br/>Or∴ de {orient}{loge_num}", sub),
    ]
    if rite:
        header_text.append(Paragraph(f"— ϕ — {rite} — ϕ —", sub))

    seal_path = os.path.join("app", "static", "img", "sceau-socrate-transparent.png")
    seal_img = Image(seal_path, width=1.8 * cm, height=1.8 * cm) if os.path.exists(seal_path) else None

    if seal_img:
        header_table = Table([[seal_img, header_text]], colWidths=[2.6 * cm, doc.width - 2.6 * cm])
    else:
        header_table = Table([[header_text]], colWidths=[doc.width])
    header_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TEAL),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 16),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 16),
        ("LEFTPADDING", (0, 0), (-1, -1), 18),
        ("RIGHTPADDING", (0, 0), (-1, -1), 18),
        ("ROUNDEDCORNERS", [6, 6, 6, 6]),
    ]))
    story.append(header_table)

    # ── Logo en filigrane / titre ──
    story.append(Paragraph("QUITUS DE COTISATION", title))

    civ = _civility_title(member)
    grade_label = _GRADE_LABELS.get(member.masonic_grade.value, member.masonic_grade.value)
    issuer_title = _issuer_title(issuer)
    issuer_name = issuer.full_name if issuer else ""
    year_start = year.start_date.year
    year_end = year.end_date.year

    story.append(Paragraph(
        f"Le {issuer_title} de la Respectable Loge « {lodge_name} »{loge_num}, "
        f"à l'Orient de {orient}, certifie que :",
        body,
    ))

    name_style = ParagraphStyle("Name", parent=body, alignment=TA_CENTER, fontSize=14,
                                 fontName="Helvetica-Bold", textColor=TEAL, spaceBefore=4, spaceAfter=4)
    story.append(Paragraph(f"{civ} {member.full_name}", name_style))
    story.append(Paragraph(f"({grade_label})", ParagraphStyle(
        "GradeSub", parent=body, alignment=TA_CENTER, fontSize=10, textColor=GRAY, spaceAfter=18,
    )))

    story.append(Paragraph(
        f"est à jour de ses cotisations au titre de l'année maçonnique "
        f"<b>{year_start} – {year_end}</b> ({year.label}).",
        body,
    ))

    story.append(Spacer(1, 0.4 * cm))
    story.append(HRFlowable(width="100%", thickness=0.6, color=colors.HexColor("#d1d5db")))
    story.append(Spacer(1, 0.4 * cm))

    issued_date = quitus.issued_at.strftime("%d/%m/%Y") if quitus.issued_at else datetime.now().strftime("%d/%m/%Y")
    story.append(Paragraph(f"En foi de quoi le présent quitus est délivré, le {issued_date}.", body))
    if quitus.valid_until:
        story.append(Paragraph(
            f"Valable jusqu'au {quitus.valid_until.strftime('%d/%m/%Y')}.", small,
        ))

    story.append(Spacer(1, 1.2 * cm))
    story.append(Paragraph(f"Le {issuer_title}", sign_label))
    story.append(Paragraph(issuer_name, sign_name))

    story.append(Spacer(1, 1.5 * cm))
    story.append(HRFlowable(width="100%", thickness=0.4, color=colors.HexColor("#e5e7eb")))
    story.append(Spacer(1, 0.2 * cm))
    story.append(Paragraph(
        f"Document généré depuis le portail {lodge_name} — Référence quitus n°{quitus.id}.",
        small,
    ))

    doc.build(story)
    return buf.getvalue()
