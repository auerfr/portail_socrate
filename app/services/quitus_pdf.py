"""Génération du PDF de quitus de cotisation (reportlab, mêmes conventions que
app/routers/programs.py et app/services/member_access.py)."""
import io
import os
from datetime import datetime

from app.models.finance import FiscalYear, MemberContribution, Quitus
from app.models.identity import Member
from app.models.lodge import LodgeSettings

_GRADE_LABELS = {"APPRENTI": "Apprenti", "COMPAGNON": "Compagnon", "MAITRE": "Maître"}
_OFFICE_LABELS = {
    # fonction -> (libellé masculin, libellé féminin)
    "VM":        ("Vénérable Maître", "Vénérable Maître"),
    "TRESORIER": ("Trésorier", "Trésorière"),
}


def _is_sister(member: Member | None) -> bool:
    # civility est stocké comme code court ("F" | "S"), cf. le formulaire membre
    # (app/templates/pages/members/form.html) — jamais un intitulé complet.
    return bool(member) and (member.civility or "").strip().upper() == "S"


def _civility_abbrev(member: Member | None) -> str:
    return "S∴" if _is_sister(member) else "F∴"


def _issuer_office(issuer: Member | None) -> tuple[str, str]:
    """Retourne (article genré, libellé de fonction genré), ex: ('La', 'Trésorière')."""
    fn = issuer.lodge_function.value if issuer and issuer.lodge_function else None
    male, female = _OFFICE_LABELS.get(fn, _OFFICE_LABELS["TRESORIER"])
    if _is_sister(issuer):
        return "La", female
    return "Le", male


def _gendered_article(member: Member | None) -> str:
    """Article genré en écriture maçonnique : 'Le' (F∴) / 'La' (S∴)."""
    return "La" if _is_sister(member) else "Le"


def _member_noun(member: Member) -> str:
    """'frère' / 'sœur', en minuscule — pour la phrase courante ('certifie que
    le frère Untel…'), à distinguer de l'écriture maçonnique F∴/S∴ réservée à
    l'identification du signataire (cf. _civility_abbrev)."""
    return "sœur" if _is_sister(member) else "frère"


def build_quitus_pdf(
    member: Member,
    contribution: MemberContribution,
    year: FiscalYear,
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
        SimpleDocTemplate, Paragraph, Spacer, Image, HRFlowable,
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
    sub = ParagraphStyle("Sub", parent=styles["Normal"], textColor=GRAY, fontSize=9.5,
                          alignment=TA_CENTER, leading=13)
    title = ParagraphStyle("Title", parent=styles["Heading1"], textColor=TEAL, fontSize=20,
                            alignment=TA_CENTER, spaceBefore=18, spaceAfter=22, leading=24)
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=12, leading=19,
                           alignment=TA_LEFT, textColor=GRAY, spaceAfter=14)
    small = ParagraphStyle("Small", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#6b7280"),
                            leading=13)
    sign_label = ParagraphStyle("SignLabel", parent=styles["Normal"], fontSize=11, textColor=TEAL,
                                 fontName="Helvetica-Bold", alignment=TA_CENTER)
    sign_name = ParagraphStyle("SignName", parent=styles["Normal"], fontSize=11, textColor=GRAY,
                                alignment=TA_CENTER, spaceBefore=18)

    story = []

    # ── En-tête : le sceau seul ──
    seal_path = os.path.join("app", "static", "img", "sceau-socrate-transparent.png")
    if os.path.exists(seal_path):
        seal_img = Image(seal_path, width=2.4 * cm, height=2.4 * cm)
        seal_img.hAlign = "CENTER"
        story.append(seal_img)
        story.append(Spacer(1, 0.3 * cm))

    story.append(Paragraph(lodge_name, ParagraphStyle(
        "LodgeName", parent=sub, fontSize=11, textColor=TEAL, fontName="Helvetica-Bold",
    )))
    story.append(Paragraph(f"Au nom et sous les auspices du {obedience} — Or∴ de {orient}{loge_num}", sub))
    if rite:
        story.append(Paragraph(f"— ϕ — {rite} — ϕ —", sub))

    # ── Titre ──
    story.append(Paragraph("QUITUS DE COTISATION", title))

    grade_label = _GRADE_LABELS.get(member.masonic_grade.value, member.masonic_grade.value)
    member_article = _gendered_article(member)
    member_noun = _member_noun(member)
    issuer_article = _gendered_article(issuer)
    issuer_abbrev = _civility_abbrev(issuer)
    issuer_name = issuer.full_name if issuer else ""
    # Année civile (FiscalYear) : label est déjà l'année pleine (ex. "2026"),
    # contrairement à une année maçonnique — pas besoin d'un intervalle
    # date début/fin en plus, qui serait redondant (même année civile).
    year_range = year.label

    story.append(Paragraph(
        f"{issuer_article} {issuer_abbrev} {issuer_name}, de la Respectable Loge « {lodge_name} »{loge_num}, "
        f"à l'Orient de {orient}, certifie que {member_article.lower()} {member_noun} "
        f"<b>{member.full_name}</b> ({grade_label}) est à jour de ses cotisations "
        f"au titre de l'année civile <b>{year_range}</b>.",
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

    sign_article, sign_office = _issuer_office(issuer)
    story.append(Spacer(1, 1.2 * cm))
    story.append(Paragraph(f"{sign_article} {sign_office}", sign_label))
    story.append(Paragraph(f"{issuer_abbrev} {issuer_name}", sign_name))

    story.append(Spacer(1, 1.5 * cm))
    story.append(HRFlowable(width="100%", thickness=0.4, color=colors.HexColor("#e5e7eb")))
    story.append(Spacer(1, 0.2 * cm))
    story.append(Paragraph(
        f"Document généré depuis le portail {lodge_name} — Référence quitus n°{quitus.id}.",
        small,
    ))

    doc.build(story)
    return buf.getvalue()
