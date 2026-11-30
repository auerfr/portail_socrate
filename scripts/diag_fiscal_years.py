"""
Diagnostic en LECTURE SEULE — pourquoi des années (budget) semblent avoir
disparu de la page Finance / Budget.

Le budget est rattaché à FiscalYear (année civile), pas à MasonicYear
(année maçonnique, "6025-6026"...) depuis la bascule "Chantier A". Ce
script liste :
  1. Toutes les FiscalYear existantes (celles que le sélecteur de la page
     Budget peut proposer).
  2. Le nombre de lignes de budget (BudgetLine) rattachées à chacune, et
     celles orphelines (fiscal_year_id NULL ou pointant vers une année
     civile qui n'existe plus — invisibles dans l'UI, mais toujours en
     base).
  3. Les années maçonniques (MasonicYear) dont le libellé ressemble à
     "6025-6026" etc., et si des BudgetLine portent encore leur ancien
     masonic_year_id (champ hérité, non utilisé par l'appli) sans
     fiscal_year_id correspondant — signe qu'elles n'ont jamais été
     rattachées à une année civile lors de la bascule.

Ne modifie rien.

Usage :
    python scripts/diag_fiscal_years.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import app.main  # noqa: F401
from app.database import AsyncSessionLocal
from app.models.finance import FiscalYear, BudgetLine
from app.models.lodge import MasonicYear
from sqlalchemy import select, func


async def main():
    async with AsyncSessionLocal() as db:
        r = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date))
        years = r.scalars().all()

        print(f"Années civiles (FiscalYear) en base : {len(years)}\n")
        valid_ids = {y.id for y in years}
        for y in years:
            n = (await db.execute(
                select(func.count()).where(BudgetLine.fiscal_year_id == y.id)
            )).scalar()
            cur = " (année courante)" if y.is_current else ""
            print(f"  #{y.id}  {y.label!r}  {y.start_date} → {y.end_date}{cur}  —  {n} ligne(s) de budget")

        # Lignes de budget orphelines : fiscal_year_id NULL, ou pointant vers
        # une année civile qui n'existe plus (FK non vérifiée par SQLite par
        # défaut — une suppression directe en base laisserait ces lignes
        # "fantômes", invisibles dans l'UI mais toujours présentes).
        r_null = await db.execute(select(func.count()).where(BudgetLine.fiscal_year_id.is_(None)))
        n_null = r_null.scalar()
        r_all = await db.execute(select(BudgetLine.fiscal_year_id).where(BudgetLine.fiscal_year_id.isnot(None)))
        dangling = sorted({fid for (fid,) in r_all if fid not in valid_ids})

        print(f"\nLignes de budget sans aucune année civile (fiscal_year_id NULL) : {n_null}")
        if dangling:
            print(f"⚠️ fiscal_year_id pointant vers une année civile INEXISTANTE : {dangling}")
            for fid in dangling:
                n = (await db.execute(select(func.count()).where(BudgetLine.fiscal_year_id == fid))).scalar()
                print(f"   fiscal_year_id={fid} (année supprimée ou jamais créée) — {n} ligne(s) invisible(s)")

        # Années maçonniques "6025-6026" etc. : le champ hérité masonic_year_id
        # sur budget_lines n'est plus utilisé par l'appli, mais peut révéler
        # des lignes jamais rattachées à une année civile lors de la bascule.
        r_my = await db.execute(select(MasonicYear).order_by(MasonicYear.start_date))
        masonic_years = r_my.scalars().all()
        print(f"\nAnnées maçonniques (MasonicYear, pour mémoire — plus utilisées par le budget) : {len(masonic_years)}")
        for my in masonic_years:
            n_legacy = (await db.execute(
                select(func.count()).where(
                    BudgetLine.masonic_year_id == my.id, BudgetLine.fiscal_year_id.is_(None)
                )
            )).scalar()
            if n_legacy:
                print(f"  ⚠️ {my.label!r} : {n_legacy} ligne(s) de budget encore rattachée(s) "
                      f"SEULEMENT à cette année maçonnique (jamais migrées vers une année civile)")


if __name__ == "__main__":
    asyncio.run(main())
