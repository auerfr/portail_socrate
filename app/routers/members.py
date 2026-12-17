"""Router Membres — CRUD complet"""
import uuid
from pathlib import Path
from typing import Annotated, Optional
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import (
    get_current_user, require_auth, require_admin,
    hash_password, can_manage_members, can_manage_finance, can_see_pending_members,
)
from app.models.identity import (
    Member, User, MasonicGrade, MemberStatus, LodgeFunction, MembershipType,
    MemberResponsibility, ResponsibilityType, RoleQualifier,
    Group, GroupType, member_active_now_condition,
)
from app.models.lodge import MasonicYear, LodgeOffice
from app.models.meetings import DietaryRestriction
from app.models.finance import MemberContribution, ContributionTier, ContributionStatus, ContributionConfig, FiscalYear

router = APIRouter(prefix="/members", tags=["members"])
from app.template_engine import templates

import pillow_heif
pillow_heif.register_heif_opener()  # décode les .heic/.heif (photos iPhone) pour Pillow

_LABEL_FUNCTION_MAP = [
    ("vénérable", LodgeFunction.VM),
    ("v.m.", LodgeFunction.VM),
    ("premier surv", LodgeFunction.PREMIER_S),
    ("1er s.", LodgeFunction.PREMIER_S),
    ("second surv", LodgeFunction.SECOND_S),
    ("2e s.", LodgeFunction.SECOND_S),
    ("orateur", LodgeFunction.ORATEUR),
    ("secrétaire", LodgeFunction.SECRETAIRE),
    ("trésorier", LodgeFunction.TRESORIER),
    ("expert", LodgeFunction.EXPERT),
    ("cérémonies", LodgeFunction.MAITRE_CEREMONIES),
    ("harmoniste", LodgeFunction.HARMONISTE),
    ("hospitalier", LodgeFunction.HOSPITALIER),
    ("tuileur", LodgeFunction.TUILEUR),
    ("couvreur", LodgeFunction.TUILEUR),
    ("architecte", LodgeFunction.ARCHITECTE),
    ("banquets", LodgeFunction.MAITRE_BANQUETS),
]


def _fn_from_label(label: str) -> LodgeFunction:
    normalized = label.lower().replace("∴", ".").replace(":", "")
    for keyword, fn in _LABEL_FUNCTION_MAP:
        if keyword in normalized:
            return fn
    return LodgeFunction.FRERE


_GRADE_DEFAULT_LABELS = {
    "APPRENTI": "Apprenti", "COMPAGNON": "Compagnon", "MAITRE": "Maître",
}
_FUNCTION_DEFAULT_LABELS = {
    "VM":                "Vénérable Maître",
    "PREMIER_S":         "1er Surveillant",
    "SECOND_S":          "2e Surveillant",
    "ORATEUR":           "Orateur",
    "SECRETAIRE":        "Secrétaire",
    "TRESORIER":         "Trésorier",
    "EXPERT":            "Expert",
    "MAITRE_CEREMONIES": "Maître des Cérémonies",
    "HARMONISTE":        "Maître Harmoniste",
    "HOSPITALIER":       "Hospitalier",
    "TUILEUR":           "Tuileur",
    "ARCHITECTE":        "Architecte",
    "MAITRE_BANQUETS":   "Maître des Banquets",
    "FRERE":             "Frère",
}


def _grade_label(g, civility: str | None = None) -> str:
    """Libellé du grade. Tradition maçonnique : invariant masculin.

    L'argument `civility` est accepté pour compatibilité d'appel mais n'influence
    pas le résultat — on garde le libellé par défaut (ou l'override admin).
    """
    from app.services.labels import get_label
    v = g.value if hasattr(g, "value") else str(g)
    default = _GRADE_DEFAULT_LABELS.get(v, v)
    return get_label(g, default=default) if hasattr(g, "value") else default


def _function_label(f, civility: str | None = None) -> str:
    """Libellé de fonction. Si `f` = FRERE et `civility` = 'S', renvoie 'Sœur'."""
    from app.services.labels import get_label
    v = f.value if hasattr(f, "value") else str(f)
    default = _FUNCTION_DEFAULT_LABELS.get(v, v)
    # Cas "Frère/Sœur" : adapter selon civilité
    if v == "FRERE" and civility == "S":
        default = "Sœur"
    return get_label(f, default=default) if hasattr(f, "value") else default


def _responsibility_label(t) -> str:
    labels = {
        "OFFICE_SECOND":     "Office rituel cumulé",
        "DELEGUE_CONVENT":   "Délégué au Convent",
        "DELEGUE_CONGRES":   "Délégué au Congrès",
        "WEBMESTRE":         "Webmestre",
        "CORRESPONDANT_NUM": "Correspondant numérique",
        "COMMISSION":        "Commission",
        "OTHER":             "Autre",
    }
    v = t.value if hasattr(t, "value") else str(t)
    return labels.get(v, v)


def _qualifier_label(q) -> str:
    if q is None:
        return ""
    labels = {
        "TITULAIRE":   "Titulaire",
        "SUPPLEANT_1": "1er suppléant",
        "SUPPLEANT_2": "2e suppléant",
        "PRESIDENT":   "Président",
        "MEMBRE":      "Membre",
    }
    v = q.value if hasattr(q, "value") else str(q)
    return labels.get(v, v)


async def _get_offices(db: AsyncSession) -> list:
    r = await db.execute(select(LodgeOffice).order_by(LodgeOffice.sort_order, LodgeOffice.id))
    return r.scalars().all()


async def _current_office_id(db: AsyncSession, member_id: int) -> int | None:
    # order_by sort_order : un membre peut cumuler un office rituel et un
    # office "libre" (ex: Webmestre, ajouté après coup avec un sort_order
    # plus grand — cf. settings.py) — sans ce tri, lequel des deux revient
    # dépendait de l'ordre de retour SQLite, pas de la priorité voulue.
    r = await db.execute(
        select(LodgeOffice.id).where(LodgeOffice.member_id == member_id)
        .order_by(LodgeOffice.sort_order, LodgeOffice.id).limit(1)
    )
    return r.scalar_one_or_none()


async def _office_by_member(db: AsyncSession) -> dict[int, str]:
    """Office principal de chaque membre ayant une fonction assignée — en cas
    de cumul (ex: 2e Surveillant + Webmestre), c'est le sort_order le plus
    bas (l'office rituel, listé en premier dans Réglages → Officiers) qui
    l'emporte, pas le dernier lu en base."""
    r = await db.execute(
        select(LodgeOffice).where(LodgeOffice.member_id.isnot(None))
        .order_by(LodgeOffice.sort_order, LodgeOffice.id)
    )
    result: dict[int, str] = {}
    for o in r.scalars().all():
        result.setdefault(o.member_id, o.label)
    return result


async def _assign_office(db: AsyncSession, member_id: int, office_id: int | None):
    """Retire le membre de son office actuel, puis l'affecte au nouveau et sync lodge_function."""
    old = await db.execute(select(LodgeOffice).where(LodgeOffice.member_id == member_id))
    for o in old.scalars().all():
        o.member_id = None
    mem = await db.get(Member, member_id)
    if office_id:
        new_office = await db.get(LodgeOffice, office_id)
        if new_office:
            new_office.member_id = member_id
            if mem:
                mem.lodge_function = _fn_from_label(new_office.label)
    else:
        if mem:
            mem.lodge_function = LodgeFunction.FRERE


def _status_label(s: MemberStatus) -> str:
    return {
        "ACTIVE": "Actif",
        "A_VENIR": "À venir (non initié)",
        "LEAVE": "En congé",
        "RESIGNED": "Démissionnaire",
        "STRUCK": "Radié",
        "DECEASED": "Décédé",
    }.get(s, s)


# ── Liste des membres ─────────────────────────────────────────────────────────

def _filtered_members_query(search: str = "", grade: str = "", status_filter: str = "",
                             is_manager: bool = False, membership_type_filter: str = "",
                             can_see_pending: bool = False):
    """Construit la requête Membre filtrée, partagée par la liste, l'export CSV
    et la vue imprimable (mêmes critères : recherche/grade/statut/type d'adhésion)."""
    admin_member_ids = select(User.member_id).where(
        User.is_admin == True, User.member_id.isnot(None)
    )
    query = (
        select(Member)
        .where(Member.id.not_in(admin_member_ids))
        .order_by(Member.last_name, Member.first_name)
    )
    # Les membres sans rôle de gestion ne voient que les membres actifs. Un
    # départ (démission/radiation/décès) déjà enregistré mais dont la date
    # n'est pas encore atteinte compte comme encore actif — cf.
    # member_active_now_condition(). Le Trésorier n'est pas "is_manager" au
    # sens de can_manage_members (LEAVE/RESIGNED/STRUCK/DECEASED lui restent
    # masqués par défaut), mais peut voir les « à venir » (can_see_pending).
    if not is_manager and not status_filter:
        if can_see_pending:
            query = query.where(or_(member_active_now_condition(), Member.status == MemberStatus.A_VENIR.value))
        else:
            query = query.where(member_active_now_condition())
    if search:
        term = f"%{search}%"
        query = query.where(
            or_(Member.last_name.ilike(term), Member.first_name.ilike(term), Member.email.ilike(term))
        )
    if grade:
        query = query.where(Member.masonic_grade == grade)
    if status_filter:
        if status_filter == MemberStatus.ACTIVE.value:
            query = query.where(member_active_now_condition())
        else:
            query = query.where(Member.status == status_filter)
    if membership_type_filter:
        query = query.where(Member.membership_type == membership_type_filter)
    # Un membre « à venir » (pas encore initié) n'est visible que pour
    # admin/VM/Secrétaire/Trésorier (can_see_pending) — quel que soit le
    # filtre demandé, y compris une tentative de filtrer dessus directement.
    if not can_see_pending:
        query = query.where(Member.status != MemberStatus.A_VENIR.value)
    return query


@router.get("/", response_class=HTMLResponse)
async def members_list(
    request: Request,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: str = "",
    grade: str = "",
    status_filter: str = "",
    membership_type_filter: str = "",
):
    user, member = ctx

    is_manager = can_manage_members(member) or user.is_admin
    can_see_pending = is_manager or can_manage_finance(member)
    result = await db.execute(_filtered_members_query(
        search, grade, status_filter, is_manager=is_manager,
        membership_type_filter=membership_type_filter,
        can_see_pending=can_see_pending,
    ))
    members = result.scalars().all()

    # Construire un dict member_id → label d'office
    office_by_member = await _office_by_member(db)

    return templates.TemplateResponse(request, "pages/members/list.html", {
        "current_member": member,
        "current_user": user,
        "members": members,
        "office_by_member": office_by_member,
        "search": search,
        "grade_filter": grade,
        "status_filter": status_filter,
        "membership_type_filter": membership_type_filter,
        "grade_label": _grade_label,
        "status_label": _status_label,
        "MasonicGrade": MasonicGrade,
        "MembershipType": MembershipType,
        "MemberStatus": MemberStatus,
        "can_manage": is_manager,
        "is_manager": is_manager,
        "can_see_pending": can_see_pending,
    })


@router.get("/export/csv")
async def members_export_csv(
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: str = "",
    grade: str = "",
    status_filter: str = "",
    membership_type_filter: str = "",
):
    """Export CSV de l'annuaire, avec les mêmes filtres que la liste affichée."""
    import csv
    import io
    from fastapi.responses import StreamingResponse

    result = await db.execute(_filtered_members_query(
        search, grade, status_filter, membership_type_filter=membership_type_filter,
    ))
    members = result.scalars().all()

    office_by_member = await _office_by_member(db)

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Nom", "Prénom", "Grade", "Office", "Email", "Téléphone", "Statut", "Type d'adhésion"])
    for m in members:
        writer.writerow([
            m.last_name, m.first_name, _grade_label(m.masonic_grade, m.civility),
            office_by_member.get(m.id, ""), m.email, m.phone or "", _status_label(m.status),
            "Affiliation" if m.membership_type == MembershipType.AFFILIATION else "Appartenance",
        ])
    output.seek(0)
    return StreamingResponse(
        io.BytesIO(output.read().encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="annuaire.csv"'},
    )


@router.get("/print", response_class=HTMLResponse)
async def members_print(
    request: Request,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: str = "",
    grade: str = "",
    status_filter: str = "",
    membership_type_filter: str = "",
):
    """Vue imprimable de l'annuaire (Ctrl+P / enregistrer en PDF), mêmes filtres."""
    from app.models.lodge import LodgeSettings

    result = await db.execute(_filtered_members_query(
        search, grade, status_filter, membership_type_filter=membership_type_filter,
    ))
    members = result.scalars().all()

    office_by_member = await _office_by_member(db)

    ls_r = await db.execute(select(LodgeSettings).limit(1))
    lodge = ls_r.scalar_one_or_none()

    return templates.TemplateResponse(request, "pages/members/print.html", {
        "members": members,
        "office_by_member": office_by_member,
        "grade_label": _grade_label,
        "lodge": lodge,
        "generated_on": date.today().strftime("%d/%m/%Y"),
    })


# ── Fiche membre ──────────────────────────────────────────────────────────────

@router.get("/{member_id}", response_class=HTMLResponse)
async def member_detail(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx

    from sqlalchemy.orm import selectinload
    result = await db.execute(
        select(Member)
        .options(selectinload(Member.responsibilities))
        .where(Member.id == member_id)
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable")

    # Récupérer le compte utilisateur associé
    user_result = await db.execute(select(User).where(User.member_id == member_id))
    target_user = user_result.scalar_one_or_none()

    # Cotisation de l'année en cours (année fiscale/civile — masonic_year_id
    # sur MemberContribution est un champ legacy non fonctionnel, cf.
    # _legacy_masonic_year_id dans finance.py : ne jamais filtrer dessus)
    from sqlalchemy.orm import selectinload as _sil
    year_r = await db.execute(select(FiscalYear).where(FiscalYear.is_current == True).limit(1))
    current_year = year_r.scalar_one_or_none()
    member_contrib = None
    contrib_tier = None
    if current_year:
        cr = await db.execute(
            select(MemberContribution)
            .options(_sil(MemberContribution.payments), _sil(MemberContribution.quitus))
            .where(
                MemberContribution.member_id == member_id,
                MemberContribution.fiscal_year_id == current_year.id,
            )
        )
        member_contrib = cr.scalar_one_or_none()
        if member_contrib:
            tier_r = await db.execute(
                select(ContributionTier).where(ContributionTier.id == member_contrib.tier_id)
            )
            contrib_tier = tier_r.scalar_one_or_none()

    # Historique complet des cotisations (toutes années) — permet de voir en
    # un coup d'œil si un membre parti (démissionnaire/radié) est à jour ou
    # redevable envers la loge, utile en cas de demande de réintégration.
    hist_r = await db.execute(
        select(MemberContribution, FiscalYear.label)
        .options(_sil(MemberContribution.payments), _sil(MemberContribution.quitus))
        .join(FiscalYear, FiscalYear.id == MemberContribution.fiscal_year_id)
        .where(MemberContribution.member_id == member_id)
        .order_by(FiscalYear.start_date.desc())
    )
    contrib_history = [
        {"contrib": c, "year_label": lbl} for c, lbl in hist_r.all()
    ]
    total_remaining_all = sum(
        float(row["contrib"].amount_remaining) for row in contrib_history
        if row["contrib"].status not in (ContributionStatus.PAID, ContributionStatus.EXEMPT)
        and row["contrib"].amount_remaining > 0
    )

    # Libellé de l'office rituel (LodgeOffice) — plus précis que lodge_function
    office_r = await db.execute(select(LodgeOffice).where(LodgeOffice.member_id == target.id).limit(1))
    office = office_r.scalar_one_or_none()
    office_label = office.label if office else None

    # Audit consultation (si activé via /admin/confidentiality) — uniquement
    # quand on consulte la fiche d'un autre que soi
    if current_member and current_member.id != target.id:
        try:
            from app.services.confidentiality import maybe_audit_view
            await maybe_audit_view(
                db, actor_id=current_member.id,
                resource_type="member", resource_id=target.id,
                target_label=f"{target.last_name} {target.first_name}",
                request=request,
            )
        except Exception:
            pass

    return templates.TemplateResponse(request, "pages/members/detail.html", {
        "current_member": current_member,
        "current_user": user,
        "target": target,
        "target_user": target_user,
        "grade_label": _grade_label,
        "function_label": _function_label,
        "status_label": _status_label,
        "can_manage": can_manage_members(current_member) or user.is_admin,
        "can_see_finance": can_manage_finance(current_member) or user.is_admin,
        "can_see_pending": can_see_pending_members(current_member) or user.is_admin,
        "is_own_profile": target.id == current_member.id,
        "current_year": current_year,
        "member_contrib": member_contrib,
        "contrib_tier": contrib_tier,
        "ContributionStatus": ContributionStatus,
        "office_label": office_label,
        "contrib_history": contrib_history,
        "total_remaining_all": total_remaining_all,
        "imap_user": __import__('app.config', fromlist=['get_settings']).get_settings().imap_user or None,
    })


@router.post("/{member_id}/activate")
async def member_activate_now(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Active immédiatement un membre « à venir » (pas encore initié), sans
    attendre la bascule automatique du lendemain matin à la date
    d'initiation — ex : initiation avancée/confirmée plus tôt que prévu."""
    user, current_member = ctx
    if not (can_see_pending_members(current_member) or user.is_admin):
        raise HTTPException(status_code=403, detail="Accès refusé")

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(404)
    if target.status != MemberStatus.A_VENIR:
        return RedirectResponse(url=f"/members/{member_id}", status_code=303)

    target.status = MemberStatus.ACTIVE
    from app.services.audit import log_audit
    await log_audit(
        db, actor_id=current_member.id, action="MEMBER_ACTIVATE_NOW",
        target_type="member", target_id=target.id,
        target_label=f"{target.last_name} {target.first_name}",
        request=request,
    )
    await db.commit()
    return RedirectResponse(url=f"/members/{member_id}", status_code=303)


# ── Formulaire création ───────────────────────────────────────────────────────

@router.get("/new/form", response_class=HTMLResponse)
async def member_new_form(
    request: Request,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin):
        raise HTTPException(status_code=403, detail="Accès refusé")

    offices = await _get_offices(db)
    return templates.TemplateResponse(request, "pages/members/form.html", {
        "current_member": current_member,
        "current_user": user,
        "target": None,
        "offices": offices,
        "current_office_id": None,
        "MasonicGrade": MasonicGrade,
        "MembershipType": MembershipType,
        "MemberStatus": MemberStatus,
        "grade_label": _grade_label,
        "status_label": _status_label,
        "errors": {},
        "form_action": "/members/new/form",
        "is_new": True,
    })


@router.post("/new/form", response_class=HTMLResponse)
async def member_create(
    request: Request,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    last_name:      str = Form(...),
    first_name:     str = Form(...),
    email:          str = Form(...),
    civility:       str = Form(""),
    phone:          str = Form(""),
    masonic_grade:  str = Form("APPRENTI"),
    office_id:      str = Form(""),
    member_status:  str = Form("ACTIVE"),
    birth_date:     str = Form(""),
    initiation_date: str = Form(""),
    login:          str = Form(""),
    password:       str = Form(""),
    is_admin:       str = Form(""),
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin):
        raise HTTPException(status_code=403, detail="Accès refusé")

    errors = {}

    # Vérifier email unique
    existing = await db.execute(select(Member).where(Member.email == email))
    if existing.scalar_one_or_none():
        errors["email"] = "Cet email est déjà utilisé"

    if errors:
        offices = await _get_offices(db)
        return templates.TemplateResponse(request, "pages/members/form.html", {
            "current_member": current_member,
            "current_user": user,
            "target": None,
            "offices": offices,
            "current_office_id": int(office_id) if office_id.isdigit() else None,
            "MasonicGrade": MasonicGrade,
        "MembershipType": MembershipType,
            "MemberStatus": MemberStatus,
            "grade_label": _grade_label,
            "status_label": _status_label,
            "errors": errors,
            "form_action": "/members/new/form",
            "is_new": True,
            "form_data": {
                "last_name": last_name, "first_name": first_name,
                "email": email, "civility": civility, "phone": phone,
                "masonic_grade": masonic_grade,
                "member_status": member_status,
            },
        }, status_code=422)

    def parse_date(s: str):
        if s:
            try:
                return date.fromisoformat(s)
            except ValueError:
                return None
        return None

    new_member = Member(
        last_name=last_name.strip().upper(),
        first_name=first_name.strip().title(),
        email=email.strip().lower(),
        civility=civility or None,
        phone=phone or None,
        masonic_grade=MasonicGrade(masonic_grade),
        status=MemberStatus(member_status),
        birth_date=parse_date(birth_date),
        initiation_date=parse_date(initiation_date),
    )
    db.add(new_member)
    await db.flush()  # pour obtenir l'ID
    await _assign_office(db, new_member.id, int(office_id) if office_id.isdigit() else None)

    from app.services.member_folders import create_member_folder
    await create_member_folder(db, new_member)

    # Créer un compte utilisateur si login fourni
    if login.strip():
        new_user = User(
            member_id=new_member.id,
            login=login.strip().lower(),
            password_hash=hash_password(password or "changeme123"),
            is_active=True,
            is_admin=bool(is_admin) and user.is_admin,
        )
        db.add(new_user)

    await db.commit()
    return RedirectResponse(url=f"/members/{new_member.id}", status_code=302)


# ── Formulaire édition ────────────────────────────────────────────────────────

@router.get("/{member_id}/edit", response_class=HTMLResponse)
async def member_edit_form(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    # Peut éditer : admin, secrétaire/VM, ou son propre profil
    if not (can_manage_members(current_member) or user.is_admin or current_member.id == member_id):
        raise HTTPException(status_code=403, detail="Accès refusé")

    result = await db.execute(select(Member).where(Member.id == member_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable")

    user_result = await db.execute(select(User).where(User.member_id == member_id))
    target_user = user_result.scalar_one_or_none()

    offices = await _get_offices(db)
    current_office_id = await _current_office_id(db, member_id)
    return templates.TemplateResponse(request, "pages/members/form.html", {
        "current_member": current_member,
        "current_user": user,
        "target": target,
        "target_user": target_user,
        "offices": offices,
        "current_office_id": current_office_id,
        "MasonicGrade": MasonicGrade,
        "MembershipType": MembershipType,
        "MemberStatus": MemberStatus,
        "grade_label": _grade_label,
        "status_label": _status_label,
        "errors": {},
        "form_action": f"/members/{member_id}/edit",
        "is_new": False,
        "can_manage": can_manage_members(current_member) or user.is_admin,
    })


@router.post("/{member_id}/edit", response_class=HTMLResponse)
async def member_update(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    last_name:       str = Form(...),
    first_name:      str = Form(...),
    email:           str = Form(...),
    civility:        str = Form(""),
    phone:           str = Form(""),
    masonic_grade:    str = Form("APPRENTI"),
    membership_type:  str = Form("APPARTENANCE"),
    office_id:        str = Form(""),
    member_status:    str = Form("ACTIVE"),
    birth_date:       str = Form(""),
    initiation_date:       str = Form(""),
    companion_date:        str = Form(""),
    master_date:           str = Form(""),
    membership_start_date: str = Form(""),
    status_date:           str = Form(""),
    program_optin:         str = Form(""),
    pin_code:              str = Form(""),
    login:                 str = Form(""),
    password:              str = Form(""),
    is_admin:              str = Form(""),
    dietary_restrictions:  str = Form("NONE"),
    dietary_notes:         str = Form(""),
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin or current_member.id == member_id):
        raise HTTPException(status_code=403, detail="Accès refusé")

    result = await db.execute(select(Member).where(Member.id == member_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable")

    errors = {}
    # Vérifier email unique (sauf si inchangé)
    if email != target.email:
        existing = await db.execute(select(Member).where(Member.email == email, Member.id != member_id))
        if existing.scalar_one_or_none():
            errors["email"] = "Cet email est déjà utilisé"

    if errors:
        user_result = await db.execute(select(User).where(User.member_id == member_id))
        target_user = user_result.scalar_one_or_none()
        offices = await _get_offices(db)
        current_office_id = await _current_office_id(db, member_id)
        return templates.TemplateResponse(request, "pages/members/form.html", {
            "current_member": current_member,
            "current_user": user,
            "target": target,
            "target_user": target_user,
            "offices": offices,
            "current_office_id": current_office_id,
            "MasonicGrade": MasonicGrade,
        "MembershipType": MembershipType,
            "MemberStatus": MemberStatus,
            "grade_label": _grade_label,
            "status_label": _status_label,
            "errors": errors,
            "form_action": f"/members/{member_id}/edit",
            "is_new": False,
            "can_manage": can_manage_members(current_member) or user.is_admin,
        }, status_code=422)

    def parse_date(s: str):
        if s:
            try:
                return date.fromisoformat(s)
            except ValueError:
                return None
        return None

    # Mise à jour des champs
    target.last_name     = last_name.strip().upper()
    target.first_name    = first_name.strip().title()
    target.email         = email.strip().lower()
    target.civility      = civility or None
    target.phone         = phone or None
    target.program_optin = bool(program_optin)
    try:
        target.dietary_restrictions = DietaryRestriction(dietary_restrictions)
    except ValueError:
        target.dietary_restrictions = DietaryRestriction.NONE
    target.dietary_notes = dietary_notes.strip()[:300] or None

    is_own_profile = (current_member.id == member_id)

    # Le PIN agapes peut être changé par admin/VM/Secrétaire (pour n'importe
    # quel membre) ou par le membre lui-même, depuis son propre profil.
    if pin_code.strip() and (can_manage_members(current_member) or user.is_admin or is_own_profile):
        target.pin_code_hash = hash_password(pin_code.strip())

    # Seuls admin/VM/Secrétaire peuvent changer grade/statut/fonction
    if can_manage_members(current_member) or user.is_admin:
        prev_status = target.status
        prev_membership_type = target.membership_type
        target.masonic_grade          = MasonicGrade(masonic_grade)
        target.membership_type        = MembershipType(membership_type)
        target.status                 = MemberStatus(member_status)
        target.initiation_date        = parse_date(initiation_date)
        target.companion_date         = parse_date(companion_date)
        target.master_date            = parse_date(master_date)
        target.membership_start_date  = parse_date(membership_start_date)
        target.status_date            = parse_date(status_date)
        await _assign_office(db, member_id, int(office_id) if office_id.isdigit() else None)

        # Cohérence du parcours maçonnique : apprenti -> (qqs années) ->
        # compagnon -> (qqs années) -> maître. Une date de passage n'a de
        # sens que si le grade correspondant est bien atteint — on l'efface
        # sinon (ex : saisie/autofill malencontreuse sur un apprenti).
        if target.masonic_grade == MasonicGrade.APPRENTI:
            target.companion_date = None
            target.master_date = None
        elif target.masonic_grade == MasonicGrade.COMPAGNON:
            target.master_date = None

        leaving = {MemberStatus.RESIGNED, MemberStatus.STRUCK, MemberStatus.DECEASED}
        # Date de départ : n'a de sens que pour un statut de départ.
        if target.status not in leaving:
            target.status_date = None

        # Démission / radiation / décès → auto-remplir la date de départ si
        # absente. La cotisation de l'année en cours N'EST PAS exemptée
        # automatiquement : la loge applique la règle "capitation due en
        # année pleine" — le membre reste redevable de l'année de son départ
        # (à exempter manuellement au cas par cas si besoin réel).
        if target.status in leaving and prev_status not in leaving:
            if not target.status_date:
                target.status_date = date.today()
            from app.services.member_folders import move_member_folder_to_former
            await move_member_folder_to_former(db, target)

        # Rattrapage capitation Appartenance ↔ Affiliation : si le type
        # d'adhésion change, la cotisation de l'année courante (si pas encore
        # soldée) doit refléter le nouveau statut, sinon le bilan affiche un
        # écart de capitation fantôme (collecté/dû qui ne correspond plus à
        # la réalité du membre). Les cotisations déjà PAID/EXEMPT ne sont
        # jamais réécrites automatiquement (montant déjà encaissé/réglé).
        if target.membership_type != prev_membership_type:
            cur_year_r = await db.execute(select(FiscalYear).where(FiscalYear.is_current == True))
            cur_year = cur_year_r.scalar_one_or_none()
            if cur_year:
                contrib_r = await db.execute(
                    select(MemberContribution).where(
                        MemberContribution.member_id == member_id,
                        MemberContribution.fiscal_year_id == cur_year.id,
                        MemberContribution.status.in_([ContributionStatus.PENDING, ContributionStatus.PARTIAL]),
                    )
                )
                contrib = contrib_r.scalar_one_or_none()
                if contrib:
                    cfg_r = await db.execute(
                        select(ContributionConfig).where(ContributionConfig.fiscal_year_id == cur_year.id)
                    )
                    cfg = cfg_r.scalar_one_or_none()
                    if cfg:
                        full_capitation = float(cfg.national_capitation_rate) + float(cfg.regional_capitation_rate)
                        new_cap = 0.0 if target.membership_type == MembershipType.AFFILIATION else full_capitation
                        contrib.capitation_amount = new_cap
                        contrib.total_amount = float(contrib.base_amount) + new_cap

    target.birth_date = parse_date(birth_date)

    # Mise à jour login (admin ou propre profil) + is_admin (admin uniquement)
    if login.strip() and (user.is_admin or is_own_profile):
        user_result = await db.execute(select(User).where(User.member_id == member_id))
        target_user = user_result.scalar_one_or_none()
        if target_user:
            new_login = login.strip().lower()
            if new_login != target_user.login:
                existing = await db.execute(select(User).where(User.login == new_login))
                if not existing.scalar_one_or_none():
                    target_user.login = new_login
            if user.is_admin:
                target_user.is_admin = bool(is_admin)
        elif (user.is_admin or can_manage_members(current_member)) and target.status == MemberStatus.ACTIVE:
            # Pas encore de compte (ex: membre « à venir » qu'on vient
            # d'activer) — en créer un, comme à la création du membre.
            # Jamais pour un membre encore A_VENIR (pas encore initié) :
            # le formulaire ne propose d'ailleurs pas les champs dans ce cas.
            new_login = login.strip().lower()
            existing = await db.execute(select(User).where(User.login == new_login))
            if not existing.scalar_one_or_none():
                db.add(User(
                    member_id=member_id,
                    login=new_login,
                    password_hash=hash_password(password or "changeme123"),
                    is_active=True,
                    is_admin=bool(is_admin) and user.is_admin,
                ))

    await db.commit()
    return RedirectResponse(url=f"/members/{member_id}", status_code=302)


# ── Photo de profil ────────────────────────────────────────────────────────

AVATAR_UPLOAD_DIR = Path("app/static/uploads/avatars")
AVATAR_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
AVATAR_MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 Mo — avant recompression
AVATAR_ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
AVATAR_SIZE_PX = 400  # carré — assez grand pour la photo de fiche, confortable partout ailleurs


@router.post("/{member_id}/photo", response_class=HTMLResponse)
async def member_photo_upload(
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    photo: Annotated[UploadFile, File()],
):
    """Photo de profil — soi-même, ou n'importe quel membre pour un admin/
    officier habilité à gérer les fiches (même droit que l'édition complète,
    cf. member_edit_form/member_update)."""
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin or current_member.id == member_id):
        raise HTTPException(status_code=403, detail="Accès refusé")

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable")

    ext = Path(photo.filename or "").suffix.lower()
    if ext not in AVATAR_ALLOWED_EXTENSIONS:
        raise HTTPException(400, "Format d'image non accepté (jpg, png, webp, heic).")
    content = await photo.read()
    if len(content) > AVATAR_MAX_FILE_SIZE:
        raise HTTPException(400, f"Image trop lourde (plus de {AVATAR_MAX_FILE_SIZE // (1024 * 1024)} Mo).")

    # Recadrage carré centré + recompression — taille et poids homogènes
    # quelle que soit la photo d'origine (les portables produisent des
    # photos de plusieurs Mo, inutiles à stocker telles quelles pour un
    # avatar affiché en rond de quelques dizaines de pixels).
    from io import BytesIO
    from PIL import Image, ImageOps
    try:
        img = Image.open(BytesIO(content))
        img = ImageOps.exif_transpose(img)  # respecte l'orientation EXIF (photos prises au tél.)
        img = img.convert("RGB")
    except Exception:
        raise HTTPException(400, "Fichier image illisible.")

    w, h = img.size
    side = min(w, h)
    left, top = (w - side) // 2, (h - side) // 2
    img = img.crop((left, top, left + side, top + side)).resize((AVATAR_SIZE_PX, AVATAR_SIZE_PX), Image.LANCZOS)

    stored_name = f"{member_id}_{uuid.uuid4().hex}.jpg"
    out_path = AVATAR_UPLOAD_DIR / stored_name
    img.save(out_path, "JPEG", quality=85)

    # Nettoyage de l'ancienne photo, si elle vient bien de ce dossier
    # (jamais si photo_url pointe ailleurs — import historique, lien externe…)
    if target.photo_url and target.photo_url.startswith("/static/uploads/avatars/"):
        old_path = Path("app" + target.photo_url)
        old_path.unlink(missing_ok=True)

    target.photo_url = f"/static/uploads/avatars/{stored_name}"
    await db.commit()
    return RedirectResponse(url=f"/members/{member_id}", status_code=302)


@router.post("/{member_id}/photo/remove", response_class=HTMLResponse)
async def member_photo_remove(
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin or current_member.id == member_id):
        raise HTTPException(status_code=403, detail="Accès refusé")

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(status_code=404, detail="Membre introuvable")

    if target.photo_url and target.photo_url.startswith("/static/uploads/avatars/"):
        Path("app" + target.photo_url).unlink(missing_ok=True)
    target.photo_url = None
    await db.commit()
    return RedirectResponse(url=f"/members/{member_id}", status_code=302)


# ── Reset mot de passe (admin) ────────────────────────────────────────────────

@router.post("/{member_id}/reset-password", response_class=HTMLResponse)
async def reset_member_password(
    member_id: int,
    request: Request,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user, current_member = ctx
    if not user.is_admin:
        raise HTTPException(status_code=403)

    if new_password != confirm_password:
        return RedirectResponse(
            url=f"/members/{member_id}/edit?pwd_error=mismatch",
            status_code=302,
        )
    if len(new_password) < 8:
        return RedirectResponse(
            url=f"/members/{member_id}/edit?pwd_error=tooshort",
            status_code=302,
        )

    user_result = await db.execute(select(User).where(User.member_id == member_id))
    target_user = user_result.scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="Ce membre n'a pas de compte")

    target_user.password_hash = hash_password(new_password)
    await db.commit()

    return RedirectResponse(url=f"/members/{member_id}/edit?pwd_ok=1", status_code=302)


# ── Activation / Désactivation du compte ──────────────────────────────────────

@router.post("/{member_id}/toggle-user", response_class=HTMLResponse)
async def toggle_user_account(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not user.is_admin:
        raise HTTPException(status_code=403)

    user_result = await db.execute(select(User).where(User.member_id == member_id))
    target_user = user_result.scalar_one_or_none()
    if target_user:
        # Même garde-fou que /admin/users/{id}/toggle-active : sans lui, un
        # admin peut se désactiver lui-même depuis sa propre fiche membre (pas
        # seulement depuis la liste des comptes) et se retrouver bloqué hors
        # de l'application, is_active étant revérifié à chaque requête — un
        # verrouillage dont il ne peut plus se sortir seul.
        if target_user.id == user.id:
            raise HTTPException(status_code=400, detail="Vous ne pouvez pas désactiver votre propre compte")
        target_user.is_active = not target_user.is_active
        await db.commit()

    return RedirectResponse(url=f"/members/{member_id}", status_code=302)


# ── Import d'emails externes par transfert (jeton personnel) ──────────────────

def _can_manage_email_import(user, current_member: Member, target_id: int) -> bool:
    """Le membre lui-même, ou un manageur/admin, peut activer/régénérer son
    adresse de transfert — jamais un tiers quelconque."""
    return current_member.id == target_id or can_manage_members(current_member) or user.is_admin


@router.post("/{member_id}/email-import/toggle", response_class=HTMLResponse)
async def toggle_email_import(
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    enable: Annotated[str, Form()] = "1",
):
    user, current_member = ctx
    if not _can_manage_email_import(user, current_member, member_id):
        raise HTTPException(status_code=403)

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(status_code=404)

    target.email_import_enabled = enable == "1"
    if target.email_import_enabled and not target.email_import_token:
        import secrets
        # Hexadécimal minuscule uniquement (pas token_urlsafe, qui mélange
        # majuscules/minuscules) : certains clients mail ou étapes du
        # routage normalisent l'adresse "+jeton" en minuscules, ce qui
        # créait un second dossier IMAP orphelin pour un jeton à casse
        # mixte. Un jeton déjà en minuscules élimine le problème à la
        # source pour les nouvelles activations.
        target.email_import_token = secrets.token_hex(8)
    await db.commit()

    return RedirectResponse(url=f"/members/{member_id}", status_code=302)


@router.post("/{member_id}/email-import/regenerate", response_class=HTMLResponse)
async def regenerate_email_import_token(
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Invalide l'ancienne adresse de transfert et en génère une nouvelle —
    à utiliser si le jeton a pu être divulgué."""
    user, current_member = ctx
    if not _can_manage_email_import(user, current_member, member_id):
        raise HTTPException(status_code=403)

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(status_code=404)

    import secrets
    target.email_import_token = secrets.token_hex(8)  # hex minuscule — cf. toggle_email_import
    await db.commit()

    return RedirectResponse(url=f"/members/{member_id}", status_code=302)


# ── Récupération 2FA (membre bloqué ayant perdu son authenticator) ────────────

@router.post("/{member_id}/reset-2fa", response_class=HTMLResponse)
async def reset_member_2fa(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not user.is_admin:
        raise HTTPException(status_code=403)

    user_result = await db.execute(select(User).where(User.member_id == member_id))
    target_user = user_result.scalar_one_or_none()
    if target_user and target_user.totp_enabled:
        target_user.totp_enabled = False
        target_user.totp_secret = None
        await db.commit()
        try:
            from app.services.audit import log_audit
            await log_audit(
                db, actor_id=current_member.id, action="RESET_2FA",
                target_type="member", target_id=member_id,
                request=request, commit=True,
            )
        except Exception:
            pass

    return RedirectResponse(url=f"/members/{member_id}?_msg=2fa_reset", status_code=302)


# ── Envoi des identifiants par email (superadmin) ─────────────────────────────

@router.post("/{member_id}/send-credentials")
async def send_credentials(
    member_id: int,
    request: Request,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    temp_password: str = Form(...),
):
    user, current_member = ctx
    if not user.is_admin:
        raise HTTPException(status_code=403)

    target = await db.get(Member, member_id)
    if not target:
        raise HTTPException(status_code=404)

    # Jamais d'identifiants envoyés à un membre « à venir » (pas encore
    # initié) — même garde-fou que admin_invitation_send.
    if target.status != MemberStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Ce membre n'est pas actif")

    user_result = await db.execute(select(User).where(User.member_id == member_id))
    target_user = user_result.scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=400, detail="Ce membre n'a pas de compte")

    if not target.email:
        raise HTTPException(status_code=400, detail="Ce membre n'a pas d'adresse email")

    # Mise à jour du mot de passe
    from app.dependencies import hash_password
    target_user.password_hash = hash_password(temp_password)
    await db.commit()

    # Envoi de l'email
    from app.config import get_settings
    from app.services.email import _send_raw
    from app.services.member_access import build_guide_pdf
    from app.services.masonic_year import get_current_masonic_year_label
    settings = get_settings()
    portal_url = settings.portal_url.rstrip("/") or f"https://{settings.lodge_domain}"
    bureau_year = await get_current_masonic_year_label(db)
    guide_pdf = build_guide_pdf(settings.lodge_name, portal_url, bureau_year)

    subject = f"[{settings.lodge_name}] Vos identifiants de connexion"
    text_body = f"""Bonjour {target.first_name} {target.last_name},

Votre compte sur le Portail {settings.lodge_name} a été créé (ou mis à jour).

Vos identifiants de connexion :
  Identifiant : {target_user.login}
  Mot de passe temporaire : {temp_password}

(Attention, l'identifiant n'est PAS votre adresse email — c'est un identifiant du
type "prenom.nom" propre au portail. Vous pouvez aussi vous connecter directement
avec votre adresse email {target.email}, les deux fonctionnent.)

Connectez-vous ici : {portal_url}

⚠ Pour votre sécurité, changez votre mot de passe dès votre première connexion :
  → Menu profil → "Modifier mon profil" → section Compte d'accès
  → Ou directement : {portal_url}/auth/password

Vous trouverez ci-joint un petit guide d'utilisation du portail (identifiant/mot de passe,
FAQ, et comment activer la double authentification si vous le souhaitez) — également
consultable en ligne sur {portal_url}/guide et {portal_url}/faq.

Cordialement,
L'administration du Portail"""

    html_body = f"""<p>Bonjour {target.first_name} {target.last_name},</p>
<p>Votre compte sur le Portail <strong>{settings.lodge_name}</strong> a été créé (ou mis à jour).</p>
<table style="border:1px solid #ddd;padding:12px;border-radius:8px;background:#f9f9f9">
  <tr><td><strong>Identifiant</strong></td><td>{target_user.login}</td></tr>
  <tr><td><strong>Mot de passe temporaire</strong></td><td>{temp_password}</td></tr>
</table>
<p style="color:#6b7280;font-size:13px;">⚠ L'identifiant ci-dessus n'est <strong>pas votre adresse email</strong> : c'est un
identifiant propre au portail, du type « prenom.nom ». Vous pouvez aussi vous connecter directement avec votre adresse email
<strong>{target.email}</strong> — les deux fonctionnent.</p>
<p><a href="{portal_url}" style="background:#2c7a7b;color:white;padding:10px 20px;border-radius:6px;text-decoration:none;display:inline-block;margin:12px 0">
  Se connecter au portail →
</a></p>
<p style="color:#e53e3e">⚠ Changez votre mot de passe dès votre première connexion via Menu profil → Compte d'accès.</p>
<p>Vous trouverez ci-joint un petit <strong>guide d'utilisation du portail</strong> (identifiant/mot de passe,
FAQ, et comment activer la <strong>double authentification</strong> si vous le souhaitez) — également consultable
en ligne sur <a href="{portal_url}/guide">{portal_url}/guide</a> et <a href="{portal_url}/faq">{portal_url}/faq</a>.</p>
<hr><p style="color:#888;font-size:12px">Portail {settings.lodge_name}</p>"""

    try:
        await _send_raw(
            to=target.email,
            subject=subject,
            html=html_body,
            text=text_body,
            attachments=[("guide-utilisateur-portail.pdf", guide_pdf, "application/pdf")],
            recipient_type="MEMBER",
        )
        return RedirectResponse(
            url=f"/members/{member_id}/edit?credentials_sent=1",
            status_code=302
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur envoi email : {e}")


# ── Responsabilités ───────────────────────────────────────────────────────────

@router.get("/{member_id}/responsibilities", response_class=HTMLResponse)
async def responsibilities_page(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin or current_member.id == member_id):
        raise HTTPException(status_code=403)

    result = await db.execute(select(Member).where(Member.id == member_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404)

    # Charger les responsabilités avec l'année maçonnique
    resp_result = await db.execute(
        select(MemberResponsibility)
        .where(MemberResponsibility.member_id == member_id)
        .order_by(MemberResponsibility.is_active.desc(), MemberResponsibility.type)
    )
    responsibilities = resp_result.scalars().all()

    # Années maçonniques pour le sélecteur
    years_result = await db.execute(
        select(MasonicYear).order_by(MasonicYear.start_date.desc())
    )
    years = years_result.scalars().all()
    current_year = next((y for y in years if y.is_current), years[0] if years else None)

    # Commissions existantes
    groups_result = await db.execute(
        select(Group).where(Group.type == GroupType.COMMISSION).order_by(Group.name)
    )
    commissions = groups_result.scalars().all()

    return templates.TemplateResponse(request, "pages/members/responsibilities.html", {
        "current_member": current_member,
        "current_user": user,
        "target": target,
        "responsibilities": responsibilities,
        "years": years,
        "current_year": current_year,
        "commissions": commissions,
        "ResponsibilityType": ResponsibilityType,
        "RoleQualifier": RoleQualifier,
        "LodgeFunction": LodgeFunction,
        "responsibility_label": _responsibility_label,
        "qualifier_label": _qualifier_label,
        "function_label": _function_label,
        "can_manage": can_manage_members(current_member) or user.is_admin,
    })


@router.post("/{member_id}/responsibilities/add", response_class=HTMLResponse)
async def responsibility_add(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    resp_type:       str = Form(...),
    qualifier:       str = Form(""),
    label:           str = Form(...),
    lodge_function:  str = Form(""),
    group_id:        str = Form(""),
    masonic_year_id: str = Form(""),
    start_date:      str = Form(""),
    end_date:        str = Form(""),
    notes:           str = Form(""),
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin):
        raise HTTPException(status_code=403)

    def parse_date(s: str):
        if s:
            try:
                return date.fromisoformat(s)
            except ValueError:
                return None
        return None

    resp = MemberResponsibility(
        member_id=member_id,
        type=ResponsibilityType(resp_type),
        qualifier=RoleQualifier(qualifier) if qualifier else None,
        label=label.strip(),
        lodge_function=LodgeFunction(lodge_function) if lodge_function else None,
        group_id=int(group_id) if group_id else None,
        masonic_year_id=int(masonic_year_id) if masonic_year_id else None,
        start_date=parse_date(start_date),
        end_date=parse_date(end_date),
        notes=notes or None,
        is_active=True,
    )
    db.add(resp)
    await db.commit()
    return RedirectResponse(url=f"/members/{member_id}/responsibilities", status_code=302)


@router.post("/{member_id}/responsibilities/{resp_id}/toggle", response_class=HTMLResponse)
async def responsibility_toggle(
    request: Request,
    member_id: int,
    resp_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin):
        raise HTTPException(status_code=403)

    result = await db.execute(
        select(MemberResponsibility).where(
            MemberResponsibility.id == resp_id,
            MemberResponsibility.member_id == member_id,
        )
    )
    resp = result.scalar_one_or_none()
    if resp:
        resp.is_active = not resp.is_active
        await db.commit()

    return RedirectResponse(url=f"/members/{member_id}/responsibilities", status_code=302)


@router.post("/{member_id}/responsibilities/{resp_id}/delete", response_class=HTMLResponse)
async def responsibility_delete(
    request: Request,
    member_id: int,
    resp_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not (can_manage_members(current_member) or user.is_admin):
        raise HTTPException(status_code=403)

    result = await db.execute(
        select(MemberResponsibility).where(
            MemberResponsibility.id == resp_id,
            MemberResponsibility.member_id == member_id,
        )
    )
    resp = result.scalar_one_or_none()
    if resp:
        await db.delete(resp)
        await db.commit()

    return RedirectResponse(url=f"/members/{member_id}/responsibilities", status_code=302)


@router.post("/{member_id}/delete")
async def member_delete(
    request: Request,
    member_id: int,
    ctx: Annotated[tuple, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    user, current_member = ctx
    if not ((current_member and can_manage_members(current_member)) or user.is_admin):
        raise HTTPException(status_code=403)

    result = await db.execute(select(Member).where(Member.id == member_id))
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404)

    if current_member and current_member.id == member_id:
        raise HTTPException(status_code=400, detail="Impossible de supprimer votre propre compte.")

    # Delete User account
    u_result = await db.execute(select(User).where(User.member_id == member_id))
    u = u_result.scalar_one_or_none()
    if u:
        await db.delete(u)

    # Delete payments, quitus, then contributions
    from app.models.finance import Payment, Quitus
    c_result = await db.execute(
        select(MemberContribution).where(MemberContribution.member_id == member_id)
    )
    for c in c_result.scalars().all():
        q_result = await db.execute(
            select(Quitus).where(Quitus.contribution_id == c.id)
        )
        for q in q_result.scalars().all():
            await db.delete(q)
        p_result = await db.execute(
            select(Payment).where(Payment.member_contribution_id == c.id)
        )
        for p in p_result.scalars().all():
            await db.delete(p)
        await db.flush()
        await db.delete(c)

    # Delete responsibilities
    r_result = await db.execute(
        select(MemberResponsibility).where(MemberResponsibility.member_id == member_id)
    )
    for r in r_result.scalars().all():
        await db.delete(r)

    # Nullify nullable FK references in lodge offices
    from app.models.lodge import LodgeOffice
    off_result = await db.execute(
        select(LodgeOffice).where(LodgeOffice.member_id == member_id)
    )
    for off in off_result.scalars().all():
        off.member_id = None

    await db.flush()
    await db.delete(target)
    await db.commit()

    return RedirectResponse(url="/members/", status_code=303)
