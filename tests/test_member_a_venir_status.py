"""Nouveau statut MemberStatus.A_VENIR — membre pas encore initié (future
cérémonie de réception) : pas de compte, pas de mail, pas de présence
attendue, pas de cotisation due, mais visible dans l'annuaire pour
admin/VM/Secrétaire/Trésorier et basculé automatiquement en ACTIVE une fois
sa date d'initiation atteinte."""
import uuid
from datetime import date, timedelta

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.dependencies import hash_password, can_see_pending_members
from app.models.identity import (
    Member, MemberStatus, MasonicGrade, LodgeFunction, MembershipType, User,
    member_active_now_condition, member_liable_for_year_condition,
)
from app.services.member_promotion import promote_initiated_members
from app.services.lodge_stats import compute_lodge_statistics


def _make_member(suffix, **overrides):
    defaults = dict(
        first_name="Futur", last_name=f"Initié{suffix}", email=f"futur.{suffix}@test.fr",
        status=MemberStatus.A_VENIR, masonic_grade=MasonicGrade.APPRENTI,
        lodge_function=LodgeFunction.FRERE, membership_type=MembershipType.APPARTENANCE, civility="F",
    )
    defaults.update(overrides)
    return Member(**defaults)


async def _login(login: str) -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post("/auth/login", data={"username": login, "password": "TestPass123!"}, follow_redirects=False)
    assert resp.status_code in (302, 303)
    client.cookies.update(resp.cookies)
    return client


async def _member_client(db: AsyncSession, *, lodge_function=LodgeFunction.FRERE) -> AsyncClient:
    suffix = uuid.uuid4().hex[:10]
    login = f"test.avenir.{suffix}"
    m = Member(
        first_name="Simple", last_name="Membre", email=f"{login}@test.fr",
        status=MemberStatus.ACTIVE, masonic_grade=MasonicGrade.MAITRE,
        lodge_function=lodge_function, membership_type=MembershipType.APPARTENANCE, civility="F",
    )
    db.add(m)
    await db.flush()
    db.add(User(member_id=m.id, login=login, password_hash=hash_password("TestPass123!"), is_admin=False, is_active=True))
    await db.commit()
    return await _login(login)


# ── member_active_now_condition / member_liable_for_year_condition ────────────

@pytest.mark.asyncio
async def test_a_venir_excluded_from_active_now_condition(db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    m = _make_member(suffix)
    db.add(m)
    await db.commit()

    r = await db.execute(select(Member).where(Member.id == m.id, member_active_now_condition()))
    assert r.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_a_venir_excluded_from_liable_for_year_condition(db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    m = _make_member(suffix)
    db.add(m)
    await db.commit()

    r = await db.execute(
        select(Member).where(Member.id == m.id, member_liable_for_year_condition(date(2027, 1, 1)))
    )
    assert r.scalar_one_or_none() is None


# ── Visibilité dans l'annuaire ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ordinary_member_does_not_see_pending_member_in_directory(db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    pending = _make_member(suffix)
    db.add(pending)
    await db.commit()

    client = await _member_client(db)  # simple frère, sans fonction de gestion
    resp = await client.get("/members/")
    assert resp.status_code == 200, resp.text
    assert f"Initié{suffix}" not in resp.text

    # Tentative explicite de filtrer dessus : toujours refusé.
    resp2 = await client.get("/members/?status_filter=A_VENIR")
    assert f"Initié{suffix}" not in resp2.text


@pytest.mark.asyncio
async def test_treasurer_sees_pending_member_in_directory(db: AsyncSession):
    """Le trésorier n'est pas un « gestionnaire » (can_manage_members) au sens
    habituel, mais la visibilité des « à venir » doit quand même lui être
    ouverte (demande explicite : admin, secrétaire, trésorier, VM)."""
    suffix = uuid.uuid4().hex[:8]
    pending = _make_member(suffix)
    db.add(pending)
    await db.commit()

    client = await _member_client(db, lodge_function=LodgeFunction.TRESORIER)
    resp = await client.get("/members/")
    assert resp.status_code == 200, resp.text
    assert f"Initié{suffix}" in resp.text
    assert "À venir" in resp.text


@pytest.mark.asyncio
async def test_admin_vm_secretaire_can_see_pending_members_helper():
    vm = Member(first_name="V", last_name="M", email="vm@test.fr", status=MemberStatus.ACTIVE,
                masonic_grade=MasonicGrade.MAITRE, lodge_function=LodgeFunction.VM,
                membership_type=MembershipType.APPARTENANCE, civility="F")
    secretaire = Member(first_name="S", last_name="E", email="s@test.fr", status=MemberStatus.ACTIVE,
                        masonic_grade=MasonicGrade.MAITRE, lodge_function=LodgeFunction.SECRETAIRE,
                        membership_type=MembershipType.APPARTENANCE, civility="F")
    tresorier = Member(first_name="T", last_name="R", email="t@test.fr", status=MemberStatus.ACTIVE,
                       masonic_grade=MasonicGrade.MAITRE, lodge_function=LodgeFunction.TRESORIER,
                       membership_type=MembershipType.APPARTENANCE, civility="F")
    frere = Member(first_name="F", last_name="R", email="f@test.fr", status=MemberStatus.ACTIVE,
                   masonic_grade=MasonicGrade.MAITRE, lodge_function=LodgeFunction.FRERE,
                   membership_type=MembershipType.APPARTENANCE, civility="F")
    assert can_see_pending_members(vm)
    assert can_see_pending_members(secretaire)
    assert can_see_pending_members(tresorier)
    assert not can_see_pending_members(frere)


# ── Garde-fou : jamais d'envoi d'identifiants à un membre non actif ────────────

@pytest.mark.asyncio
async def test_admin_cannot_send_access_email_to_pending_member(admin_client: AsyncClient, db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    pending = _make_member(suffix)
    db.add(pending)
    await db.commit()

    resp = await admin_client.post(f"/admin/invitations/{pending.id}/send", follow_redirects=False)
    assert resp.status_code == 303
    assert "_msg=not_active" in resp.headers["location"]

    r = await db.execute(select(User).where(User.member_id == pending.id))
    assert r.scalar_one_or_none() is None  # aucun compte créé


# ── Activation manuelle ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_activate_now_route_promotes_pending_member(admin_client: AsyncClient, db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    pending = _make_member(suffix, initiation_date=date.today() + timedelta(days=20))
    db.add(pending)
    await db.commit()

    resp = await admin_client.post(f"/members/{pending.id}/activate", follow_redirects=False)
    assert resp.status_code == 303

    r = await db.execute(
        select(Member).where(Member.id == pending.id).execution_options(populate_existing=True)
    )
    assert r.scalar_one().status == MemberStatus.ACTIVE


@pytest.mark.asyncio
async def test_activate_now_route_forbidden_for_ordinary_member(db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    pending = _make_member(suffix)
    db.add(pending)
    await db.commit()

    client = await _member_client(db)
    resp = await client.post(f"/members/{pending.id}/activate", follow_redirects=False)
    assert resp.status_code == 403

    r = await db.execute(
        select(Member).where(Member.id == pending.id).execution_options(populate_existing=True)
    )
    assert r.scalar_one().status == MemberStatus.A_VENIR


# ── Bascule automatique à la date d'initiation ─────────────────────────────────

@pytest.mark.asyncio
async def test_promote_initiated_members_activates_past_initiation_dates(db: AsyncSession):
    suffix = uuid.uuid4().hex[:8]
    due = _make_member(f"due{suffix}", initiation_date=date.today())
    past = _make_member(f"past{suffix}", initiation_date=date.today() - timedelta(days=5))
    future = _make_member(f"future{suffix}", initiation_date=date.today() + timedelta(days=5))
    no_date = _make_member(f"nodate{suffix}", initiation_date=None)
    db.add_all([due, past, future, no_date])
    await db.commit()

    promoted = await promote_initiated_members(db)
    promoted_ids = {m.id for m in promoted}
    assert due.id in promoted_ids
    assert past.id in promoted_ids
    assert future.id not in promoted_ids
    assert no_date.id not in promoted_ids

    r = await db.execute(select(Member).where(Member.id.in_([due.id, past.id])))
    assert all(m.status == MemberStatus.ACTIVE for m in r.scalars())

    r2 = await db.execute(select(Member).where(Member.id == future.id))
    assert r2.scalar_one().status == MemberStatus.A_VENIR


# ── Statistiques : effectif courant exclut, prévision inclut ───────────────────

@pytest.mark.asyncio
async def test_lodge_stats_excludes_pending_from_current_but_counts_as_upcoming(db: AsyncSession):
    before = await compute_lodge_statistics(db)

    suffix = uuid.uuid4().hex[:8]
    pending1 = _make_member(f"p1{suffix}")
    pending2 = _make_member(f"p2{suffix}")
    db.add_all([pending1, pending2])
    await db.commit()

    after = await compute_lodge_statistics(db)

    # Comptés dans la prévision...
    assert after["kpi"]["pending_members"] == before["kpi"]["pending_members"] + 2
    assert after["known_upcoming_arrivals"] == before["known_upcoming_arrivals"] + 2
    assert after["projected_arrivals"] >= after["known_upcoming_arrivals"]
    # ...mais PAS dans l'effectif courant (pas encore membres à proprement parler).
    assert after["kpi"]["members"] == before["kpi"]["members"]
