"""
Diagnostic en LECTURE SEULE — pourquoi le choix "date du paiement intégral"
n'apparaît jamais à l'émission du quitus pour certaines cotisations soldées.

Pour l'année civile courante, liste chaque cotisation au statut PAID/EXEMPT :
total dû, somme des paiements enregistrés, et si _full_payment_date()
parvient à déterminer une date (sinon, seul le bouton simple s'affiche).

Ne modifie rien.

Usage :
    python scripts/diag_quitus_payment_dates.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import app.main  # noqa: F401
from app.database import AsyncSessionLocal
from app.models.finance import ContributionStatus, FiscalYear, MemberContribution
from app.models.identity import Member
from app.routers.finance import _full_payment_date
from sqlalchemy import select
from sqlalchemy.orm import selectinload


async def main():
    async with AsyncSessionLocal() as db:
        r_fy = await db.execute(select(FiscalYear).where(FiscalYear.is_current == True))  # noqa: E712
        fy = r_fy.scalar_one_or_none()
        if not fy:
            print("Aucune année civile marquée courante.")
            return
        print(f"Année civile courante : {fy.label} (#{fy.id})\n")

        r = await db.execute(
            select(MemberContribution)
            .where(
                MemberContribution.fiscal_year_id == fy.id,
                MemberContribution.status.in_([ContributionStatus.PAID, ContributionStatus.EXEMPT]),
            )
            .options(selectinload(MemberContribution.payments))
        )
        contribs = r.scalars().all()
        if not contribs:
            print("Aucune cotisation PAID/EXEMPT pour cette année.")
            return

        for c in contribs:
            m = await db.get(Member, c.member_id)
            name = f"{m.last_name} {m.first_name}" if m else f"membre #{c.member_id}"
            total_paid = sum(float(p.amount) for p in c.payments)
            fpd = _full_payment_date(c)
            n_payments = len(c.payments)
            print(
                f"  {name:30s}  statut={c.status.value:8s}  "
                f"dû={float(c.total_amount):7.2f}€  payé={total_paid:7.2f}€  "
                f"paiements={n_payments}  date_intégrale={fpd if fpd else '— (non déterminable)'}"
            )


if __name__ == "__main__":
    asyncio.run(main())
