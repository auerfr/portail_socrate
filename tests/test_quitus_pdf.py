"""build_quitus_pdf (récupéré depuis une autre session lors d'un merge de
branche) : régression sur deux bugs trouvés pendant la relecture du merge —

1. _is_sister comparait member.civility à des intitulés complets ("mme",
   "madame", "mlle") alors que ce champ est stocké en code court ("F"|"S")
   partout ailleurs dans l'app (cf. app/templates/pages/members/form.html) :
   une Sœur se voyait donc toujours certifiée "Frère"/"F∴" sur son quitus.
2. Le PDF chargeait l'année via l'ancien champ hérité masonic_year_id au
   lieu de fiscal_year_id — plus fiable depuis la bascule de la
   comptabilité vers l'année civile (Chantier A)."""
from datetime import date, datetime

import pytest
from pypdf import PdfReader
import io

from app.models.finance import FiscalYear, Quitus
from app.models.identity import LodgeFunction, MasonicGrade, Member
from app.services.quitus_pdf import build_quitus_pdf


def _pdf_text(pdf_bytes: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _member(civility: str, **kw) -> Member:
    m = Member(
        first_name="Test", last_name="Membre", civility=civility,
        masonic_grade=MasonicGrade.MAITRE,
    )
    for k, v in kw.items():
        setattr(m, k, v)
    return m


@pytest.fixture
def fiscal_year() -> FiscalYear:
    return FiscalYear(id=1, label="2026", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))


@pytest.fixture
def quitus() -> Quitus:
    return Quitus(id=42, issued_at=datetime(2026, 3, 1), valid_until=None)


@pytest.mark.asyncio
async def test_sister_member_gendered_correctly(fiscal_year, quitus):
    member = _member("S")
    issuer = _member("S", lodge_function=LodgeFunction.TRESORIER)
    pdf_bytes = build_quitus_pdf(member, None, fiscal_year, quitus, None, issuer)
    text = _pdf_text(pdf_bytes)
    # "S:." écriture maçonnique, pas "Sœur XXX" (cf. retour utilisateur :
    # "on croirait un nom de moine")
    assert "Test Membre" in text
    assert "Sœur Test Membre" not in text
    assert "Trésorière" in text
    assert "Frère Test Membre" not in text
    assert "La S∴" in text
    assert "la sœur" in text


@pytest.mark.asyncio
async def test_brother_member_gendered_correctly(fiscal_year, quitus):
    member = _member("F")
    issuer = _member("F", lodge_function=LodgeFunction.TRESORIER)
    pdf_bytes = build_quitus_pdf(member, None, fiscal_year, quitus, None, issuer)
    text = _pdf_text(pdf_bytes)
    assert "Test Membre" in text
    assert "Frère Test Membre" not in text
    assert "Trésorier" in text
    assert "Trésorière" not in text
    assert "Le F∴" in text
    assert "le frère" in text


@pytest.mark.asyncio
async def test_uses_civil_year_wording_and_label(fiscal_year, quitus):
    member = _member("F")
    pdf_bytes = build_quitus_pdf(member, None, fiscal_year, quitus, None, None)
    text = _pdf_text(pdf_bytes)
    assert "année civile" in text
    assert "2026" in text
    assert "année maçonnique" not in text
