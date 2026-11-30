"""Bout en bout : /finance/cotisations/{id}/quitus avec date_source="payment"
doit dater le quitus (Quitus.issued_at) à la date du dernier paiement qui a
soldé la cotisation, pas à la date du clic."""
import uuid
from datetime import date, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.finance import (
    ContributionConfig, ContributionStatus, ContributionTier, FiscalYear,
    MemberContribution, Payment, PaymentMethod, Quitus,
)
from app.models.identity import LodgeFunction, MasonicGrade, Member, MembershipType, MemberStatus


async def _seed_contribution(db: AsyncSession, *, total: float) -> MemberContribution:
    suffix = uuid.uuid4().hex[:8]
    fy = FiscalYear(label=f"test-{suffix}", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31), is_current=True)
    db.add(fy)
    await db.flush()

    cfg = ContributionConfig(
        fiscal_year_id=fy.id, reference_amount=total,
        national_capitation_rate=0, regional_capitation_rate=0,
    )
    db.add(cfg)
    await db.flush()
    tier = ContributionTier(config_id=cfg.id, tier_number=3, label="Pleine", coefficient=1, amount=total)
    db.add(tier)
    await db.flush()

    member = Member(
        first_name="Jean", last_name=f"Payeur{suffix}", email=f"payeur.{suffix}@test.fr",
        status=MemberStatus.ACTIVE, masonic_grade=MasonicGrade.MAITRE,
        lodge_function=LodgeFunction.FRERE, membership_type=MembershipType.APPARTENANCE, civility="F",
    )
    db.add(member)
    await db.flush()

    contrib = MemberContribution(
        member_id=member.id, fiscal_year_id=fy.id, tier_id=tier.id,
        base_amount=total, capitation_amount=0, total_amount=total,
        status=ContributionStatus.PAID,
    )
    db.add(contrib)
    await db.flush()

    db.add(Payment(member_contribution_id=contrib.id, amount=total / 2,
                    payment_date=date(2026, 1, 15), method=PaymentMethod.TRANSFER))
    db.add(Payment(member_contribution_id=contrib.id, amount=total / 2,
                    payment_date=date(2026, 3, 20), method=PaymentMethod.TRANSFER))
    await db.commit()
    return contrib


@pytest.mark.asyncio
async def test_issue_quitus_with_payment_date_uses_full_payment_date(admin_client: AsyncClient, db: AsyncSession):
    contrib = await _seed_contribution(db, total=200)

    resp = await admin_client.post(
        f"/finance/cotisations/{contrib.id}/quitus",
        data={"date_source": "payment"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text

    q = (await db.execute(select(Quitus).where(Quitus.contribution_id == contrib.id))).scalar_one()
    assert q.issued_at.date() == date(2026, 3, 20)


@pytest.mark.asyncio
async def test_issue_quitus_default_uses_todays_date(admin_client: AsyncClient, db: AsyncSession):
    contrib = await _seed_contribution(db, total=200)

    resp = await admin_client.post(
        f"/finance/cotisations/{contrib.id}/quitus",
        data={"date_source": "today"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text

    q = (await db.execute(select(Quitus).where(Quitus.contribution_id == contrib.id))).scalar_one()
    assert q.issued_at.date() == datetime.now().date()


@pytest.mark.asyncio
async def test_cotisations_page_offers_payment_date_choice(admin_client: AsyncClient, db: AsyncSession):
    contrib = await _seed_contribution(db, total=200)

    resp = await admin_client.get(f"/finance/cotisations?year_id={contrib.fiscal_year_id}")
    assert resp.status_code == 200, resp.text
    text = resp.text
    assert "Date du paiement intégral (20/03/2026)" in text
    assert 'name="date_source" value="payment"' in text

@pytest.mark.asyncio
async def test_small_shortfall_still_offers_payment_date_choice(admin_client: AsyncClient, db: AsyncSession):
    """Régression : un frère payé à 17 centimes près (statut mis à PAID par
    le trésorier malgré l'écart) doit quand même voir la date de paiement
    proposée — pas seulement quand la somme tombe exactement juste."""
    suffix = uuid.uuid4().hex[:8]
    fy = FiscalYear(label=f"test-shortfall-{suffix}", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31), is_current=True)
    db.add(fy)
    await db.flush()
    cfg = ContributionConfig(fiscal_year_id=fy.id, reference_amount=200, national_capitation_rate=0, regional_capitation_rate=0)
    db.add(cfg)
    await db.flush()
    tier = ContributionTier(config_id=cfg.id, tier_number=3, label="Pleine", coefficient=1, amount=200)
    db.add(tier)
    await db.flush()
    member = Member(
        first_name="Tristan", last_name=f"Dangoumau{suffix}", email=f"td.{suffix}@test.fr",
        status=MemberStatus.ACTIVE, masonic_grade=MasonicGrade.MAITRE,
        lodge_function=LodgeFunction.FRERE, membership_type=MembershipType.APPARTENANCE, civility="F",
    )
    db.add(member)
    await db.flush()
    contrib = MemberContribution(
        member_id=member.id, fiscal_year_id=fy.id, tier_id=tier.id,
        base_amount=200, capitation_amount=0, total_amount=200,
        status=ContributionStatus.PAID,  # le trésorier tolère les 17 centimes manquants
    )
    db.add(contrib)
    await db.flush()
    db.add(Payment(member_contribution_id=contrib.id, amount=199.83,
                    payment_date=date(2026, 4, 2), method=PaymentMethod.TRANSFER))
    await db.commit()

    resp = await admin_client.get(f"/finance/cotisations?year_id={fy.id}")
    assert resp.status_code == 200, resp.text
    assert "Date du paiement intégral (02/04/2026)" in resp.text

    resp = await admin_client.post(
        f"/finance/cotisations/{contrib.id}/quitus",
        data={"date_source": "payment"}, follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    q = (await db.execute(select(Quitus).where(Quitus.contribution_id == contrib.id))).scalar_one()
    assert q.issued_at.date() == date(2026, 4, 2)

@pytest.mark.asyncio
async def test_reissuing_quitus_edits_the_date_instead_of_no_op(admin_client: AsyncClient, db: AsyncSession):
    """Un quitus déjà émis (ex: à la date de paiement) doit pouvoir être
    re-daté (ex: à la date du jour) sans qu'un second clic "Émettre" soit
    silencieusement ignoré — régression signalée par l'utilisateur : la
    première date restait figée quel que soit le choix refait ensuite."""
    contrib = await _seed_contribution(db, total=200)

    resp = await admin_client.post(
        f"/finance/cotisations/{contrib.id}/quitus",
        data={"date_source": "payment"}, follow_redirects=False,
    )
    assert resp.status_code == 303
    q = (await db.execute(select(Quitus).where(Quitus.contribution_id == contrib.id))).scalar_one()
    assert q.issued_at.date() == date(2026, 3, 20)
    first_quitus_id = q.id

    # Re-émettre avec l'autre choix : doit modifier la MÊME ligne, pas
    # silencieusement ne rien faire ni en créer une deuxième (unique sur
    # contribution_id).
    resp = await admin_client.post(
        f"/finance/cotisations/{contrib.id}/quitus",
        data={"date_source": "today"}, follow_redirects=False,
    )
    assert resp.status_code == 303

    # L'objet Quitus chargé plus haut dans CE test reste dans l'identity map
    # de la session `db` — sans populate_existing, la requête ci-dessous
    # renverrait la copie mise en cache (valeurs d'avant la 2e requête HTTP)
    # plutôt que l'état réellement committé par la route.
    rows = (await db.execute(
        select(Quitus).where(Quitus.contribution_id == contrib.id).execution_options(populate_existing=True)
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].id == first_quitus_id
    assert rows[0].issued_at.date() == datetime.now().date()

@pytest.mark.asyncio
async def test_cotisations_page_offers_edit_date_once_quitus_issued(admin_client: AsyncClient, db: AsyncSession):
    """Une fois le quitus émis, la page doit permettre de revenir modifier
    sa date (pas seulement au moment de la toute première émission)."""
    contrib = await _seed_contribution(db, total=200)
    resp = await admin_client.post(
        f"/finance/cotisations/{contrib.id}/quitus",
        data={"date_source": "payment"}, follow_redirects=False,
    )
    assert resp.status_code == 303

    resp = await admin_client.get(f"/finance/cotisations?year_id={contrib.fiscal_year_id}")
    assert resp.status_code == 200, resp.text
    text = resp.text
    assert "Modifier la date du quitus" in text
    assert "déjà émis le 20/03/2026" in text
