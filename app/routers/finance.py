"""Router Finance — Cotisations, budget, paiements, comptabilité"""
import csv
import io
import os
import shutil
import uuid
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Form, Request, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy import select, func, and_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

UPLOAD_DIR = "app/static/uploads/transactions"
os.makedirs(UPLOAD_DIR, exist_ok=True)

from app.database import get_db
from app.dependencies import require_auth, require_admin, require_finance_manager, can_manage_finance
from app.models.finance import (
    BudgetLine, BudgetLineType, ContributionConfig, ContributionTier,
    MemberContribution, ContributionStatus, Payment, PaymentMethod, Quitus,
    BudgetCategory, Transaction, TransactionType, FiscalYear,
)
from app.models.identity import Member, MemberStatus, MembershipType, User, member_liable_for_year_condition
from app.models.lodge import MasonicYear
from app.services.audit import log_audit

router = APIRouter(prefix="/finance", tags=["finance"])
from app.template_engine import templates

def _capitation(full_capitation: float, member: Member) -> float:
    """Retourne la capitation applicable : 0 pour les affiliés, pleine pour les membres en appartenance."""
    if member.membership_type == MembershipType.AFFILIATION:
        return 0.0
    return full_capitation


async def _affilié_ids(db: AsyncSession) -> set[int]:
    """Retourne l'ensemble des IDs de membres affiliés (optimisation pour traitements en masse)."""
    r = await db.execute(
        select(Member.id).where(Member.membership_type == MembershipType.AFFILIATION)
    )
    return {row[0] for row in r.all()}


# ── Coefficients fixes ─────────────────────────────────────────────────────
TIER_COEFFICIENTS = {1: 0.4, 2: 0.7, 3: 1.0, 4: 1.3, 5: 1.6}
TIER_LABELS = {
    1: "Très aménagée",
    2: "Aménagée",
    3: "Référence",
    4: "Confortable",
    5: "Très confortable",
}

BUDGET_TYPE_LABELS = {
    "CHARGE_FIXE": "Charge fixe",
    "CAPITATION":  "Capitation",
    "PROJET":      "Projet",
    "RESERVE":     "Réserve",
    "AUTRE":       "Autre",
}

METHOD_LABELS = {
    "CASH":     "Espèces",
    "TRANSFER": "Virement",
    "CHECK":    "Chèque",
    "OTHER":    "Autre",
}


def _round2(v: float) -> Decimal:
    return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def _get_current_year(db: AsyncSession) -> Optional[FiscalYear]:
    r = await db.execute(select(FiscalYear).where(FiscalYear.is_current == True))
    return r.scalar_one_or_none()


async def _legacy_masonic_year_id(db: AsyncSession) -> Optional[int]:
    """Valeur de compatibilité pour la colonne masonic_year_id des tables
    finance — héritée (NOT NULL en base), mais sans rôle fonctionnel depuis la
    bascule sur FiscalYear (année civile). On la renseigne juste pour
    satisfaire la contrainte SQLite existante, sans jamais la lire ni la
    filtrer côté application."""
    r = await db.execute(select(MasonicYear.id).where(MasonicYear.is_current == True).limit(1))
    my_id = r.scalar_one_or_none()
    if my_id:
        return my_id
    r2 = await db.execute(select(MasonicYear.id).order_by(MasonicYear.id.desc()).limit(1))
    return r2.scalar_one_or_none()


CAPITATION_NATIONALE_CATEGORY_NAME = "Capitation nationale (GODF)"
CAPITATION_REGIONALE_CATEGORY_NAME = "Capitation régionale (CAALA)"


def _full_payment_date(contrib: MemberContribution) -> Optional[date]:
    """Date du dernier paiement enregistré — proposée en plus de la date du
    jour quand on émet un quitus. Le statut PAID fait déjà foi (c'est le
    trésorier qui l'a constaté) : ne PAS recalculer un seuil cumulé/montant
    dû à quelques centimes près, qui bloquerait sur un simple écart
    d'arrondi bancaire toléré par le trésorier (ex: 17 centimes). None si
    aucun paiement (ex: EXEMPT)."""
    if not contrib.payments:
        return None
    return max(p.payment_date for p in contrib.payments)


def _capitation_bucket(category_name: Optional[str]) -> Optional[str]:
    """Classe une catégorie de Mouvement en 'nationale' (GODF), 'regionale'
    (CAALA) ou 'autre' (capitation non classifiée) — ou None si la catégorie
    n'a rien à voir avec la capitation.

    Exige explicitement le mot "capitation" dans le nom : une catégorie
    nommée juste "GODF" ou "CAALA" peut aussi servir à d'autres frais payés
    à l'obédience (taxes, formations, etc.) qui sont de vraies charges de la
    loge — seule une catégorie dédiée à la capitation (ex. "Capitation
    nationale (GODF)") doit être traitée comme un flux de transit exclu des
    charges. GODF (national) et CAALA (régional) sont deux destinataires
    distincts, à ne jamais confondre."""
    if not category_name:
        return None
    n = category_name.lower()
    if "capitation" not in n:
        return None
    if "godf" in n or "national" in n:
        return "nationale"
    if "caala" in n or "région" in n or "regional" in n or "régional" in n:
        return "regionale"
    return "autre"


async def _get_or_create_config(db: AsyncSession, year_id: int) -> ContributionConfig:
    # fiscal_year_id est contraint UNIQUE en base depuis la bascule FiscalYear
    # (Chantier A) — un doublon ne devrait plus pouvoir se créer, mais on reste
    # défensif (ordre explicite plutôt que de dépendre de l'ordre naturel) au
    # cas où une ligne héritée de l'ancien système (masonic_year_id) l'aurait
    # échappé.
    r = await db.execute(
        select(ContributionConfig)
        .where(ContributionConfig.fiscal_year_id == year_id)
        .order_by(ContributionConfig.updated_at.desc(), ContributionConfig.id.desc())
    )
    cfg = r.scalars().first()
    if not cfg:
        cfg = ContributionConfig(
            fiscal_year_id=year_id,
            masonic_year_id=await _legacy_masonic_year_id(db),
            reference_amount=0,
            national_capitation_rate=0,
            regional_capitation_rate=0,
            active_members_count=0,
        )
        db.add(cfg)
        await db.flush()
        # Créer les 5 tiers
        for n, coeff in TIER_COEFFICIENTS.items():
            db.add(ContributionTier(config_id=cfg.id, tier_number=n,
                                    label=TIER_LABELS[n], coefficient=coeff, amount=0))
        await db.flush()

    # Catégories fixes pour les virements de capitation — GODF (national) et
    # CAALA (régional) sont deux destinataires distincts, donc deux
    # catégories séparées, chacune disponible directement dans le menu
    # déroulant des Mouvements (au lieu de compter sur une saisie libre), pour
    # fiabiliser le suivi "payé / reste à payer" sur le Bilan et le tableau
    # de bord.
    rcats = await db.execute(
        select(BudgetCategory).where(BudgetCategory.fiscal_year_id == year_id)
    )
    existing_buckets = {_capitation_bucket(c.name) for c in rcats.scalars().all()}
    if "nationale" not in existing_buckets or "regionale" not in existing_buckets:
        legacy_my_id = await _legacy_masonic_year_id(db)
        if "nationale" not in existing_buckets:
            db.add(BudgetCategory(
                masonic_year_id=legacy_my_id,
                fiscal_year_id=year_id,
                name=CAPITATION_NATIONALE_CATEGORY_NAME,
                type=TransactionType.EXPENSE,
            ))
        if "regionale" not in existing_buckets:
            db.add(BudgetCategory(
                masonic_year_id=legacy_my_id,
                fiscal_year_id=year_id,
                name=CAPITATION_REGIONALE_CATEGORY_NAME,
                type=TransactionType.EXPENSE,
            ))
        await db.flush()

    return cfg


def _recompute_tiers(cfg: ContributionConfig) -> None:
    """Recalcule les montants des 5 tiers depuis le reference_amount."""
    ref = float(cfg.reference_amount or 0)
    for tier in cfg.tiers:
        tier.amount = float(_round2(ref * float(tier.coefficient)))


async def _compute_t3_from_budget(db: AsyncSession, year_id: int,
                                   cfg: ContributionConfig) -> Decimal:
    """
    T3 = total des charges du budget / Σ(coeff_i × count_i)
    où count_i = nombre de membres actifs en tranche i.

    Important : le budget saisi contient les **charges propres** de la loge
    (location, fonctionnement, etc.) — PAS les capitations qui sont collectées
    et reversées 1:1 à l'obédience en sus de la cotisation. Donc on NE déduit
    PAS les capitations du total ici (sinon on les compterait deux fois en
    négatif et on aboutirait à 0 dans le cas fréquent où charges ≈ capitations
    cumulées).
    """
    # Total charges — exclut explicitement les lignes direction=INCOME
    # (rentrées prévisionnelles) : le T3 ne doit dépendre que des charges
    # propres de la loge, jamais des recettes attendues.
    r = await db.execute(
        select(func.sum(BudgetLine.amount))
        .where(
            BudgetLine.fiscal_year_id == year_id,
            BudgetLine.direction == TransactionType.EXPENSE,
        )
    )
    total_charges = float(r.scalar_one() or 0)

    # Nombre de membres redevables de cette année (actifs, ou partis
    # pendant/après le début de l'année — capitation due en année pleine)
    fy = await db.get(FiscalYear, year_id)
    liable_condition = member_liable_for_year_condition(fy.start_date) if fy else Member.status == MemberStatus.ACTIVE
    r2 = await db.execute(
        select(func.count(Member.id)).where(liable_condition)
    )
    active_count = r2.scalar_one() or 1

    # Distribution par tranche (depuis member_contributions)
    tier_counts: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    r3 = await db.execute(
        select(ContributionTier.tier_number, func.count(MemberContribution.id))
        .join(MemberContribution, MemberContribution.tier_id == ContributionTier.id)
        .where(MemberContribution.fiscal_year_id == year_id)
        .group_by(ContributionTier.tier_number)
    )
    assigned_total = 0
    for tier_num, cnt in r3.all():
        tier_counts[tier_num] = cnt
        assigned_total += cnt

    # Membres non affectés → T3 par défaut pour le calcul
    tier_counts[3] += max(0, active_count - assigned_total)

    # Σ coeff × count
    denom = sum(TIER_COEFFICIENTS[n] * c for n, c in tier_counts.items())
    if denom <= 0:
        denom = active_count  # fallback

    cfg.active_members_count = active_count

    return _round2(total_charges / denom)


# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/", response_class=HTMLResponse)
async def finance_dashboard(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: Optional[str] = None,
    status_filter: Optional[str] = None,  # retard | ajour | all
    year_id: Optional[int] = None,
):
    user, member = ctx

    r_years = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r_years.scalars().all()

    year = None
    if year_id:
        year = await db.get(FiscalYear, year_id)
    if not year:
        year = next((y for y in years if y.is_current), years[0] if years else None)

    if not year:
        return templates.TemplateResponse(request, "pages/finance/dashboard.html", {
            "current_member": member, "current_user": user,
            "years": years, "year": None, "stats": None, "member_states": [],
            "is_admin": user.is_admin,
            "can_manage": user.is_admin or can_manage_finance(member),
        })

    cfg = await _get_or_create_config(db, year.id)
    await db.refresh(cfg, ["tiers"])

    # ── Membres actifs ────────────────────────────────────────────────────────
    # Un membre avec des droits admin reste un cotisant réel — ne pas
    # l'exclure du suivi des cotisations (seul le compte technique "admin" de
    # démarrage n'est pas un vrai membre, mais ça se règle par son statut,
    # pas en excluant tous les comptes admin).
    rm = await db.execute(
        select(Member)
        .where(member_liable_for_year_condition(year.start_date))
        .order_by(Member.last_name, Member.first_name)
    )
    all_members = rm.scalars().all()

    # ── Contributions de l'année ──────────────────────────────────────────────
    rc = await db.execute(
        select(MemberContribution)
        .where(MemberContribution.fiscal_year_id == year.id)
        .options(selectinload(MemberContribution.payments),
                 selectinload(MemberContribution.quitus))
    )
    contributions_map: dict[int, MemberContribution] = {c.member_id: c for c in rc.scalars().all()}

    # ── Tiers map ────────────────────────────────────────────────────────────
    tiers_map: dict[int, ContributionTier] = {t.id: t for t in cfg.tiers}

    # ── Éligibilité au vote interne : à jour au prorata du temps écoulé sur
    # l'année civile (ex. en juin, il faut avoir payé au moins 6/12 de la
    # cotisation due) — pas besoin d'être totalement soldé.
    today_ref = date.today()
    if today_ref > year.end_date:
        required_months = 12  # année passée : totalité exigible
    elif today_ref < year.start_date:
        required_months = 0   # année future : rien encore exigible
    else:
        required_months = today_ref.month
    vote_required_ratio = required_months / 12

    # ── État par membre ───────────────────────────────────────────────────────
    member_states = []
    for m in all_members:
        c = contributions_map.get(m.id)
        if c:
            due = float(c.total_amount)
            paid = float(c.amount_paid)
            remaining = float(c.amount_remaining)
            advance = max(0.0, -remaining)
            tier = tiers_map.get(c.tier_id)
            is_late = remaining > 0.005 and c.status not in (
                ContributionStatus.PAID, ContributionStatus.EXEMPT
            )
            is_ok = c.status in (ContributionStatus.PAID, ContributionStatus.EXEMPT) or remaining <= 0.005
            if c.status == ContributionStatus.EXEMPT or due <= 0:
                is_vote_ok = True
            else:
                is_vote_ok = paid >= (due * vote_required_ratio - 0.005)
        else:
            due = paid = remaining = advance = 0.0
            tier = is_late = None
            is_ok = False
            is_vote_ok = False

        # Filtre texte
        if search:
            s = search.lower()
            if s not in m.last_name.lower() and s not in m.first_name.lower():
                continue

        # Filtre statut
        if status_filter == "retard" and not is_late:
            continue
        if status_filter == "ajour" and not is_ok:
            continue

        member_states.append({
            "member": m,
            "contrib": c,
            "tier": tier,
            "due": due,
            "paid": paid,
            "remaining": remaining,
            "advance": advance,
            "is_late": is_late,
            "is_ok": is_ok,
            "is_vote_ok": is_vote_ok,
        })

    # ── Stats globales (sur les membres non-admin uniquement) ────────────────
    _member_ids = {m.id for m in all_members}
    all_contribs = [c for c in contributions_map.values() if c.member_id in _member_ids]
    total_due   = sum(float(c.total_amount) for c in all_contribs)
    total_paid  = sum(float(c.amount_paid)  for c in all_contribs)
    # Somme des soldes dus par les membres en retard, sans compensation par
    # les avances d'autres membres (l'avance d'un membre ne règle pas la
    # dette d'un autre) — cohérent avec le badge "X membres en retard" et
    # avec le détail "Top retardataires" affichés juste à côté.
    total_remaining = sum(
        max(0.0, float(c.total_amount) - float(c.amount_paid))
        for c in all_contribs
        if c.status not in (ContributionStatus.PAID, ContributionStatus.EXEMPT)
    )
    total_advances  = sum(
        max(0.0, float(c.amount_paid) - float(c.total_amount))
        for c in all_contribs
    )
    late_count  = sum(1 for ms in member_states if ms["is_late"])
    paid_count  = sum(1 for c in all_contribs if c.status in (
        ContributionStatus.PAID, ContributionStatus.EXEMPT))
    unassigned  = len(all_members) - len(all_contribs)

    # Budget total (charges uniquement — l'indicateur "Budget prévu vs
    # dépenses engagées" ne doit pas être gonflé par des rentrées
    # prévisionnelles, qui ne sont pas des charges).
    rb = await db.execute(
        select(func.sum(BudgetLine.amount)).where(
            BudgetLine.fiscal_year_id == year.id,
            BudgetLine.direction == TransactionType.EXPENSE,
        )
    )
    total_budget = float(rb.scalar_one() or 0)

    rb_income = await db.execute(
        select(func.sum(BudgetLine.amount)).where(
            BudgetLine.fiscal_year_id == year.id,
            BudgetLine.direction == TransactionType.INCOME,
        )
    )
    total_budget_income = float(rb_income.scalar_one() or 0)

    # Trésorerie théorique = initiale + encaissé + autres recettes - dépenses
    # (la capitation payée à l'obédience est une vraie sortie de caisse, elle
    # compte normalement ici).
    rt_income = await db.execute(
        select(func.sum(Transaction.amount))
        .where(Transaction.fiscal_year_id == year.id, Transaction.type == TransactionType.INCOME)
    )
    other_income  = float(rt_income.scalar_one() or 0)
    initial_treasury = float(cfg.initial_treasury or 0)

    # Dépenses détaillées par catégorie, pour isoler la capitation (nationale
    # GODF / régionale CAALA — deux destinataires distincts) des charges
    # propres de la loge : la capitation est un transit, pas une ligne du
    # budget voté, donc elle ne doit pas gonfler "dépenses engagées".
    r_exp_txns = await db.execute(
        select(Transaction)
        .options(selectinload(Transaction.category))
        .where(Transaction.fiscal_year_id == year.id, Transaction.type == TransactionType.EXPENSE)
    )
    capitation_paid_nationale = 0.0
    capitation_paid_regionale = 0.0
    capitation_paid_autre = 0.0
    total_expense = 0.0
    for t in r_exp_txns.scalars().all():
        amt = float(t.amount)
        total_expense += amt
        bucket = _capitation_bucket(t.category.name if t.category else None)
        if bucket == "nationale":
            capitation_paid_nationale += amt
        elif bucket == "regionale":
            capitation_paid_regionale += amt
        elif bucket == "autre":
            capitation_paid_autre += amt

    theoretical_treasury = initial_treasury + total_paid + other_income - total_expense

    # Budget prévu vs dépenses déjà engagées — hors capitation (transit, pas
    # une charge votée par la loge).
    capitation_paid_total_actual = capitation_paid_nationale + capitation_paid_regionale + capitation_paid_autre
    total_expense_budget = total_expense - capitation_paid_total_actual
    budget_balance = total_budget - total_expense_budget
    budget_consumed_pct = (total_expense_budget / total_budget * 100) if total_budget > 0 else 0.0

    # Capitations GODF (nationale) / CAALA (régionale) — simple indicateur de
    # suivi, non-bloquant (pas de gestion automatisée : la loge reverse les
    # capitations collectées à chaque obédience, pas de calendrier
    # d'échéances à automatiser). Juste un repère avant l'obligation d'être
    # soldé fin juillet (Convent fin août). Deux destinataires distincts :
    # GODF (national) et CAALA (région), suivis séparément.
    capitation_expected = sum(float(c.capitation_amount) for c in all_contribs)
    nat_rate = float(cfg.national_capitation_rate or 0)
    reg_rate = float(cfg.regional_capitation_rate or 0)
    rate_total = nat_rate + reg_rate
    if rate_total > 0:
        capitation_expected_nationale = capitation_expected * (nat_rate / rate_total)
    else:
        capitation_expected_nationale = 0.0
    capitation_expected_regionale = capitation_expected - capitation_expected_nationale

    stats = {
        "total_due":      total_due,
        "total_paid":     total_paid,
        "total_remaining": total_remaining,
        "total_advances": total_advances,
        "late_count":     late_count,
        "paid_count":     paid_count,
        "unassigned":     unassigned,
        "total_budget":   total_budget,
        "total_budget_income": total_budget_income,
        "budget_balance": budget_balance,
        "budget_consumed_pct": budget_consumed_pct,
        "active_count":   len(all_members),
        "initial_treasury": initial_treasury,
        "other_income":   other_income,
        "total_expense":  total_expense,
        "theoretical_treasury": theoretical_treasury,
        "capitation_expected": capitation_expected,
        "capitation_paid": capitation_paid_total_actual,
        "capitation_expected_nationale": capitation_expected_nationale,
        "capitation_paid_nationale": capitation_paid_nationale,
        "capitation_expected_regionale": capitation_expected_regionale,
        "capitation_paid_regionale": capitation_paid_regionale,
        "capitation_deadline": date(year.start_date.year, 7, 31),
        "vote_required_months": required_months,
        "vote_not_ok_count": sum(1 for ms in member_states if not ms["is_vote_ok"]),
    }

    # Top 10 retardataires (non filtré)
    all_late = [
        {"member": m, "remaining": float(c.amount_remaining)}
        for m, c in [(m, contributions_map[m.id]) for m in all_members if m.id in contributions_map]
        if float(contributions_map[m.id].amount_remaining) > 0.005
        and contributions_map[m.id].status not in (ContributionStatus.PAID, ContributionStatus.EXEMPT)
    ]
    all_late.sort(key=lambda x: -x["remaining"])
    top_late = all_late[:10]

    return templates.TemplateResponse(request, "pages/finance/dashboard.html", {
        "current_member": member,
        "current_user": user,
        "years": years,
        "year": year,
        "cfg": cfg,
        "stats": stats,
        "tier_labels": TIER_LABELS,
        "is_admin": user.is_admin,
        "can_manage": user.is_admin or can_manage_finance(member),
        "member_states": member_states,
        "top_late": top_late,
        "search": search or "",
        "status_filter": status_filter or "all",
        "ContributionStatus": ContributionStatus,
    })


# ══════════════════════════════════════════════════════════════════════════════
# BUDGET
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/budget", response_class=HTMLResponse)
async def budget_view(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
):
    user, member = ctx
    # Liste des années
    r = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r.scalars().all()

    selected_year = None
    if year_id:
        selected_year = await db.get(FiscalYear, year_id)
    if not selected_year:
        selected_year = next((y for y in years if y.is_current), years[0] if years else None)

    budget_lines: list[BudgetLine] = []
    cfg = None
    total_charges = Decimal("0")
    total_budget_income = Decimal("0")
    charges_by_cat: dict[str, Decimal] = {}
    produits_by_cat: dict[str, Decimal] = {}

    if selected_year:
        r2 = await db.execute(
            select(BudgetLine)
            .where(BudgetLine.fiscal_year_id == selected_year.id)
            .order_by(BudgetLine.order_position, BudgetLine.id)
        )
        budget_lines = r2.scalars().all()
        # total_charges = seules les lignes EXPENSE : c'est ce montant qui sert
        # de base au calcul du T3 (_compute_t3_from_budget), les rentrées
        # prévisionnelles (direction=INCOME) n'y entrent jamais.
        total_charges = sum(
            (Decimal(str(l.amount)) for l in budget_lines if l.direction == TransactionType.EXPENSE),
            Decimal("0"),
        )
        total_budget_income = sum(
            (Decimal(str(l.amount)) for l in budget_lines if l.direction == TransactionType.INCOME),
            Decimal("0"),
        )
        cfg = await _get_or_create_config(db, selected_year.id)
        await db.refresh(cfg, ["tiers"])

        # Réalisé par catégorie (réutilise le calcul du Bilan, même source de
        # vérité) — pour afficher directement sur la page Budget ce qui a déjà
        # été dépensé/encaissé face à ce qui a été voté, sans devoir aller sur
        # le Bilan.
        bilan_data = await _compute_bilan(db, selected_year, None, None)
        charges_by_cat = bilan_data["charges_by_cat"]
        produits_by_cat = bilan_data["produits_by_cat"]

    can_edit = user.is_admin or can_manage_finance(member)

    # État de l'appel à tranche (fenêtre, dates, badge, etc.)
    from app.services.contribution_state import get_appel_state
    appel_state = get_appel_state(cfg)

    # Snapshot d'annulation disponible (TTL 1h) ?
    undo_snapshot = None
    if cfg:
        try:
            from app.services.settings_store import get_setting
            snap = await get_setting(f"finance_t3_snapshot_{cfg.fiscal_year_id}", db=db)
            if snap and snap.get("ts"):
                snap_dt = datetime.fromisoformat(snap["ts"])
                if datetime.utcnow() - snap_dt < timedelta(hours=1):
                    snap["age_minutes"] = int((datetime.utcnow() - snap_dt).total_seconds() // 60)
                    undo_snapshot = snap
        except Exception:
            pass

    # Année civile courante au sens "is_current"
    current_year = next((y for y in years if y.is_current), None)
    is_current_selected = selected_year and selected_year.is_current
    is_future_selected = (
        selected_year and current_year
        and selected_year.start_date > current_year.start_date
    )
    is_past_selected = (
        selected_year and current_year
        and selected_year.end_date < current_year.start_date
    )

    return templates.TemplateResponse(request, "pages/finance/budget.html", {
        "current_member": member,
        "current_user": user,
        "years": years,
        "selected_year": selected_year,
        "budget_lines": budget_lines,
        "budget_type_labels": BUDGET_TYPE_LABELS,
        "total_charges": total_charges,
        "total_budget_income": total_budget_income,
        "charges_by_cat": charges_by_cat,
        "produits_by_cat": produits_by_cat,
        "cfg": cfg,
        "BudgetLineType": BudgetLineType,
        "TransactionType": TransactionType,
        "tier_labels": TIER_LABELS,
        "tier_coefficients": TIER_COEFFICIENTS,
        "is_admin": user.is_admin,
        "can_edit": can_edit,
        "appel_state": appel_state,
        "is_current_selected": is_current_selected,
        "is_future_selected": is_future_selected,
        "is_past_selected": is_past_selected,
        "today": date.today(),
        "undo_snapshot": undo_snapshot,
        "default_label": str(date.today().year + 1),
        "default_start": f"{date.today().year + 1}-01-01",
        "default_end": f"{date.today().year + 1}-12-31",
    })


@router.post("/budget/add")
async def budget_add(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    label: Annotated[str, Form()],
    btype: Annotated[str, Form()],
    amount: Annotated[float, Form()],
    category_label: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
    direction: Annotated[str, Form()] = "EXPENSE",
):
    _, actor_member = ctx
    r = await db.execute(
        select(func.count(BudgetLine.id)).where(BudgetLine.fiscal_year_id == year_id)
    )
    pos = r.scalar_one() or 0

    line = BudgetLine(
        fiscal_year_id=year_id,
        masonic_year_id=await _legacy_masonic_year_id(db),
        label=label.strip(),
        type=BudgetLineType(btype),
        direction=TransactionType(direction),
        category_label=category_label.strip() or None,
        amount=amount,
        order_position=pos,
        notes=notes.strip() or None,
        closed=False,
    )
    db.add(line)
    await db.flush()
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_BUDGET_LINE_ADD",
        target_type="budget_line", target_id=line.id, target_label=line.label,
        details=(f"+{amount:.2f}€ (recette prévisionnelle)" if line.direction == TransactionType.INCOME else f"{amount:.2f}€")
                + (f" — {category_label.strip()}" if category_label.strip() else ""),
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


@router.post("/budget/import-csv")
async def budget_import_csv(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    csvfile: UploadFile = File(...),
):
    """Import CSV : colonnes Catégorie,Libellé,Montant (séparateur ; ou ,)."""
    _, actor_member = ctx
    content = await csvfile.read()
    text = content.decode("utf-8-sig")  # gère le BOM Excel
    dialect = "excel" if "," in text.split("\n")[0] else "excel-tab"
    # Détecter le séparateur ; vs ,
    first_line = text.split("\n")[0]
    sep = ";" if first_line.count(";") >= first_line.count(",") else ","

    reader = csv.DictReader(io.StringIO(text), delimiter=sep)

    # Compter les lignes existantes pour l'ordre
    r = await db.execute(
        select(func.count(BudgetLine.id)).where(BudgetLine.fiscal_year_id == year_id)
    )
    pos = r.scalar_one() or 0
    legacy_my_id = await _legacy_masonic_year_id(db)
    n_imported = 0

    for row in reader:
        # Accepte différents noms de colonnes
        cat = (row.get("Catégorie") or row.get("Categorie") or row.get("categorie") or "").strip()
        lbl = (row.get("Libellé") or row.get("Libelle") or row.get("libelle") or row.get("label") or "").strip()
        amt_raw = (row.get("Montant") or row.get("montant") or "0").strip().replace(",", ".").replace(" ", "").replace("€", "")
        if not lbl:
            continue
        try:
            amt = float(amt_raw)
        except ValueError:
            amt = 0.0

        db.add(BudgetLine(
            fiscal_year_id=year_id,
            masonic_year_id=legacy_my_id,
            label=lbl,
            type=BudgetLineType.CHARGE_FIXE,
            category_label=cat or None,
            amount=amt,
            order_position=pos,
        ))
        pos += 1
        n_imported += 1

    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_BUDGET_IMPORT_CSV",
        target_type="fiscal_year", target_id=year_id,
        target_label=f"Année {year_id}",
        details=f"{n_imported} ligne(s) importée(s) depuis {csvfile.filename}",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


@router.post("/budget/{line_id}/edit")
async def budget_edit(
    request: Request,
    line_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    label: Annotated[str, Form()],
    amount: Annotated[float, Form()],
    category_label: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
    direction: Annotated[str, Form()] = "EXPENSE",
    closed: Annotated[str, Form()] = "",
    estimated_remaining: Annotated[str, Form()] = "",
):
    user, member = ctx
    if not (user.is_admin or can_manage_finance(member)):
        raise HTTPException(403)
    line = await db.get(BudgetLine, line_id)
    if not line:
        raise HTTPException(404)
    before_label, before_amount = line.label, float(line.amount)
    line.label = label.strip()
    line.amount = amount
    line.category_label = category_label.strip() or None
    line.notes = notes.strip() or None
    line.direction = TransactionType(direction)
    line.closed = bool(closed)
    est = estimated_remaining.strip()
    line.estimated_remaining = max(float(est), 0.0) if est else None
    details_suffix = ""
    if line.closed:
        details_suffix = " — marquée clôturée"
    elif line.estimated_remaining is not None:
        details_suffix = f" — estimation trésorier : {line.estimated_remaining:.2f}€ restant"
    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_BUDGET_LINE_EDIT",
        target_type="budget_line", target_id=line.id, target_label=line.label,
        details=f"« {before_label} » {before_amount:.2f}€ → « {line.label} » {amount:.2f}€" + details_suffix,
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={line.fiscal_year_id}", status_code=303)


@router.post("/budget/new-year")
async def budget_new_year(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    label: Annotated[str, Form()],
    start_date: Annotated[str, Form()],
    end_date: Annotated[str, Form()],
    copy_budget: Annotated[str, Form()] = "",
    source_year_id: Annotated[Optional[int], Form()] = None,
):
    from datetime import date as _date
    from app.services.fiscal_year import create_new_fiscal_year
    user, member = ctx
    if not user.is_admin:
        raise HTTPException(403)

    try:
        new_year = await create_new_fiscal_year(
            db,
            label,
            _date.fromisoformat(start_date),
            _date.fromisoformat(end_date),
            copy_budget_from_year_id=int(source_year_id) if (copy_budget and source_year_id) else None,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_YEAR_CREATE",
        target_type="fiscal_year", target_id=new_year.id, target_label=label,
        details=f"{start_date} → {end_date}" + (" — budget copié" if (copy_budget and source_year_id) else ""),
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={new_year.id}", status_code=303)


@router.post("/budget/activate-year")
async def budget_activate_year(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
):
    """Active un brouillon d'année civile comme année courante (ex: une fois
    le budget définitivement voté en assemblée)."""
    from app.services.fiscal_year import activate_fiscal_year
    user, member = ctx
    if not user.is_admin:
        raise HTTPException(403)

    try:
        year = await activate_fiscal_year(db, year_id)
    except ValueError as e:
        raise HTTPException(400, str(e))

    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_YEAR_ACTIVATE",
        target_type="fiscal_year", target_id=year.id, target_label=year.label,
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year.id}", status_code=303)


@router.post("/budget/{line_id}/delete")
async def budget_delete(
    request: Request,
    line_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    _, actor_member = ctx
    line = await db.get(BudgetLine, line_id)
    if not line:
        raise HTTPException(404)
    year_id = line.fiscal_year_id
    label, amount = line.label, float(line.amount)
    await db.delete(line)
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_BUDGET_LINE_DELETE",
        target_type="budget_line", target_id=line_id, target_label=label,
        details=f"{amount:.2f}€ supprimé",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


async def _compute_budget_comparison(db: AsyncSession, year: FiscalYear, compare_year: Optional[FiscalYear]):
    """Comparatif du budget prévisionnel d'une année face à l'année précédente
    (budget voté N-1 et réalisé N-1 à date), pour présentation en assemblée
    (ex. vote du budget N+1 fin d'année, face au bilan de l'année en cours)."""
    data_year = await _compute_bilan(db, year, None, None)
    data_compare = (
        await _compute_bilan(db, compare_year, None, None) if compare_year else None
    )

    # Catégories "clôturées" / avec une estimation du trésorier, pour l'année
    # de comparaison — mêmes champs que _compute_bilan, utilisés ici pour
    # projeter un total de fin d'année fiable (voir build_rows ci-dessous).
    closed_by_cat_compare = data_compare.get("closed_by_cat", {}) if data_compare else {}
    estimate_by_cat_compare = data_compare.get("estimate_by_cat", {}) if data_compare else {}
    has_estimate_by_cat_compare = data_compare.get("has_estimate_by_cat", {}) if data_compare else {}

    def build_rows(budget_key: str, realised_key: str, projected: bool = False):
        vote_compare = data_compare[budget_key] if data_compare else {}
        realise_compare = data_compare[realised_key] if data_compare else {}
        vote_year = data_year[budget_key]
        all_cats = sorted(set(vote_compare) | set(realise_compare) | set(vote_year))
        rows = []
        for cat in all_cats:
            vc = vote_compare.get(cat, Decimal("0"))
            rc = realise_compare.get(cat, Decimal("0"))
            vy = vote_year.get(cat, Decimal("0"))
            if projected:
                # Projection de fin d'année pour l'année de comparaison : priorité
                # à l'estimation chiffrée du trésorier, puis "clôturée" (rien de
                # plus), sinon calcul mécanique du reste (prévu − réalisé,
                # jamais négatif) — même logique que reste_a_payer_budget dans
                # _compute_bilan. Sans ça, comparer un budget voté sur l'année
                # pleine (N+1) au réalisé À CE JOUR de l'année en cours (N,
                # encore incomplète) est trompeur.
                if has_estimate_by_cat_compare.get(cat):
                    remaining = max(estimate_by_cat_compare.get(cat, Decimal("0")), Decimal("0"))
                elif closed_by_cat_compare.get(cat):
                    remaining = Decimal("0")
                else:
                    remaining = max(vc - rc, Decimal("0"))
                projete = rc + remaining
            else:
                projete = rc
            rows.append({
                "cat": cat, "vote_compare": vc, "realise_compare": rc, "projete_compare": projete,
                "vote_year": vy, "ecart_vs_vote": vy - vc, "ecart_vs_realise": vy - rc,
                "ecart_vs_projete": vy - projete,
            })
        return rows

    charges_rows = build_rows("budget_by_cat", "charges_by_cat", projected=True)
    income_rows = build_rows("budget_income_by_cat", "produits_by_cat", projected=False)

    total_projete_charges = sum((r["projete_compare"] for r in charges_rows), Decimal("0"))

    # Un exercice qui n'a pas encore commencé n'a pas encore été voté en
    # assemblée — ce document le présente alors comme une PROPOSITION, pas
    # un budget déjà adopté. Dès que l'année a démarré (actuelle ou passée),
    # son budget a nécessairement été voté (c'est la condition pour
    # l'activer comme année courante).
    year_is_proposal = year.start_date > date.today()

    return {
        "year": year,
        "year_is_proposal": year_is_proposal,
        "compare_year": compare_year,
        "charges_rows": charges_rows,
        "charges_totals": {
            "vote_compare": data_compare["total_budget"] if data_compare else Decimal("0"),
            "realise_compare": data_compare["total_charges"] if data_compare else Decimal("0"),
            "projete_compare": total_projete_charges,
            "vote_year": data_year["total_budget"],
        },
        "income_rows": income_rows,
        "income_totals": {
            "vote_compare": data_compare["total_budget_income"] if data_compare else Decimal("0"),
            "realise_compare": data_compare["total_produits"] if data_compare else Decimal("0"),
            "projete_compare": data_compare["total_produits"] if data_compare else Decimal("0"),
            "vote_year": data_year["total_budget_income"],
        },
    }


async def _resolve_comparison_years(db: AsyncSession, year_id: Optional[int], compare_year_id: Optional[int]):
    r = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r.scalars().all()
    year = None
    if year_id:
        year = await db.get(FiscalYear, year_id)
    if not year:
        year = next((y for y in years if y.is_current), years[0] if years else None)
    compare_year = None
    if compare_year_id:
        compare_year = await db.get(FiscalYear, compare_year_id)
    elif year:
        # Par défaut : l'année civile précédente (la plus récente dont le
        # début est antérieur à l'année présentée).
        earlier = [y for y in years if y.id != year.id and y.start_date < year.start_date]
        compare_year = max(earlier, key=lambda y: y.start_date, default=None)
    return years, year, compare_year


@router.get("/budget/print", response_class=HTMLResponse)
async def budget_print(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    compare_year_id: Optional[int] = None,
):
    """Vue imprimable du budget prévisionnel, avec comparatif à l'année
    précédente (voté et réalisé) — pour présentation en assemblée."""
    from app.models.lodge import LodgeSettings

    years, year, compare_year = await _resolve_comparison_years(db, year_id, compare_year_id)
    if not year:
        raise HTTPException(404, "Aucune année configurée")

    comparison = await _compute_budget_comparison(db, year, compare_year)

    ls_r = await db.execute(select(LodgeSettings).limit(1))
    lodge = ls_r.scalar_one_or_none()

    return templates.TemplateResponse(request, "pages/finance/budget_print.html", {
        "lodge": lodge,
        "years": years,
        "generated_on": date.today().strftime("%d/%m/%Y"),
        **comparison,
    })


@router.get("/budget/export-pdf")
async def budget_export_pdf(
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    compare_year_id: Optional[int] = None,
):
    """Export PDF du budget prévisionnel, avec comparatif à l'année
    précédente (voté et réalisé) — pour présentation en assemblée."""
    from app.config import get_settings
    from app.services.budget_pdf import build_budget_pdf

    years, year, compare_year = await _resolve_comparison_years(db, year_id, compare_year_id)
    if not year:
        raise HTTPException(404, "Aucune année configurée")

    comparison = await _compute_budget_comparison(db, year, compare_year)

    settings = get_settings()
    pdf = build_budget_pdf(settings.lodge_name, comparison)

    filename = f"budget_{year.label.replace(' ', '_')}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.post("/config/undo-recalc")
async def config_undo_recalc(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
):
    """Restaure les valeurs T3 + capitations + tiers depuis le dernier snapshot
    (TTL 1h). Utile si tu as cliqué « Recalculer » par erreur."""
    user, member = ctx
    from app.services.settings_store import get_setting, set_setting
    key = f"finance_t3_snapshot_{year_id}"
    snap = await get_setting(key, db=db)
    if not snap:
        raise HTTPException(404, "Aucun snapshot disponible (TTL expiré ou déjà restauré)")

    # Vérifie le TTL (1h)
    try:
        snap_ts = datetime.fromisoformat(snap.get("ts"))
        if datetime.utcnow() - snap_ts > timedelta(hours=1):
            raise HTTPException(410, "Snapshot expiré (plus d'1 heure)")
    except (ValueError, TypeError):
        raise HTTPException(500, "Snapshot corrompu")

    cfg = await _get_or_create_config(db, year_id)
    await db.refresh(cfg, ["tiers"])

    # Restauration des valeurs principales
    cfg.reference_amount = snap["reference_amount"]
    cfg.national_capitation_rate = snap["national_capitation_rate"]
    cfg.regional_capitation_rate = snap["regional_capitation_rate"]
    cfg.initial_treasury = snap.get("initial_treasury", 0)
    # Restauration des tiers
    tier_by_num = {t.tier_number: t for t in cfg.tiers}
    for t_snap in snap.get("tiers", []):
        tier = tier_by_num.get(t_snap["tier_number"])
        if tier:
            tier.amount = t_snap["amount"]

    # Audit log de l'undo
    try:
        from app.services.audit import log_audit
        await log_audit(
            db, actor_id=member.id if member else None,
            action="FINANCE_CONFIG_UNDO",
            target_type="contribution_config", target_id=cfg.id,
            target_label=f"Année {year_id}",
            details=f"Restauré T3={snap['reference_amount']:.2f}€ depuis snapshot du {snap.get('ts')}",
            request=request,
        )
    except Exception:
        pass

    # Suppression du snapshot (on ne peut undo qu'une fois)
    try:
        await set_setting(db, key, None, actor_id=member.id if member else None)
    except Exception:
        pass

    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


@router.post("/config/update")
async def config_update(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    national_capitation: Annotated[float, Form()],
    regional_capitation: Annotated[float, Form()],
    initial_treasury: Annotated[float, Form()] = 0.0,
    auto_t3: Annotated[str, Form()] = "off",
    manual_t3: Annotated[float, Form()] = 0.0,
    fiscal_year_label: Annotated[str, Form()] = "",
    capitations_published_at: Annotated[str, Form()] = "",
    tier_selection_opens_at: Annotated[str, Form()] = "",
    tier_selection_closes_at: Annotated[str, Form()] = "",
):
    user, member = ctx
    cfg = await _get_or_create_config(db, year_id)
    await db.refresh(cfg, ["tiers"])

    # ── SNAPSHOT pour permettre un undo ────────────────────────────────────────
    # On stocke l'état avant modification dans SystemSetting (TTL ~1h).
    snapshot_before = {
        "ts": datetime.utcnow().isoformat(),
        "actor_id": member.id if member else None,
        "actor_name": (f"{member.last_name} {member.first_name}" if member else "—"),
        "reference_amount": float(cfg.reference_amount or 0),
        "national_capitation_rate": float(cfg.national_capitation_rate or 0),
        "regional_capitation_rate": float(cfg.regional_capitation_rate or 0),
        "initial_treasury": float(cfg.initial_treasury or 0),
        "tiers": [
            {"tier_number": t.tier_number, "amount": float(t.amount)}
            for t in cfg.tiers
        ],
    }
    try:
        from app.services.settings_store import set_setting
        await set_setting(db, f"finance_t3_snapshot_{year_id}",
                          snapshot_before, actor_id=member.id if member else None)
    except Exception:
        pass

    # Audit log avant changement
    try:
        from app.services.audit import log_audit
        await log_audit(
            db, actor_id=member.id if member else None,
            action="FINANCE_CONFIG_UPDATE",
            target_type="contribution_config", target_id=cfg.id,
            target_label=f"Année {year_id}",
            details=(
                f"Avant : T3={snapshot_before['reference_amount']:.2f}€, "
                f"nat={snapshot_before['national_capitation_rate']:.2f}€, "
                f"reg={snapshot_before['regional_capitation_rate']:.2f}€ — "
                f"mode={'auto' if auto_t3 == 'on' else 'manuel'}"
            ),
            request=request,
        )
    except Exception:
        pass

    cfg.national_capitation_rate = national_capitation
    cfg.regional_capitation_rate = regional_capitation
    cfg.initial_treasury = initial_treasury

    # Champs temporels (string vide = NULL)
    def _parse_date(s: str):
        s = (s or "").strip()
        if not s:
            return None
        try:
            return date.fromisoformat(s)
        except ValueError:
            return None
    cfg.fiscal_year_label = (fiscal_year_label or "").strip() or None
    cfg.capitations_published_at = _parse_date(capitations_published_at)
    cfg.tier_selection_opens_at = _parse_date(tier_selection_opens_at)
    cfg.tier_selection_closes_at = _parse_date(tier_selection_closes_at)

    if auto_t3 == "on":
        cfg.reference_amount = float(await _compute_t3_from_budget(db, year_id, cfg))
    else:
        cfg.reference_amount = manual_t3

    _recompute_tiers(cfg)

    # ── Resynchroniser toutes les cotisations ouvertes (PENDING / PARTIAL) ──
    # Quand le barème change, les montants dus doivent être recalculés pour que
    # Σ(parts membres) == budget total.
    await db.flush()  # s'assurer que les nouveaux tier.amount sont visibles

    tier_by_id = {t.id: t for t in cfg.tiers}
    full_capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
    affiliés = await _affilié_ids(db)

    open_r = await db.execute(
        select(MemberContribution).where(
            MemberContribution.fiscal_year_id == year_id,
            MemberContribution.status.in_([ContributionStatus.PENDING, ContributionStatus.PARTIAL]),
        )
    )
    for contrib in open_r.scalars().all():
        tier = tier_by_id.get(contrib.tier_id)
        if tier:
            new_base = float(tier.amount)
            cap = 0.0 if contrib.member_id in affiliés else full_capitation
            contrib.base_amount = new_base
            contrib.capitation_amount = cap
            contrib.total_amount = new_base + cap

    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


@router.post("/config/adjust-treasury")
async def config_adjust_treasury(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    amount: Annotated[float, Form()],
    reason: Annotated[str, Form()],
):
    """Correction ponctuelle de la trésorerie initiale en cours d'année (écart
    constaté avec le relevé bancaire) — n'affecte ni les taux de capitation ni
    le barème T3, contrairement à « Recalculer le barème »."""
    user, member = ctx
    reason = reason.strip()
    if not reason:
        raise HTTPException(400, "Le motif de l'ajustement est requis")

    cfg = await _get_or_create_config(db, year_id)
    before = float(cfg.initial_treasury or 0)
    cfg.initial_treasury = amount

    from app.services.audit import log_audit
    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_TREASURY_ADJUST",
        target_type="contribution_config", target_id=cfg.id,
        target_label=f"Année {year_id}",
        details=f"Trésorerie initiale : {before:.2f}€ → {amount:.2f}€ — motif : {reason}",
        request=request,
    )

    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


@router.post("/config/toggle-capitation-closed")
async def config_toggle_capitation_closed(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    which: Annotated[str, Form()],  # "nationale" | "regionale"
    closed: Annotated[str, Form()] = "",
):
    """Déclare (ou annule) que la capitation nationale (GODF) ou régionale
    (CAALA) de l'année est soldée selon le trésorier — indépendant du calcul
    mécanique collecté/reversé du Bilan, qui peut diverger du montant réel
    facturé par l'obédience. N'affecte que l'affichage, jamais le T3."""
    user, member = ctx
    if which not in ("nationale", "regionale"):
        raise HTTPException(400, "Paramètre 'which' invalide")

    cfg = await _get_or_create_config(db, year_id)
    is_closed = bool(closed)
    if which == "nationale":
        cfg.capitation_nationale_closed = is_closed
    else:
        cfg.capitation_regionale_closed = is_closed

    from app.services.audit import log_audit
    label = "GODF (nationale)" if which == "nationale" else "CAALA (régionale)"
    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_CAPITATION_CLOSED_TOGGLE",
        target_type="contribution_config", target_id=cfg.id,
        target_label=f"Année {year_id}",
        details=f"Capitation {label} marquée {'soldée' if is_closed else 'non soldée'} par le trésorier",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/bilan?year_id={year_id}", status_code=303)


# ── Export CSV retardataires ──────────────────────────────────────────────────

@router.get("/cotisations/export-csv")
async def export_retardataires_csv(
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
):
    year = await _get_current_year(db) if not year_id else await db.get(FiscalYear, year_id)
    if not year:
        raise HTTPException(404)

    rm = await db.execute(
        select(Member).where(member_liable_for_year_condition(year.start_date))
        .order_by(Member.last_name, Member.first_name)
    )
    members = rm.scalars().all()

    rc = await db.execute(
        select(MemberContribution)
        .where(MemberContribution.fiscal_year_id == year.id)
        .options(selectinload(MemberContribution.payments))
    )
    cmap = {c.member_id: c for c in rc.scalars().all()}

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Nom", "Prénom", "Dû (€)", "Payé (€)", "Reste (€)", "Statut"])
    for m in members:
        c = cmap.get(m.id)
        if c:
            due = float(c.total_amount)
            paid = float(c.amount_paid)
            remaining = float(c.amount_remaining)
            status = c.status.value
        else:
            due = paid = remaining = 0.0
            status = "NON ASSIGNÉ"
        writer.writerow([m.last_name, m.first_name,
                         f"{due:.2f}", f"{paid:.2f}", f"{remaining:.2f}", status])

    output.seek(0)
    filename = f"cotisations_{year.label.replace(' ', '_')}.csv"
    return StreamingResponse(
        io.BytesIO(output.read().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ══════════════════════════════════════════════════════════════════════════════
# COTISATIONS
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/cotisations", response_class=HTMLResponse)
async def cotisations_view(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    status_filter: Optional[str] = None,
):
    user, member = ctx
    r = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r.scalars().all()

    selected_year = None
    if year_id:
        selected_year = await db.get(FiscalYear, year_id)
    if not selected_year:
        selected_year = next((y for y in years if y.is_current), years[0] if years else None)

    members_list: list[Member] = []
    contributions_map: dict[int, MemberContribution] = {}
    tiers: list[ContributionTier] = []
    cfg = None

    if selected_year:
        rm = await db.execute(
            select(Member)
            .where(member_liable_for_year_condition(selected_year.start_date))
            .order_by(Member.last_name, Member.first_name)
        )
        members_list = rm.scalars().all()

        # Config + tiers
        cfg = await _get_or_create_config(db, selected_year.id)
        await db.refresh(cfg, ["tiers"])
        tiers = sorted(cfg.tiers, key=lambda t: t.tier_number)

        # Contributions existantes
        rc = await db.execute(
            select(MemberContribution)
            .where(MemberContribution.fiscal_year_id == selected_year.id)
            .options(
                selectinload(MemberContribution.payments),
                selectinload(MemberContribution.quitus),
            )
        )
        for c in rc.scalars().all():
            contributions_map[c.member_id] = c

    # ── Graphique : cumul des cotisations encaissées vs obligations fixes ────
    # Montre si l'argent rentre assez vite pour couvrir les échéances connues :
    # capitation en 3 tiers (29/01, 26/04, 27/07) et Immobilier par trimestre
    # (31/03, 30/06, 30/09, 31/12) — les autres charges (banque ~5€/mois,
    # reste réparti dans l'année) ne sont volontairement pas trackées ici.
    cumul_chart = None
    if selected_year:
        py = await db.execute(
            select(Payment.payment_date, func.sum(Payment.amount))
            .join(MemberContribution, Payment.member_contribution_id == MemberContribution.id)
            .where(MemberContribution.fiscal_year_id == selected_year.id)
            .group_by(Payment.payment_date)
            .order_by(Payment.payment_date)
        )
        payments_by_date = [(d, float(amt)) for d, amt in py.all() if d]

        cap_due_r = await db.execute(
            select(func.sum(MemberContribution.capitation_amount))
            .where(MemberContribution.fiscal_year_id == selected_year.id)
        )
        total_capitation_due = float(cap_due_r.scalar_one() or 0)

        immo_r = await db.execute(
            select(func.sum(BudgetLine.amount)).where(
                BudgetLine.fiscal_year_id == selected_year.id,
                BudgetLine.direction == TransactionType.EXPENSE,
                BudgetLine.category_label == "Immobilier",
            )
        )
        total_immobilier = float(immo_r.scalar_one() or 0)

        yr = selected_year.start_date.year
        obligations_events = []
        if total_capitation_due > 0:
            obligations_events += [
                (date(yr, 1, 29), total_capitation_due / 3, "Capitation 1/3"),
                (date(yr, 4, 26), total_capitation_due / 3, "Capitation 2/3"),
                (date(yr, 7, 27), total_capitation_due / 3, "Capitation 3/3"),
            ]
        if total_immobilier > 0:
            obligations_events += [
                (date(yr, 3, 31), total_immobilier / 4, "Immobilier T1"),
                (date(yr, 6, 30), total_immobilier / 4, "Immobilier T2"),
                (date(yr, 9, 30), total_immobilier / 4, "Immobilier T3"),
                (date(yr, 12, 31), total_immobilier / 4, "Immobilier T4"),
            ]
        obligations_events.sort(key=lambda e: e[0])

        if payments_by_date or obligations_events:
            checkpoints = sorted({d for d, _ in payments_by_date} | {e[0] for e in obligations_events})
            cumul_cot, cumul_obl = [], []
            running_cot = running_obl = 0.0
            pay_map: dict = {}
            for d, amt in payments_by_date:
                pay_map[d] = pay_map.get(d, 0.0) + amt
            obl_map: dict = {}
            for d, amt, _label in obligations_events:
                obl_map[d] = obl_map.get(d, 0.0) + amt
            for cp in checkpoints:
                running_cot += pay_map.get(cp, 0.0)
                running_obl += obl_map.get(cp, 0.0)
                cumul_cot.append(round(running_cot, 2))
                cumul_obl.append(round(running_obl, 2))
            cumul_chart = {
                "labels": [cp.strftime("%d/%m/%Y") for cp in checkpoints],
                "cotisations": cumul_cot,
                "obligations": cumul_obl,
                "obligation_events": [
                    {"date": e[0].strftime("%d/%m"), "label": e[2], "amount": round(e[1], 2)}
                    for e in obligations_events
                ],
            }

    return templates.TemplateResponse(request, "pages/finance/cotisations.html", {
        "current_member": member,
        "current_user": user,
        "years": years,
        "selected_year": selected_year,
        "members_list": members_list,
        "contributions_map": contributions_map,
        "tiers": tiers,
        "cfg": cfg,
        "tier_labels": TIER_LABELS,
        "tier_coefficients": TIER_COEFFICIENTS,
        "ContributionStatus": ContributionStatus,
        "full_payment_date": _full_payment_date,
        "status_filter": status_filter,
        "method_labels": METHOD_LABELS,
        "PaymentMethod": PaymentMethod,
        "is_admin": user.is_admin,
        "can_manage": user.is_admin or can_manage_finance(member),
        "now": datetime.now(),
        "cumul_chart": cumul_chart,
    })


async def _close_appel_and_assign_defaults(
    db: AsyncSession,
    year_id: int,
    cfg: ContributionConfig,
) -> int:
    """
    Appelé quand on clôt l'appel à tranche.

    Pour chaque membre actif sans cotisation pour cette année :
      - On cherche sa cotisation de l'année précédente → on reconduit son tier_number
      - Sinon on affecte T3 par défaut
    Puis on recalcule T3 depuis le budget avec la distribution complète,
    et on resynchronise toutes les cotisations PENDING/PARTIAL.

    Retourne le nombre de membres auto-affectés.
    """
    await db.refresh(cfg, ["tiers"])

    # ── 1. Récupérer l'année courante pour trouver la précédente ────────────
    r_yr = await db.execute(select(FiscalYear).where(FiscalYear.id == year_id))
    current_year = r_yr.scalar_one_or_none()

    prev_year = None
    if current_year:
        r_prev = await db.execute(
            select(FiscalYear)
            .where(FiscalYear.start_date < current_year.start_date)
            .order_by(FiscalYear.start_date.desc())
            .limit(1)
        )
        prev_year = r_prev.scalar_one_or_none()

    # ── 2. Membres redevables de cette année (actifs, ou partis en cours
    # d'année — capitation due en année pleine) ──────────────────────────────
    liable_condition = (
        member_liable_for_year_condition(current_year.start_date)
        if current_year else Member.status == MemberStatus.ACTIVE
    )
    r_members = await db.execute(
        select(Member).where(liable_condition)
    )
    active_members = r_members.scalars().all()

    # ── 3. Cotisations existantes pour cette année ───────────────────────────
    r_existing = await db.execute(
        select(MemberContribution.member_id)
        .where(MemberContribution.fiscal_year_id == year_id)
    )
    already_assigned = {row[0] for row in r_existing.all()}

    # ── 4. Tiers de l'année précédente (par member_id → tier_number) ────────
    prev_tier_by_member: dict[int, int] = {}
    if prev_year:
        r_prev_contribs = await db.execute(
            select(MemberContribution.member_id, ContributionTier.tier_number)
            .join(ContributionTier, ContributionTier.id == MemberContribution.tier_id)
            .where(MemberContribution.fiscal_year_id == prev_year.id)
        )
        for member_id, tier_num in r_prev_contribs.all():
            prev_tier_by_member[member_id] = tier_num

    # ── 5. Map tier_number → tier object (année courante) ───────────────────
    tier_by_number = {t.tier_number: t for t in cfg.tiers}
    full_capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
    affiliés = await _affilié_ids(db)

    # ── 6. Affecter les membres sans cotisation ──────────────────────────────
    auto_assigned = 0
    legacy_my_id = await _legacy_masonic_year_id(db)
    for m in active_members:
        if m.id in already_assigned:
            continue

        # Reconduire l'année précédente, sinon T3 par défaut
        tier_num = prev_tier_by_member.get(m.id, 3)
        tier = tier_by_number.get(tier_num) or tier_by_number.get(3)
        if not tier:
            continue  # pas de tiers configurés — ne devrait pas arriver

        note_parts = []
        if m.id in prev_tier_by_member:
            note_parts.append(
                f"Tranche reconduite automatiquement depuis l'année précédente "
                f"({prev_year.label if prev_year else '?'}) — T{tier_num}"
            )
        else:
            note_parts.append(
                "Tranche T3 affectée par défaut (aucune réponse à l'appel, "
                "pas de cotisation l'année précédente)"
            )

        cap = 0.0 if m.id in affiliés else full_capitation
        new_contrib = MemberContribution(
            member_id=m.id,
            fiscal_year_id=year_id,
            masonic_year_id=legacy_my_id,
            tier_id=tier.id,
            base_amount=float(tier.amount),
            capitation_amount=cap,
            total_amount=float(tier.amount) + cap,
            status=ContributionStatus.PENDING,
            notes="\n".join(note_parts),
        )
        db.add(new_contrib)
        auto_assigned += 1

    await db.flush()

    # ── 7. Recalculer T3 avec la distribution COMPLÈTE ──────────────────────
    new_t3 = await _compute_t3_from_budget(db, year_id, cfg)
    cfg.reference_amount = new_t3
    _recompute_tiers(cfg)
    await db.flush()
    await db.refresh(cfg, ["tiers"])

    # ── 8. Resynchroniser toutes les cotisations PENDING / PARTIAL ───────────
    tier_by_id = {t.id: t for t in cfg.tiers}
    new_full_cap = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)

    r_open = await db.execute(
        select(MemberContribution).where(
            MemberContribution.fiscal_year_id == year_id,
            MemberContribution.status.in_([ContributionStatus.PENDING, ContributionStatus.PARTIAL]),
        )
    )
    for contrib in r_open.scalars().all():
        tier = tier_by_id.get(contrib.tier_id)
        if tier:
            cap = 0.0 if contrib.member_id in affiliés else new_full_cap
            contrib.base_amount = float(tier.amount)
            contrib.capitation_amount = cap
            contrib.total_amount = float(tier.amount) + cap

    return auto_assigned


@router.post("/cotisations/toggle-appel")
async def toggle_appel(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    confirm: Annotated[str, Form()] = "",
):
    """Ouvre ou ferme la fenêtre d'appel à tranche pour l'année donnée.

    À la fermeture : pose la timestamp + affecte automatiquement les membres
    sans réponse (tranche de l'année précédente ou T3), recalcule T3 sur la
    distribution complète, et resynchronise toutes les cotisations ouvertes.

    Si l'appel a déjà été clos (closed_at non NULL) et qu'on tente de le
    rouvrir/modifier : double confirmation requise (`confirm=YES`) et seul
    un admin peut le faire.
    """
    user, member = ctx
    cfg = await _get_or_create_config(db, year_id)
    was_open = bool(cfg.tier_selection_open)
    already_closed = cfg.tier_selection_closed_at is not None

    # Modification post-clôture : admin only + double confirm
    if already_closed and not was_open:
        if not user.is_admin:
            raise HTTPException(403, "Modification d'un appel clos réservée à l'administrateur")
        if confirm != "YES":
            raise HTTPException(400, "Confirmation requise (paramètre confirm=YES)")
        # Réouverture : on efface la timestamp de clôture
        cfg.tier_selection_closed_at = None

    cfg.tier_selection_open = not was_open

    if was_open:
        # Clôture → poser timestamp + affecter non-répondants + finaliser T3
        cfg.tier_selection_closed_at = datetime.utcnow()
        await _close_appel_and_assign_defaults(db, year_id, cfg)

    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_APPEL_TOGGLE",
        target_type="contribution_config", target_id=cfg.id,
        target_label=f"Année {year_id}",
        details="Clôture de l'appel à tranche" if was_open else "Ouverture/réouverture de l'appel à tranche",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/budget?year_id={year_id}", status_code=303)


@router.post("/cotisations/resync")
async def resync_contributions(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
):
    """Resynchronise les montants des cotisations ouvertes sur le barème actuel.
    Seules les cotisations PENDING et PARTIAL sont mises à jour.
    Les cotisations PAID et EXEMPT ne sont pas touchées.
    """
    _, member = ctx
    cfg = await _get_or_create_config(db, year_id)
    await db.refresh(cfg, ["tiers"])

    tier_by_id = {t.id: t for t in cfg.tiers}
    full_capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
    affiliés = await _affilié_ids(db)

    open_r = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments))
        .where(
            MemberContribution.fiscal_year_id == year_id,
            MemberContribution.status.in_([ContributionStatus.PENDING, ContributionStatus.PARTIAL]),
        )
    )
    updated = 0
    for contrib in open_r.scalars().all():
        tier = tier_by_id.get(contrib.tier_id)
        if tier:
            cap = 0.0 if contrib.member_id in affiliés else full_capitation
            contrib.base_amount = float(tier.amount)
            contrib.capitation_amount = cap
            contrib.total_amount = float(tier.amount) + cap
            updated += 1

            # Le nouveau montant peut désormais être atteint (ou plus atteint)
            # par les paiements déjà enregistrés — réévalue le statut, sinon
            # une cotisation déjà intégralement payée reste coincée en
            # "Partiel" après un recalcul du barème.
            total_paid = sum(float(p.amount) for p in contrib.payments)
            if total_paid <= 0:
                contrib.status = ContributionStatus.PENDING
            elif total_paid >= float(contrib.total_amount) - 0.005:
                contrib.status = ContributionStatus.PAID
            else:
                contrib.status = ContributionStatus.PARTIAL

    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_COTIS_RESYNC",
        target_type="contribution_config", target_id=cfg.id,
        target_label=f"Année {year_id}",
        details=f"{updated} cotisation(s) recalculée(s) sur le barème actuel",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/cotisations?year_id={year_id}", status_code=303)


@router.post("/cotisations/assign")
async def assign_contribution(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    member_id: Annotated[int, Form()],
    tier_number: Annotated[int, Form()],
    due_date: Annotated[Optional[str], Form()] = None,
    notes: Annotated[str, Form()] = "",
):
    _, actor_member = ctx
    cfg = await _get_or_create_config(db, year_id)
    await db.refresh(cfg, ["tiers"])

    tier = next((t for t in cfg.tiers if t.tier_number == tier_number), None)
    if not tier:
        raise HTTPException(400, "Tranche invalide")

    full_capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
    member_obj = await db.get(Member, member_id)
    cap = 0.0 if (member_obj and member_obj.membership_type == MembershipType.AFFILIATION) else full_capitation
    base = float(tier.amount)
    total = base + cap

    # Upsert
    r = await db.execute(
        select(MemberContribution).where(
            and_(MemberContribution.member_id == member_id,
                 MemberContribution.fiscal_year_id == year_id)
        )
    )
    contrib = r.scalar_one_or_none()
    if contrib:
        contrib.tier_id = tier.id
        contrib.base_amount = base
        contrib.capitation_amount = cap
        contrib.total_amount = total
        if notes.strip():
            contrib.notes = notes.strip()
    else:
        contrib = MemberContribution(
            member_id=member_id,
            fiscal_year_id=year_id,
            masonic_year_id=await _legacy_masonic_year_id(db),
            tier_id=tier.id,
            base_amount=base,
            capitation_amount=cap,
            total_amount=total,
            due_date=date.fromisoformat(due_date) if due_date else None,
            status=ContributionStatus.PENDING,
            notes=notes.strip() or None,
        )
        db.add(contrib)
        await db.flush()

    member_label = f"{member_obj.last_name} {member_obj.first_name}" if member_obj else f"Membre #{member_id}"
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_COTIS_ASSIGN",
        target_type="member_contribution", target_id=contrib.id,
        target_label=member_label,
        details=f"Tranche T{tier_number} ({total:.2f}€)",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/cotisations?year_id={year_id}", status_code=303)


@router.post("/cotisations/assign-all")
async def assign_all_t3(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
):
    """Assigne T3 à tous les membres redevables sans cotisation pour cette année."""
    _, actor_member = ctx
    cfg = await _get_or_create_config(db, year_id)
    await db.refresh(cfg, ["tiers"])

    tier3 = next((t for t in cfg.tiers if t.tier_number == 3), None)
    if not tier3:
        raise HTTPException(400)

    fy = await db.get(FiscalYear, year_id)
    liable_condition = member_liable_for_year_condition(fy.start_date) if fy else Member.status == MemberStatus.ACTIVE
    rm = await db.execute(
        select(Member).where(liable_condition)
    )
    all_active = rm.scalars().all()

    rc = await db.execute(
        select(MemberContribution.member_id)
        .where(MemberContribution.fiscal_year_id == year_id)
    )
    already = {row[0] for row in rc.all()}

    capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
    base = float(tier3.amount)
    total = base + capitation
    legacy_my_id = await _legacy_masonic_year_id(db)

    created = 0
    for m in all_active:
        if m.id not in already:
            db.add(MemberContribution(
                member_id=m.id,
                fiscal_year_id=year_id,
                masonic_year_id=legacy_my_id,
                tier_id=tier3.id,
                base_amount=base,
                capitation_amount=capitation,
                total_amount=total,
                status=ContributionStatus.PENDING,
            ))
            created += 1
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_COTIS_ASSIGN_ALL",
        target_type="contribution_config", target_id=cfg.id,
        target_label=f"Année {year_id}",
        details=f"{created} membre(s) assigné(s) en T3",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/cotisations?year_id={year_id}", status_code=303)


@router.post("/cotisations/{contribution_id}/pay")
async def record_payment(
    request: Request,
    contribution_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    amount: Annotated[float, Form()],
    method: Annotated[str, Form()],
    payment_date: Annotated[str, Form()],
    reference: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
):
    contrib = await db.get(MemberContribution, contribution_id,
                           options=[selectinload(MemberContribution.payments)])
    if not contrib:
        raise HTTPException(404)

    _, member = ctx
    db.add(Payment(
        member_contribution_id=contribution_id,
        amount=amount,
        payment_date=date.fromisoformat(payment_date),
        method=PaymentMethod(method),
        reference=reference.strip() or None,
        notes=notes.strip() or None,
        recorded_by_id=member.id,
    ))

    # Recalculer le statut
    total_paid = sum(float(p.amount) for p in contrib.payments) + amount
    if total_paid >= float(contrib.total_amount) - 0.005:
        contrib.status = ContributionStatus.PAID
    elif total_paid > 0:
        contrib.status = ContributionStatus.PARTIAL

    target_member = await db.get(Member, contrib.member_id)
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Membre #{contrib.member_id}"
    await log_audit(
        db, actor_id=member.id if member else None,
        action="FINANCE_COTIS_PAY",
        target_type="member_contribution", target_id=contrib.id,
        target_label=member_label,
        details=f"Paiement de {amount:.2f}€ ({method})" + (f" — réf. {reference.strip()}" if reference.strip() else ""),
        request=request,
    )
    await db.commit()
    return RedirectResponse(
        url=f"/finance/cotisations?year_id={contrib.fiscal_year_id}", status_code=303
    )


@router.post("/cotisations/{contribution_id}/exempt")
async def set_exempt(
    request: Request,
    contribution_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    notes: Annotated[str, Form()] = "",
):
    _, actor_member = ctx
    contrib = await db.get(MemberContribution, contribution_id)
    if not contrib:
        raise HTTPException(404)
    contrib.status = ContributionStatus.EXEMPT
    if notes.strip():
        contrib.notes = notes.strip()
    target_member = await db.get(Member, contrib.member_id)
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Membre #{contrib.member_id}"
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_COTIS_EXEMPT",
        target_type="member_contribution", target_id=contrib.id,
        target_label=member_label,
        request=request,
    )
    await db.commit()
    return RedirectResponse(
        url=f"/finance/cotisations?year_id={contrib.fiscal_year_id}", status_code=303
    )


@router.post("/cotisations/{contribution_id}/delete")
async def delete_contribution(
    request: Request,
    contribution_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    _, actor_member = ctx
    r = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments), selectinload(MemberContribution.quitus))
        .where(MemberContribution.id == contribution_id)
    )
    contrib = r.scalar_one_or_none()
    if not contrib:
        raise HTTPException(404)
    year_id = contrib.fiscal_year_id
    n_payments = len(contrib.payments)
    had_quitus = bool(contrib.quitus)
    target_member = await db.get(Member, contrib.member_id)
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Membre #{contrib.member_id}"

    # Supprimer quitus, paiements, puis cotisation
    if contrib.quitus:
        await db.delete(contrib.quitus)
    for p in contrib.payments:
        await db.delete(p)
    await db.flush()
    await db.delete(contrib)
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_COTIS_DELETE",
        target_type="member_contribution", target_id=contribution_id,
        target_label=member_label,
        details=f"{n_payments} paiement(s)" + (" + quitus" if had_quitus else "") + " supprimés avec la cotisation",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/cotisations?year_id={year_id}", status_code=303)


@router.post("/cotisations/{contribution_id}/quitus")
async def issue_quitus(
    request: Request,
    contribution_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    valid_until: Annotated[Optional[str], Form()] = None,
    notes: Annotated[str, Form()] = "",
    date_source: Annotated[str, Form()] = "today",
):
    """Émet un quitus pour une cotisation soldée ou exemptée — ou, si un
    quitus existe déjà, corrige sa date affichée (ex: émis d'abord à la date
    de paiement, le trésorier veut ensuite la basculer à la date du jour, ou
    inversement) : seule la date change, jamais le signataire ni les notes
    d'origine.

    date_source choisit la date affichée comme date d'émission sur le PDF :
    "today" (date du jour, par défaut) ou "payment" (date du dernier
    paiement enregistré — cf. _full_payment_date)."""
    _, member = ctx
    contrib = await db.get(
        MemberContribution, contribution_id,
        options=[selectinload(MemberContribution.quitus), selectinload(MemberContribution.payments)],
    )
    if not contrib:
        raise HTTPException(404)
    if contrib.status not in (ContributionStatus.PAID, ContributionStatus.EXEMPT):
        raise HTTPException(400, "Quitus réservé aux cotisations soldées ou exemptées")

    issued_at = datetime.now()
    if date_source == "payment":
        fpd = _full_payment_date(contrib)
        if fpd:
            issued_at = datetime.combine(fpd, datetime.now().time())

    target_member = await db.get(Member, contrib.member_id)
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Membre #{contrib.member_id}"

    if contrib.quitus:
        old_date = contrib.quitus.issued_at
        contrib.quitus.issued_at = issued_at
        await log_audit(
            db, actor_id=member.id if member else None,
            action="FINANCE_QUITUS_DATE_EDIT",
            target_type="member_contribution", target_id=contrib.id,
            target_label=member_label,
            details=f"{old_date.strftime('%d/%m/%Y') if old_date else '?'} → {issued_at.strftime('%d/%m/%Y')}",
            request=request,
        )
    else:
        db.add(Quitus(
            member_id=contrib.member_id,
            fiscal_year_id=contrib.fiscal_year_id,
            masonic_year_id=await _legacy_masonic_year_id(db),
            contribution_id=contribution_id,
            issued_by_id=member.id,
            issued_at=issued_at,
            valid_until=date.fromisoformat(valid_until) if valid_until else None,
            notes=notes.strip() or None,
        ))
        await log_audit(
            db, actor_id=member.id if member else None,
            action="FINANCE_QUITUS_ISSUE",
            target_type="member_contribution", target_id=contrib.id,
            target_label=member_label,
            request=request,
        )
    await db.commit()
    return RedirectResponse(
        url=f"/finance/cotisations?year_id={contrib.fiscal_year_id}", status_code=303
    )


@router.get("/cotisations/{contribution_id}/quitus/pdf")
async def download_quitus_pdf(
    contribution_id: int,
    ctx: Annotated[object, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Télécharge l'attestation PDF du quitus (le membre concerné, le VM/Trésorier ou l'admin)."""
    user, current_member = ctx
    contrib = await db.get(MemberContribution, contribution_id,
                           options=[selectinload(MemberContribution.quitus)])
    if not contrib or not contrib.quitus:
        raise HTTPException(404, "Quitus non émis pour cette cotisation")

    if not (user.is_admin or can_manage_finance(current_member) or current_member.id == contrib.member_id):
        raise HTTPException(403, "Accès réservé au membre concerné, au VM, au Trésorier ou à l'administrateur")

    from app.models.lodge import LodgeSettings
    from app.services.quitus_pdf import build_quitus_pdf

    target = await db.get(Member, contrib.member_id)
    # Année civile (FiscalYear) : masonic_year_id n'est qu'un champ hérité, non
    # fiable depuis la bascule de la comptabilité vers l'année civile.
    year = await db.get(FiscalYear, contrib.fiscal_year_id)
    issuer = await db.get(Member, contrib.quitus.issued_by_id) if contrib.quitus.issued_by_id else None
    if not issuer or not (issuer.first_name or issuer.last_name):
        # Repli : le titulaire actuel de la fonction Trésorier (ou VM) — le
        # quitus certifie une fonction, pas forcément le compte qui a cliqué
        # (ex. un compte technique sans fiche membre complète). Sans ce repli,
        # le signataire s'affichait sans nom et dans le genre masculin par
        # défaut, quel que soit le genre réel du trésorier.
        from app.models.identity import LodgeFunction as _LodgeFunction
        for _fn in (_LodgeFunction.TRESORIER, _LodgeFunction.VM):
            r_office = await db.execute(
                select(Member).where(Member.lodge_function == _fn, Member.status == MemberStatus.ACTIVE).limit(1)
            )
            found = r_office.scalar_one_or_none()
            if found:
                issuer = found
                break
    lodge_r = await db.execute(select(LodgeSettings).limit(1))
    lodge = lodge_r.scalar_one_or_none()

    pdf_bytes = build_quitus_pdf(target, contrib, year, contrib.quitus, lodge, issuer)
    filename = f"quitus_{target.last_name}_{year.label}.pdf".replace(" ", "_")
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ══════════════════════════════════════════════════════════════════════════════
# SÉLECTION DE TRANCHE PAR LE MEMBRE
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/membres/{member_id}", response_class=HTMLResponse)
async def membre_finance_detail(
    member_id: int,
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(404)

    # Toutes les années civiles
    r_years = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r_years.scalars().all()

    # Toutes les contributions du membre
    rc = await db.execute(
        select(MemberContribution)
        .where(MemberContribution.member_id == member_id)
        .options(
            selectinload(MemberContribution.payments),
            selectinload(MemberContribution.quitus),
        )
        .order_by(MemberContribution.fiscal_year_id.desc())
    )
    contributions = rc.scalars().all()

    # Index années et tiers
    year_map = {y.id: y for y in years}
    all_tiers_r = await db.execute(select(ContributionTier))
    tier_map = {t.id: t for t in all_tiers_r.scalars().all()}

    # Configs par année (pour détail capitation)
    all_cfg_r = await db.execute(select(ContributionConfig))
    cfg_map = {c.fiscal_year_id: c for c in all_cfg_r.scalars().all()}

    return templates.TemplateResponse(request, "pages/finance/membre_detail.html", {
        "current_member": current_member,
        "current_user": user,
        "target": target,
        "contributions": contributions,
        "year_map": year_map,
        "tier_map": tier_map,
        "cfg_map": cfg_map,
        "method_labels": METHOD_LABELS,
        "PaymentMethod": PaymentMethod,
        "ContributionStatus": ContributionStatus,
        "is_admin": user.is_admin,
        "now": datetime.now(),
    })


@router.get("/cotisations/choisir", response_class=HTMLResponse)
async def choisir_tranche_form(
    request: Request,
    ctx: Annotated[object, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, member = ctx
    year = await _get_current_year(db)
    if not year:
        return RedirectResponse(url="/finance/", status_code=302)

    cfg = await _get_or_create_config(db, year.id)
    await db.refresh(cfg, ["tiers"])
    tiers = sorted(cfg.tiers, key=lambda t: t.tier_number)

    # Cotisation actuelle
    cr = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments))
        .where(
            MemberContribution.member_id == member.id,
            MemberContribution.fiscal_year_id == year.id,
        )
    )
    my_contrib = cr.scalar_one_or_none()
    my_tier = None
    if my_contrib:
        my_tier = next((t for t in tiers if t.id == my_contrib.tier_id), None)

    capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)

    # Soldes impayés toutes années confondues (y compris années passées, hors
    # année courante déjà affichée ci-dessus) — pour qu'un membre en retard sur
    # une année antérieure le voie, même si l'année courante n'a rien à payer.
    r_all = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments))
        .where(
            MemberContribution.member_id == member.id,
            MemberContribution.fiscal_year_id != year.id,
        )
    )
    other_contribs = r_all.scalars().all()
    r_all_years = await db.execute(select(FiscalYear))
    years_map = {y.id: y for y in r_all_years.scalars().all()}
    unpaid_balances = []
    for c in other_contribs:
        if c.status in (ContributionStatus.PAID, ContributionStatus.EXEMPT):
            continue
        if c.amount_remaining <= 0.005:
            continue
        y = years_map.get(c.fiscal_year_id)
        unpaid_balances.append({
            "year": y,
            "contrib": c,
            "remaining": float(c.amount_remaining),
        })
    unpaid_balances.sort(key=lambda x: x["year"].start_date if x["year"] else date.min)

    return templates.TemplateResponse(request, "pages/finance/choisir_tranche.html", {
        "current_member": member,
        "current_user": user,
        "year": year,
        "cfg": cfg,
        "tiers": tiers,
        "my_contrib": my_contrib,
        "my_tier": my_tier,
        "capitation": capitation,
        "tier_labels": TIER_LABELS,
        "appel_open": bool(cfg.tier_selection_open),
        "unpaid_balances": unpaid_balances,
    })


@router.post("/cotisations/choisir")
async def choisir_tranche_save(
    request: Request,
    ctx: Annotated[object, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    tier_number: Annotated[int, Form()],
):
    user, member = ctx
    year = await _get_current_year(db)
    if not year:
        raise HTTPException(400, "Aucune année en cours")

    cfg = await _get_or_create_config(db, year.id)
    await db.refresh(cfg, ["tiers"])

    tier = next((t for t in cfg.tiers if t.tier_number == tier_number), None)
    if not tier:
        raise HTTPException(400, "Tranche invalide")

    # Vérifier si une contribution existe déjà et n'est pas encore payée
    cr = await db.execute(
        select(MemberContribution).where(
            MemberContribution.member_id == member.id,
            MemberContribution.fiscal_year_id == year.id,
        )
    )
    existing = cr.scalar_one_or_none()

    capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
    base = float(tier.amount)
    total = base + capitation

    # Vérifier que l'appel est ouvert
    if not bool(cfg.tier_selection_open):
        return RedirectResponse(url="/finance/cotisations/choisir", status_code=302)

    if existing:
        # La tranche est figée dès qu'elle a été choisie — seul l'admin peut modifier via /cotisations/assign
        return RedirectResponse(url="/finance/cotisations/choisir", status_code=302)
    else:
        db.add(MemberContribution(
            member_id=member.id,
            fiscal_year_id=year.id,
            masonic_year_id=await _legacy_masonic_year_id(db),
            tier_id=tier.id,
            base_amount=base,
            capitation_amount=capitation,
            total_amount=total,
            status=ContributionStatus.PENDING,
        ))

    await db.commit()
    return RedirectResponse(url="/finance/cotisations/choisir", status_code=303)


# ══════════════════════════════════════════════════════════════════════════════
# MOUVEMENTS COMPTABLES (TRANSACTIONS)
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/transactions", response_class=HTMLResponse)
async def transactions_view(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    txn_type: Optional[str] = None,
):
    user, member = ctx
    r = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r.scalars().all()

    selected_year = None
    if year_id:
        selected_year = await db.get(FiscalYear, year_id)
    if not selected_year:
        selected_year = next((y for y in years if y.is_current), years[0] if years else None)

    transactions = []
    categories = []
    budget_status_by_cat_id = {}
    total_income = Decimal("0")
    total_expense = Decimal("0")
    debit_credit_chart = None

    if selected_year:
        # ── Auto-synchronisation : catégories budget → BudgetCategory ───────
        # Les category_label des lignes budgétaires deviennent automatiquement
        # des catégories de dépenses disponibles dans les mouvements.
        bl_r = await db.execute(
            select(BudgetLine.category_label)
            .where(
                BudgetLine.fiscal_year_id == selected_year.id,
                BudgetLine.category_label.is_not(None),
            )
            .distinct()
        )
        budget_cat_labels = {row[0] for row in bl_r.all()}

        # Catégories existantes
        existing_r = await db.execute(
            select(BudgetCategory).where(BudgetCategory.fiscal_year_id == selected_year.id)
        )
        existing_cats = existing_r.scalars().all()
        existing_names = {c.name for c in existing_cats}

        # Créer les manquantes (type EXPENSE par défaut pour le budget = charges)
        if budget_cat_labels - existing_names:
            legacy_my_id = await _legacy_masonic_year_id(db)
        for label in sorted(budget_cat_labels):
            if label not in existing_names:
                db.add(BudgetCategory(
                    fiscal_year_id=selected_year.id,
                    masonic_year_id=legacy_my_id,
                    name=label,
                    type=TransactionType.EXPENSE,
                    planned_amount=0,
                ))
        if budget_cat_labels - existing_names:
            await db.flush()

        # Recharger les catégories après sync
        rc = await db.execute(
            select(BudgetCategory)
            .where(BudgetCategory.fiscal_year_id == selected_year.id)
            .order_by(BudgetCategory.type, BudgetCategory.name)
        )
        categories = rc.scalars().all()

        # ── Rattachement suggéré à une ligne budgétée ────────────────────────
        # Pour chaque catégorie de dépense qui correspond à une ligne du budget
        # (par le libellé de catégorie), calcule prévu / déjà engagé / reste —
        # affiché au moment de la saisie pour que le trésorier rattache
        # naturellement sa dépense à la bonne ligne déjà votée.
        rb_prevu = await db.execute(
            select(BudgetLine.category_label, func.sum(BudgetLine.amount))
            .where(
                BudgetLine.fiscal_year_id == selected_year.id,
                BudgetLine.direction == TransactionType.EXPENSE,
                BudgetLine.category_label.is_not(None),
            )
            .group_by(BudgetLine.category_label)
        )
        budget_prevu_by_cat_name = {row[0]: float(row[1]) for row in rb_prevu.all()}

        realise_by_cat_name: dict[str, float] = {}
        if budget_prevu_by_cat_name:
            re_realise = await db.execute(
                select(BudgetCategory.name, func.sum(Transaction.amount))
                .join(Transaction, Transaction.category_id == BudgetCategory.id)
                .where(
                    Transaction.fiscal_year_id == selected_year.id,
                    Transaction.type == TransactionType.EXPENSE,
                )
                .group_by(BudgetCategory.name)
            )
            realise_by_cat_name = {row[0]: float(row[1]) for row in re_realise.all()}

        budget_status_by_cat_id = {}
        for cat in categories:
            if cat.type == TransactionType.EXPENSE and cat.name in budget_prevu_by_cat_name:
                prevu = budget_prevu_by_cat_name[cat.name]
                realise = realise_by_cat_name.get(cat.name, 0.0)
                budget_status_by_cat_id[cat.id] = {
                    "prevu": prevu, "realise": realise, "reste": prevu - realise,
                }

        # Transactions (filtrées si nécessaire)
        q = (
            select(Transaction)
            .options(selectinload(Transaction.category))
            .where(Transaction.fiscal_year_id == selected_year.id)
        )
        if txn_type in ("INCOME", "EXPENSE"):
            q = q.where(Transaction.type == TransactionType(txn_type))
        q = q.order_by(Transaction.date.desc(), Transaction.id.desc())

        rt = await db.execute(q)
        transactions = rt.scalars().all()

        rows = [
            SimpleNamespace(
                id=t.id, date=t.date, label=t.label, amount=t.amount, type=t.type,
                category=t.category, category_id=t.category_id,
                attachment_url=t.attachment_url, synthetic=False,
            )
            for t in transactions
        ]

        # Cotisations réellement encaissées, agrégées par mois (date du
        # virement) — ce ne sont pas des Mouvements à proprement parler
        # (elles vivent dans Cotisations/Paiements), mais les laisser hors de
        # cette page donnait un solde artificiellement déficitaire dès qu'un
        # virement de capitation était saisi en dépense. Montant brut (part
        # loge + capitation), pour refléter l'argent réellement encaissé en
        # banque — cohérent avec les dépenses de capitation, elles aussi
        # affichées en entier ci-dessous.
        if txn_type != "EXPENSE":
            MOIS_FR = ["", "janvier", "février", "mars", "avril", "mai", "juin",
                       "juillet", "août", "septembre", "octobre", "novembre", "décembre"]
            pay_q = (
                select(
                    func.strftime("%Y-%m", Payment.payment_date).label("ym"),
                    func.sum(Payment.amount).label("total"),
                )
                .join(MemberContribution, Payment.member_contribution_id == MemberContribution.id)
                .where(MemberContribution.fiscal_year_id == selected_year.id)
                .group_by("ym")
            )
            pay_rows = (await db.execute(pay_q)).all()
            cat_cotis = SimpleNamespace(name="Cotisations membres")
            for ym, total in pay_rows:
                if not ym or not total:
                    continue
                y_i, m_i = (int(x) for x in ym.split("-"))
                rows.append(SimpleNamespace(
                    id=None, date=date(y_i, m_i, 1),
                    label=f"Cotisations encaissées — {MOIS_FR[m_i]} {y_i}",
                    amount=total, type=TransactionType.INCOME,
                    category=cat_cotis, category_id=None,
                    attachment_url=None, synthetic=True,
                ))

        rows.sort(key=lambda r: (r.date, r.id or 0), reverse=True)

        for r in rows:
            amt = Decimal(str(r.amount))
            if r.type == TransactionType.INCOME:
                total_income += amt
            else:
                total_expense += amt

        # ── Graphique débit/crédit par mois ───────────────────────────────────
        MOIS_FR_SHORT = ["", "janv.", "févr.", "mars", "avr.", "mai", "juin",
                          "juil.", "août", "sept.", "oct.", "nov.", "déc."]
        month_keys = []
        y0, m0 = selected_year.start_date.year, selected_year.start_date.month
        for i in range(12):
            total_m = y0 * 12 + (m0 - 1) + i
            month_keys.append((total_m // 12, total_m % 12 + 1))
        credit_by_month = {k: Decimal("0") for k in month_keys}
        debit_by_month = {k: Decimal("0") for k in month_keys}
        for r in rows:
            key = (r.date.year, r.date.month)
            if key not in credit_by_month:
                continue
            if r.type == TransactionType.INCOME:
                credit_by_month[key] += Decimal(str(r.amount))
            else:
                debit_by_month[key] += Decimal(str(r.amount))
        debit_credit_chart = {
            "labels": [f"{MOIS_FR_SHORT[m]} {y}" for y, m in month_keys],
            "credit": [float(credit_by_month[k]) for k in month_keys],
            "debit": [float(debit_by_month[k]) for k in month_keys],
        }

    return templates.TemplateResponse(request, "pages/finance/transactions.html", {
        "current_member": member,
        "current_user": user,
        "years": years,
        "selected_year": selected_year,
        "transactions": rows,
        "categories": categories,
        "budget_status_by_cat_id": budget_status_by_cat_id,
        "total_income": total_income,
        "total_expense": total_expense,
        "solde": total_income - total_expense,
        "debit_credit_chart": debit_credit_chart,
        "TransactionType": TransactionType,
        "filter_type": txn_type,
        "is_admin": user.is_admin,
        "can_manage": user.is_admin or can_manage_finance(member),
        "today": date.today(),
    })


@router.post("/categories/{category_id}/rename")
async def rename_category(
    request: Request,
    category_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    name: Annotated[str, Form()],
    year_id: Annotated[int, Form()],
):
    """Corrige le libellé d'une catégorie (ex. faute de frappe) — s'applique
    automatiquement à tous les Mouvements déjà saisis avec cette catégorie,
    puisqu'ils la référencent par id et non par copie du nom."""
    _, rec_member = ctx
    cat = await db.get(BudgetCategory, category_id)
    if not cat:
        raise HTTPException(404)
    new_name = name.strip()
    if not new_name:
        raise HTTPException(400, "Le nom de la catégorie ne peut pas être vide")

    dup_r = await db.execute(
        select(BudgetCategory).where(
            BudgetCategory.fiscal_year_id == cat.fiscal_year_id,
            BudgetCategory.type == cat.type,
            func.lower(BudgetCategory.name) == new_name.lower(),
            BudgetCategory.id != cat.id,
        )
    )
    dup_cat = dup_r.scalar_one_or_none()
    old_name = cat.name

    if dup_cat:
        # Doublon déjà existant avec ce nom (même type) : fusion plutôt que
        # rejet — on bascule tous les Mouvements de l'ancienne catégorie vers
        # celle-ci, puis on supprime le doublon désormais vide.
        await db.execute(
            update(Transaction).where(Transaction.category_id == cat.id).values(category_id=dup_cat.id)
        )
        await db.delete(cat)
        await log_audit(
            db, actor_id=rec_member.id if rec_member else None,
            action="FINANCE_CATEGORY_MERGE",
            target_type="budget_category", target_id=dup_cat.id, target_label=dup_cat.name,
            details=f"« {old_name} » fusionnée dans « {dup_cat.name} » (doublon)",
            request=request,
        )
    else:
        cat.name = new_name
        await log_audit(
            db, actor_id=rec_member.id if rec_member else None,
            action="FINANCE_CATEGORY_RENAME",
            target_type="budget_category", target_id=cat.id, target_label=new_name,
            details=f"« {old_name} » → « {new_name} »",
            request=request,
        )

    await db.commit()
    return RedirectResponse(url=f"/finance/transactions?year_id={year_id}", status_code=303)


@router.post("/transactions/add")
async def add_transaction(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Annotated[int, Form()],
    txn_date: Annotated[str, Form()],
    label: Annotated[str, Form()],
    amount: Annotated[float, Form()],
    txn_type: Annotated[str, Form()],
    category_id: Annotated[Optional[int], Form()] = None,
    new_category: Annotated[str, Form()] = "",
    document: Optional[UploadFile] = File(None),
):
    _, rec_member = ctx
    legacy_my_id = await _legacy_masonic_year_id(db)

    # Créer la catégorie à la volée si l'utilisateur en saisit une nouvelle
    cat_id = category_id or None
    if not cat_id and new_category.strip():
        cat = BudgetCategory(
            fiscal_year_id=year_id,
            masonic_year_id=legacy_my_id,
            name=new_category.strip(),
            type=TransactionType(txn_type),
            planned_amount=0,
        )
        db.add(cat)
        await db.flush()
        cat_id = cat.id

    txn = Transaction(
        fiscal_year_id=year_id,
        masonic_year_id=legacy_my_id,
        date=date.fromisoformat(txn_date),
        label=label.strip(),
        amount=amount,
        type=TransactionType(txn_type),
        category_id=cat_id,
        created_by_id=rec_member.id,
    )
    db.add(txn)
    await db.flush()  # Pour obtenir l'id avant de sauvegarder le fichier

    # Sauvegarder le justificatif si fourni
    if document and document.filename:
        allowed = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
        if document.content_type in allowed:
            ext = os.path.splitext(document.filename)[1] or ".pdf"
            filename = f"{uuid.uuid4().hex}{ext}"
            filepath = os.path.join(UPLOAD_DIR, filename)
            with open(filepath, "wb") as f:
                shutil.copyfileobj(document.file, f)
            txn.attachment_url = f"/static/uploads/transactions/{filename}"

    sign = "+" if txn.type == TransactionType.INCOME else "-"
    await log_audit(
        db, actor_id=rec_member.id, action="FINANCE_TXN_ADD",
        target_type="transaction", target_id=txn.id, target_label=txn.label,
        details=f"{sign}{float(amount):.2f}€ — {txn_type}" + (f" — pièce jointe" if txn.attachment_url else ""),
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/transactions?year_id={year_id}", status_code=303)


@router.post("/transactions/{txn_id}/edit")
async def edit_transaction(
    request: Request,
    txn_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    txn_date: Annotated[str, Form()],
    label: Annotated[str, Form()],
    amount: Annotated[float, Form()],
    txn_type: Annotated[str, Form()],
    category_id: Annotated[Optional[int], Form()] = None,
    new_category: Annotated[str, Form()] = "",
):
    _, rec_member = ctx
    txn = await db.get(Transaction, txn_id)
    if not txn:
        raise HTTPException(404)

    before = f"{'+' if txn.type == TransactionType.INCOME else '-'}{float(txn.amount):.2f}€ « {txn.label} » le {txn.date.strftime('%d/%m/%Y')}"

    if new_category.strip():
        # Le champ "nouvelle catégorie" saisi par l'utilisateur prime toujours
        # sur category_id : le <select> caché par x-show garde la valeur de
        # l'ancienne catégorie et reste soumis avec le formulaire, donc se fier
        # à category_id ici ignorerait silencieusement la nouvelle saisie.
        cat = BudgetCategory(
            fiscal_year_id=txn.fiscal_year_id,
            masonic_year_id=await _legacy_masonic_year_id(db),
            name=new_category.strip(),
            type=TransactionType(txn_type),
            planned_amount=0,
        )
        db.add(cat)
        await db.flush()
        cat_id = cat.id
    else:
        cat_id = category_id or None

    txn.date = date.fromisoformat(txn_date)
    txn.label = label.strip()
    txn.amount = amount
    txn.type = TransactionType(txn_type)
    txn.category_id = cat_id

    sign = "+" if txn.type == TransactionType.INCOME else "-"
    await log_audit(
        db, actor_id=rec_member.id if rec_member else None,
        action="FINANCE_TXN_EDIT",
        target_type="transaction", target_id=txn.id, target_label=txn.label,
        details=f"Avant : {before} — Après : {sign}{float(amount):.2f}€ « {txn.label} » le {txn.date.strftime('%d/%m/%Y')}",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/transactions?year_id={txn.fiscal_year_id}", status_code=303)


@router.post("/transactions/{txn_id}/delete")
async def delete_transaction(
    request: Request,
    txn_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    _, rec_member = ctx
    txn = await db.get(Transaction, txn_id)
    if not txn:
        raise HTTPException(404)
    year_id = txn.fiscal_year_id
    sign = "+" if txn.type == TransactionType.INCOME else "-"
    label = txn.label
    amount = float(txn.amount)
    # Supprimer le fichier joint si présent
    if txn.attachment_url:
        filepath = txn.attachment_url.lstrip("/")
        if os.path.exists(filepath):
            os.remove(filepath)
    await db.delete(txn)
    await log_audit(
        db, actor_id=rec_member.id, action="FINANCE_TXN_DELETE",
        target_type="transaction", target_id=txn_id, target_label=label,
        details=f"{sign}{amount:.2f}€ supprimé",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/transactions?year_id={year_id}", status_code=303)


@router.post("/transactions/{txn_id}/attach")
async def attach_document(
    request: Request,
    txn_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    document: UploadFile = File(...),
):
    """Upload d'un justificatif (PDF, image) lié à un mouvement."""
    _, rec_member = ctx
    txn = await db.get(Transaction, txn_id)
    if not txn:
        raise HTTPException(404)

    # Valider le type de fichier
    allowed = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
    if document.content_type not in allowed:
        raise HTTPException(400, "Format non supporté (PDF, JPG, PNG)")

    # Supprimer l'ancien fichier
    if txn.attachment_url:
        old_path = txn.attachment_url.lstrip("/")
        if os.path.exists(old_path):
            os.remove(old_path)

    # Sauvegarder
    ext = os.path.splitext(document.filename or "")[1] or ".pdf"
    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(UPLOAD_DIR, filename)
    with open(filepath, "wb") as f:
        shutil.copyfileobj(document.file, f)

    txn.attachment_url = f"/static/uploads/transactions/{filename}"
    await log_audit(
        db, actor_id=rec_member.id, action="FINANCE_TXN_ATTACH",
        target_type="transaction", target_id=txn.id, target_label=txn.label,
        details=f"Pièce jointe : {document.filename}",
        request=request,
    )
    await db.commit()
    return RedirectResponse(
        url=f"/finance/transactions?year_id={txn.fiscal_year_id}", status_code=303
    )


@router.post("/transactions/{txn_id}/detach")
async def detach_document(
    request: Request,
    txn_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Supprime le justificatif lié."""
    _, rec_member = ctx
    txn = await db.get(Transaction, txn_id)
    if not txn:
        raise HTTPException(404)
    if txn.attachment_url:
        filepath = txn.attachment_url.lstrip("/")
        if os.path.exists(filepath):
            os.remove(filepath)
        txn.attachment_url = None
        await log_audit(
            db, actor_id=rec_member.id, action="FINANCE_TXN_DETACH",
            target_type="transaction", target_id=txn.id, target_label=txn.label,
            request=request,
        )
        await db.commit()
    return RedirectResponse(
        url=f"/finance/transactions?year_id={txn.fiscal_year_id}", status_code=303
    )


# ══════════════════════════════════════════════════════════════════════════════
# BILAN COMPTABLE
# ══════════════════════════════════════════════════════════════════════════════

async def _compute_bilan(
    db: AsyncSession,
    selected_year: FiscalYear,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
):
    """Calcule les données du bilan, optionnellement filtrées par période."""
    # ── Mouvements par catégorie ─────────────────────────────────────────────
    q = (
        select(Transaction)
        .options(selectinload(Transaction.category))
        .where(Transaction.fiscal_year_id == selected_year.id)
    )
    if date_from:
        q = q.where(Transaction.date >= date_from)
    if date_to:
        q = q.where(Transaction.date <= date_to)
    q = q.order_by(Transaction.date)
    rt = await db.execute(q)
    all_txns = rt.scalars().all()

    charges_by_cat: dict[str, Decimal] = {}
    total_charges = Decimal("0")
    produits_by_cat: dict[str, Decimal] = {}
    total_produits = Decimal("0")
    total_capitation_paid_nationale = Decimal("0")
    total_capitation_paid_regionale = Decimal("0")
    total_capitation_paid_autre = Decimal("0")

    for t in all_txns:
        amt = Decimal(str(t.amount))
        cat_name = t.category.name if t.category else ("Divers" if t.type == TransactionType.EXPENSE else "Recettes diverses")
        if t.type == TransactionType.EXPENSE:
            bucket = _capitation_bucket(t.category.name if t.category else None)
            if bucket:
                # Virement effectif à une obédience (GODF national / CAALA
                # régional) : c'est un flux de transit déjà déduit des
                # cotisations nettes plus bas — on ne le recompte pas comme
                # charge propre de la loge, sinon le résultat serait diminué
                # deux fois pour la même somme.
                if bucket == "nationale":
                    total_capitation_paid_nationale += amt
                elif bucket == "regionale":
                    total_capitation_paid_regionale += amt
                else:
                    total_capitation_paid_autre += amt
            else:
                charges_by_cat[cat_name] = charges_by_cat.get(cat_name, Decimal("0")) + amt
                total_charges += amt
        else:
            produits_by_cat[cat_name] = produits_by_cat.get(cat_name, Decimal("0")) + amt
            total_produits += amt

    total_capitation_paid_actual = (
        total_capitation_paid_nationale + total_capitation_paid_regionale + total_capitation_paid_autre
    )

    # ── Cotisations encaissées ────────────────────────────────────────────────
    cot_q = (
        select(func.sum(Payment.amount))
        .join(MemberContribution, Payment.member_contribution_id == MemberContribution.id)
        .where(MemberContribution.fiscal_year_id == selected_year.id)
    )
    if date_from:
        cot_q = cot_q.where(Payment.payment_date >= date_from)
    if date_to:
        cot_q = cot_q.where(Payment.payment_date <= date_to)
    cot_r = await db.execute(cot_q)
    total_cotisations = Decimal(str(cot_r.scalar_one() or 0))

    # ── Budget prévisionnel ───────────────────────────────────────────────────
    rb = await db.execute(
        select(BudgetLine)
        .where(BudgetLine.fiscal_year_id == selected_year.id)
        .order_by(BudgetLine.category_label, BudgetLine.order_position)
    )
    budget_lines = rb.scalars().all()
    # total_budget = charges votées uniquement (direction=EXPENSE) — les
    # rentrées prévisionnelles (direction=INCOME) sont suivies à part et ne
    # doivent jamais gonfler le budget de charges ni fausser le T3.
    total_budget = sum(
        Decimal(str(bl.amount)) for bl in budget_lines if bl.direction == TransactionType.EXPENSE
    )
    total_budget_income = sum(
        Decimal(str(bl.amount)) for bl in budget_lines if bl.direction == TransactionType.INCOME
    )
    budget_by_cat: dict[str, Decimal] = {}
    budget_income_by_cat: dict[str, Decimal] = {}
    for bl in budget_lines:
        cat = bl.category_label or bl.label
        target = budget_income_by_cat if bl.direction == TransactionType.INCOME else budget_by_cat
        target[cat] = target.get(cat, Decimal("0")) + Decimal(str(bl.amount))

    # Catégorie (charges) considérée "clôturée" par le trésorier dès que
    # TOUTES ses lignes EXPENSE le sont — n'affecte que reste_a_payer_budget
    # / depassements_budget plus bas, jamais le T3 ni le résultat prévisionnel.
    closed_by_cat: dict[str, bool] = {}
    # Estimation du trésorier (somme des lignes de la catégorie qui en ont
    # une) — prioritaire sur "closed" et sur le calcul mécanique dès qu'au
    # moins une ligne de la catégorie en a une.
    estimate_by_cat: dict[str, Decimal] = {}
    has_estimate_by_cat: dict[str, bool] = {}
    for bl in budget_lines:
        if bl.direction != TransactionType.EXPENSE:
            continue
        cat = bl.category_label or bl.label
        closed_by_cat[cat] = closed_by_cat.get(cat, True) and bl.closed
        if bl.estimated_remaining is not None:
            has_estimate_by_cat[cat] = True
            estimate_by_cat[cat] = estimate_by_cat.get(cat, Decimal("0")) + Decimal(str(bl.estimated_remaining))

    # ── Capitation à reverser (nationale + régionale) ────────────────────────
    # Somme des capitations de toutes les cotisations de l'année
    # (quelle que soit leur statut : c'est la capitation collectée ou à collecter)
    cap_due_r = await db.execute(
        select(func.sum(MemberContribution.capitation_amount))
        .where(MemberContribution.fiscal_year_id == selected_year.id)
    )
    total_capitation_due = Decimal(str(cap_due_r.scalar_one() or 0))

    # Capitation effectivement encaissée (proportionnelle aux paiements)
    # = capitation_due × (cotisations_encaissées / cotisations_dues_brutes)
    cot_brute_r = await db.execute(
        select(func.sum(MemberContribution.total_amount))
        .where(MemberContribution.fiscal_year_id == selected_year.id)
    )
    total_cotisations_due_brut = Decimal(str(cot_brute_r.scalar_one() or 0))

    if total_cotisations_due_brut > 0:
        ratio_encaisse = total_cotisations / total_cotisations_due_brut
        total_capitation_encaissee = (total_capitation_due * ratio_encaisse).quantize(Decimal("0.01"))
    else:
        total_capitation_encaissee = Decimal("0")

    # Config capitation (taux unitaires)
    cfg_r = await db.execute(
        select(ContributionConfig)
        .where(ContributionConfig.fiscal_year_id == selected_year.id)
        .order_by(ContributionConfig.updated_at.desc(), ContributionConfig.id.desc())
    )
    contrib_cfg = cfg_r.scalars().first()

    # Cotisations nettes (part associative seule, sans capitation)
    total_cotisations_nettes = total_cotisations - total_capitation_encaissee

    # Répartition nationale (GODF) / régionale (CAALA) de la capitation
    # encaissée, au prorata des taux configurés — deux obédiences distinctes,
    # suivies séparément.
    nat_rate = float(contrib_cfg.national_capitation_rate) if contrib_cfg else 0.0
    reg_rate = float(contrib_cfg.regional_capitation_rate) if contrib_cfg else 0.0
    rate_total = nat_rate + reg_rate
    if rate_total > 0:
        nat_ratio_d = Decimal(str(nat_rate / rate_total))
    else:
        nat_ratio_d = Decimal("0")
    total_capitation_encaissee_nationale = (total_capitation_encaissee * nat_ratio_d).quantize(Decimal("0.01"))
    # Reste calculé par différence pour que nat + rég == total exactement.
    total_capitation_encaissee_regionale = total_capitation_encaissee - total_capitation_encaissee_nationale

    # Reste à reverser à chaque obédience = capitation collectée auprès des
    # membres moins ce qui a effectivement été viré (Mouvements catégorisés).
    capitation_restant_a_reverser = total_capitation_encaissee - total_capitation_paid_actual
    capitation_restant_nationale = total_capitation_encaissee_nationale - total_capitation_paid_nationale
    capitation_restant_regionale = total_capitation_encaissee_regionale - total_capitation_paid_regionale

    # Produits globaux et résultat
    # Le résultat réel de la loge = produits divers + cotisations NETTES - charges
    # (la capitation est un transit : collectée puis reversée)
    total_produits_global = total_produits + total_cotisations
    resultat_brut = total_produits_global - total_charges
    # Résultat net après déduction capitation à reverser
    resultat_net = total_produits + total_cotisations_nettes - total_charges

    # ── Compte de résultat total (tous mouvements comptables de l'année) ─────
    # Reprend EXACTEMENT les mêmes totaux que la page Mouvements (Recettes /
    # Dépenses / Solde) : tout l'argent qui est réellement passé par le
    # compte de la loge, capitation collectée ET reversée comprise — à la
    # différence du résultat net ci-dessus (qui exclut la capitation comme
    # un simple transit). Permet un bilan comptable complet, pas seulement
    # "argent de la loge".
    total_recettes_complet = total_produits_global
    total_depenses_complet = total_charges + total_capitation_paid_actual
    solde_complet = total_recettes_complet - total_depenses_complet

    # ── Cotisations dues (toujours sur l'année complète) ─────────────────────
    total_cotisations_due = total_cotisations_due_brut

    # ── Résultat prévisionnel ─────────────────────────────────────────────────
    # Si toutes les cotisations encore dues étaient encaissées, et si le
    # budget voté était intégralement dépensé (ni plus ni moins) — utile pour
    # anticiper, ex. une subvention mairie déjà actée au budget mais pas
    # encore versée/payée en totalité.
    total_cotisations_due_net = total_cotisations_due - total_capitation_due
    creances_nettes = total_cotisations_due_net - total_cotisations_nettes
    budget_restant = total_budget - total_charges
    # Produits prévisionnels : on suppose qu'au moins le montant budgété sera
    # réalisé d'ici la fin de l'exercice (ex. subvention mairie actée mais pas
    # encore versée). Si le réalisé dépasse déjà le budgété (recettes hors
    # budget en plus), on garde le réalisé pour ne pas compter de l'argent en
    # double.
    produits_previsionnel = max(total_produits, total_budget_income)
    resultat_previsionnel = total_cotisations_due_net + produits_previsionnel - total_budget

    # ── Reste à payer / reste à encaisser (vision synthétique) ────────────────
    # Reste à payer = somme, ligne de budget par ligne de budget, de ce qui
    # n'est pas encore dépensé (chaque écart négatif — dépassement — est
    # plafonné à 0 AVANT de sommer, pour qu'un dépassement sur une ligne ne
    # vienne pas gonfler artificiellement la marge disponible sur les autres).
    # Les dépenses hors budget (aucune ligne votée, ex. un évènement
    # autofinancé par ses propres recettes comme une biennale) sont
    # volontairement exclues : il n'y a rien "à payer" sur une ligne qui n'a
    # jamais été budgétée.
    # Une catégorie que le trésorier a cochée "clôturée" (closed_by_cat) est
    # exclue des deux totaux ci-dessous : lui seul juge si le solde restant
    # est réellement encore à dépenser, l'écart mécanique prévu/réalisé n'est
    # pas toujours fiable (économies sur un poste compensant un dépassement
    # ailleurs, décision de ne pas consommer le reste, etc.). Une estimation
    # chiffrée (estimate_by_cat) est encore plus précise que "clôturée" :
    # elle remplace directement le calcul mécanique par le jugement du
    # trésorier, ex. "ce déplacement ne sera finalement pas remboursé" (0 €
    # au lieu des 500 € encore prévus) — priorité : estimation > clôturée >
    # calcul mécanique.
    reste_a_payer_budget = Decimal("0")
    depassements_budget = Decimal("0")
    for cat, prevu in budget_by_cat.items():
        if has_estimate_by_cat.get(cat):
            reste_a_payer_budget += max(estimate_by_cat.get(cat, Decimal("0")), Decimal("0"))
            continue
        if closed_by_cat.get(cat):
            continue
        realise = charges_by_cat.get(cat, Decimal("0"))
        ecart = prevu - realise
        if ecart > 0:
            reste_a_payer_budget += ecart
        elif ecart < 0:
            depassements_budget += -ecart
    # Reste à encaisser = cotisations encore dues, en BRUT (ce que le membre
    # va effectivement verser — capitation comprise, puisqu'elle transite par
    # le compte de la loge avant d'être reversée) + recettes budgétées pas
    # encore perçues (ex. subvention actée non versée).
    creances = total_cotisations_due - total_cotisations
    reste_a_encaisser_cotisations = max(creances, Decimal("0"))
    reste_a_encaisser_recettes = max(total_budget_income - total_produits, Decimal("0"))
    reste_a_encaisser_total = reste_a_encaisser_cotisations + reste_a_encaisser_recettes

    return {
        "charges_by_cat": dict(sorted(charges_by_cat.items())),
        "total_charges": total_charges,
        "produits_by_cat": dict(sorted(produits_by_cat.items())),
        "total_produits": total_produits,
        "total_cotisations": total_cotisations,
        "total_cotisations_nettes": total_cotisations_nettes,
        "total_capitation_encaissee": total_capitation_encaissee,
        "total_capitation_due": total_capitation_due,
        "total_capitation_paid_actual": total_capitation_paid_actual,
        "capitation_restant_a_reverser": capitation_restant_a_reverser,
        "total_capitation_paid_nationale": total_capitation_paid_nationale,
        "total_capitation_paid_regionale": total_capitation_paid_regionale,
        "total_capitation_paid_autre": total_capitation_paid_autre,
        "total_capitation_encaissee_nationale": total_capitation_encaissee_nationale,
        "total_capitation_encaissee_regionale": total_capitation_encaissee_regionale,
        "capitation_restant_nationale": capitation_restant_nationale,
        "capitation_restant_regionale": capitation_restant_regionale,
        "contrib_cfg": contrib_cfg,
        "total_produits_global": total_produits_global,
        "resultat": resultat_net,           # résultat réel loge (sans capitation)
        "resultat_brut": resultat_brut,     # pour info
        "resultat_previsionnel": resultat_previsionnel,
        "total_recettes_complet": total_recettes_complet,
        "total_depenses_complet": total_depenses_complet,
        "solde_complet": solde_complet,
        "total_cotisations_due_net": total_cotisations_due_net,
        "creances_nettes": creances_nettes,
        "budget_restant": budget_restant,
        "reste_a_payer_budget": reste_a_payer_budget,
        "depassements_budget": depassements_budget,
        "closed_by_cat": closed_by_cat,
        "estimate_by_cat": estimate_by_cat,
        "has_estimate_by_cat": has_estimate_by_cat,
        "reste_a_encaisser_cotisations": reste_a_encaisser_cotisations,
        "reste_a_encaisser_recettes": reste_a_encaisser_recettes,
        "reste_a_encaisser_total": reste_a_encaisser_total,
        "budget_by_cat": dict(sorted(budget_by_cat.items())),
        "total_budget": total_budget,
        "budget_income_by_cat": dict(sorted(budget_income_by_cat.items())),
        "total_budget_income": total_budget_income,
        "produits_previsionnel": produits_previsionnel,
        "total_cotisations_due": total_cotisations_due,
        "creances": creances,
    }


@router.get("/bilan", response_class=HTMLResponse)
async def bilan_view(
    request: Request,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    user, member = ctx
    r = await db.execute(select(FiscalYear).order_by(FiscalYear.start_date.desc()))
    years = r.scalars().all()

    selected_year = None
    if year_id:
        selected_year = await db.get(FiscalYear, year_id)
    if not selected_year:
        selected_year = next((y for y in years if y.is_current), years[0] if years else None)

    if not selected_year:
        return templates.TemplateResponse(request, "pages/finance/bilan.html", {
            "current_member": member, "current_user": user,
            "years": years, "selected_year": None,
        })

    d_from = date.fromisoformat(date_from) if date_from else None
    d_to   = date.fromisoformat(date_to)   if date_to   else None

    data = await _compute_bilan(db, selected_year, d_from, d_to)

    return templates.TemplateResponse(request, "pages/finance/bilan.html", {
        "current_member": member,
        "current_user": user,
        "years": years,
        "selected_year": selected_year,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "is_admin": user.is_admin,
        "today": date.today(),
        **data,
    })


@router.get("/bilan/export-csv")
async def bilan_export_csv(
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """Export CSV du bilan (charges + produits + résultat)."""
    _, member = ctx
    year = None
    if year_id:
        year = await db.get(FiscalYear, year_id)
    if not year:
        r = await db.execute(select(FiscalYear).where(FiscalYear.is_current == True).limit(1))
        year = r.scalar_one_or_none()
    if not year:
        raise HTTPException(404, "Aucune année configurée")

    d_from = date.fromisoformat(date_from) if date_from else None
    d_to   = date.fromisoformat(date_to)   if date_to   else None
    data = await _compute_bilan(db, year, d_from, d_to)

    output = io.StringIO()
    w = csv.writer(output, delimiter=";")

    period_label = ""
    if d_from or d_to:
        period_label = f" (du {d_from or '…'} au {d_to or '…'})"

    w.writerow([f"BILAN COMPTABLE — {year.label}{period_label}"])
    w.writerow([])

    w.writerow(["CHARGES", "Montant (€)"])
    for cat, amt in data["charges_by_cat"].items():
        w.writerow([cat, f"{float(amt):.2f}"])
    w.writerow(["TOTAL CHARGES", f"{float(data['total_charges']):.2f}"])
    w.writerow([])

    w.writerow(["PRODUITS", "Montant (€)"])
    w.writerow(["Cotisations encaissées", f"{float(data['total_cotisations']):.2f}"])
    for cat, amt in data["produits_by_cat"].items():
        w.writerow([cat, f"{float(amt):.2f}"])
    w.writerow(["TOTAL PRODUITS", f"{float(data['total_produits_global']):.2f}"])
    w.writerow([])

    resultat = data["resultat"]
    w.writerow(["RÉSULTAT", f"{float(resultat):+.2f}"])
    w.writerow(["", "Excédent" if resultat >= 0 else "Déficit"])
    w.writerow([])

    w.writerow(["COTISATIONS", "Montant (€)"])
    w.writerow(["Appelées (total dû)", f"{float(data['total_cotisations_due']):.2f}"])
    w.writerow(["Encaissées", f"{float(data['total_cotisations']):.2f}"])
    w.writerow(["Créances (impayés)", f"{float(data['creances']):.2f}"])
    w.writerow([])

    w.writerow(["CAPITATION NATIONALE (GODF)", "Montant (€)"])
    w.writerow(["Collectée auprès des membres", f"{float(data['total_capitation_encaissee_nationale']):.2f}"])
    w.writerow(["Effectivement reversée", f"{float(data['total_capitation_paid_nationale']):.2f}"])
    w.writerow(["Reste à reverser", f"{float(data['capitation_restant_nationale']):.2f}"])
    w.writerow([])

    w.writerow(["CAPITATION RÉGIONALE (CAALA)", "Montant (€)"])
    w.writerow(["Collectée auprès des membres", f"{float(data['total_capitation_encaissee_regionale']):.2f}"])
    w.writerow(["Effectivement reversée", f"{float(data['total_capitation_paid_regionale']):.2f}"])
    w.writerow(["Reste à reverser", f"{float(data['capitation_restant_regionale']):.2f}"])

    output.seek(0)
    period_str = f"_{date_from}_{date_to}" if (date_from or date_to) else ""
    filename = f"bilan_{year.label.replace(' ', '_')}{period_str}.csv"
    return StreamingResponse(
        io.BytesIO(output.read().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/bilan/export-pdf")
async def bilan_export_pdf(
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    year_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """Export PDF mis en forme du bilan (charges/produits par catégorie,
    résultat, cotisations, budget vs réalisé)."""
    from app.config import get_settings
    from app.services.bilan_pdf import build_bilan_pdf

    year = None
    if year_id:
        year = await db.get(FiscalYear, year_id)
    if not year:
        r = await db.execute(select(FiscalYear).where(FiscalYear.is_current == True).limit(1))
        year = r.scalar_one_or_none()
    if not year:
        raise HTTPException(404, "Aucune année configurée")

    d_from = date.fromisoformat(date_from) if date_from else None
    d_to   = date.fromisoformat(date_to)   if date_to   else None
    data = await _compute_bilan(db, year, d_from, d_to)

    settings = get_settings()
    pdf = build_bilan_pdf(settings.lodge_name, year.label, data, d_from, d_to)

    period_str = f"_{date_from}_{date_to}" if (date_from or date_to) else ""
    filename = f"bilan_{year.label.replace(' ', '_')}{period_str}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf), media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


# ── Gestion individuelle des paiements ──────────────────────────────────────

@router.post("/payments/{payment_id}/delete")
async def delete_payment(
    request: Request,
    payment_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    _, actor_member = ctx
    payment = await db.get(Payment, payment_id)
    if not payment:
        raise HTTPException(404)
    contrib_id = payment.member_contribution_id
    payment_amount = float(payment.amount)

    r = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments))
        .where(MemberContribution.id == contrib_id)
    )
    contrib = r.scalar_one_or_none()

    await db.delete(payment)
    await db.flush()

    if contrib:
        remaining_paid = sum(
            float(p.amount) for p in contrib.payments if p.id != payment_id
        )
        if remaining_paid <= 0:
            contrib.status = ContributionStatus.PENDING
        elif remaining_paid < float(contrib.total_amount) - 0.005:
            contrib.status = ContributionStatus.PARTIAL
        else:
            contrib.status = ContributionStatus.PAID

    target_member = await db.get(Member, contrib.member_id) if contrib else None
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Cotisation #{contrib_id}"
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_PAYMENT_DELETE",
        target_type="payment", target_id=payment_id,
        target_label=member_label,
        details=f"Paiement de {payment_amount:.2f}€ supprimé",
        request=request,
    )
    await db.commit()
    year_id = contrib.fiscal_year_id if contrib else ""
    return RedirectResponse(url=f"/finance/cotisations?year_id={year_id}", status_code=303)


@router.post("/payments/{payment_id}/edit")
async def edit_payment(
    request: Request,
    payment_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    amount: Annotated[float, Form()],
    method: Annotated[str, Form()],
    payment_date: Annotated[str, Form()],
    reference: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
):
    _, actor_member = ctx
    payment = await db.get(Payment, payment_id)
    if not payment:
        raise HTTPException(404)

    before_amount = float(payment.amount)
    payment.amount = amount
    payment.method = PaymentMethod(method)
    payment.payment_date = date.fromisoformat(payment_date)
    payment.reference = reference.strip() or None
    payment.notes = notes.strip() or None

    contrib_id = payment.member_contribution_id
    r = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments))
        .where(MemberContribution.id == contrib_id)
    )
    contrib = r.scalar_one_or_none()
    if contrib:
        total_paid = sum(
            float(p.amount) if p.id != payment_id else amount
            for p in contrib.payments
        )
        if total_paid <= 0:
            contrib.status = ContributionStatus.PENDING
        elif total_paid < float(contrib.total_amount) - 0.005:
            contrib.status = ContributionStatus.PARTIAL
        else:
            contrib.status = ContributionStatus.PAID

    target_member = await db.get(Member, contrib.member_id) if contrib else None
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Cotisation #{contrib_id}"
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_PAYMENT_EDIT",
        target_type="payment", target_id=payment_id,
        target_label=member_label,
        details=f"Montant : {before_amount:.2f}€ → {amount:.2f}€",
        request=request,
    )
    await db.commit()
    year_id = contrib.fiscal_year_id if contrib else ""
    return RedirectResponse(url=f"/finance/cotisations?year_id={year_id}", status_code=303)


@router.post("/cotisations/{contribution_id}/set-amount")
async def set_contribution_amount(
    request: Request,
    contribution_id: int,
    ctx: Annotated[object, Depends(require_finance_manager)],
    db: Annotated[AsyncSession, Depends(get_db)],
    total_amount: Annotated[float, Form()],
    notes: Annotated[str, Form()] = "",
):
    """Permet de forcer manuellement le montant dû d'une cotisation."""
    _, actor_member = ctx
    r = await db.execute(
        select(MemberContribution)
        .options(selectinload(MemberContribution.payments))
        .where(MemberContribution.id == contribution_id)
    )
    contrib = r.scalar_one_or_none()
    if not contrib:
        raise HTTPException(404)

    before_amount = float(contrib.total_amount)
    contrib.total_amount = total_amount
    if notes.strip():
        contrib.notes = (contrib.notes or "") + f"\n[Montant modifié manuellement] {notes.strip()}"

    total_paid = sum(float(p.amount) for p in contrib.payments)
    if total_paid <= 0:
        contrib.status = ContributionStatus.PENDING
    elif total_paid < total_amount - 0.005:
        contrib.status = ContributionStatus.PARTIAL
    else:
        contrib.status = ContributionStatus.PAID

    target_member = await db.get(Member, contrib.member_id)
    member_label = f"{target_member.last_name} {target_member.first_name}" if target_member else f"Membre #{contrib.member_id}"
    await log_audit(
        db, actor_id=actor_member.id if actor_member else None,
        action="FINANCE_COTIS_SET_AMOUNT",
        target_type="member_contribution", target_id=contrib.id,
        target_label=member_label,
        details=f"Montant dû : {before_amount:.2f}€ → {total_amount:.2f}€" + (f" — motif : {notes.strip()}" if notes.strip() else ""),
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/finance/cotisations?year_id={contrib.fiscal_year_id}", status_code=303)
