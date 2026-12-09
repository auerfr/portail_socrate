"""Service — promotion automatique des membres « à venir ».

Un membre au statut A_VENIR (pas encore initié) ne compte nulle part comme
actif : pas de présence attendue, pas de mail/mailing, pas de cotisation due
(cf. member_active_now_condition / member_liable_for_year_condition dans
app/models/identity.py, qui fonctionnent en liste blanche sur ACTIVE). Une
fois sa date d'initiation atteinte, il doit redevenir ACTIVE — sans quoi il
resterait indéfiniment exclu de tout, alors qu'il a bien été reçu.
"""
import asyncio
import datetime as _dt
import logging
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.identity import Member, MemberStatus
from app.services.audit import log_audit

logger = logging.getLogger(__name__)


async def promote_initiated_members(db: AsyncSession) -> list[Member]:
    """Repasse en ACTIVE tout membre A_VENIR dont la date d'initiation est
    atteinte. Commit si au moins un membre est promu. Retourne la liste des
    membres promus (pour log/notification éventuelle de l'appelant)."""
    r = await db.execute(
        select(Member).where(
            Member.status == MemberStatus.A_VENIR,
            Member.initiation_date.isnot(None),
            Member.initiation_date <= date.today(),
        )
    )
    promoted = list(r.scalars().all())
    for m in promoted:
        m.status = MemberStatus.ACTIVE
        await log_audit(
            db, actor_id=None, action="MEMBER_AUTO_ACTIVATED",
            target_type="member", target_id=m.id,
            target_label=f"{m.last_name} {m.first_name}",
            details=f"Initié le {m.initiation_date.strftime('%d/%m/%Y')} — passage automatique en Actif",
        )
    if promoted:
        await db.commit()
    return promoted


async def daily_member_promotion_loop():
    """Boucle asyncio : chaque jour à ~7h05, active les membres « à venir »
    dont la date d'initiation est atteinte (même patron que
    daily_anniversary_loop — cf. app/services/anniversaires.py)."""

    async def _sleep_until_705():
        now = _dt.datetime.now()
        next_run = now.replace(hour=7, minute=5, second=0, microsecond=0)
        if now >= next_run:
            next_run += _dt.timedelta(days=1)
        wait = (next_run - now).total_seconds()
        logger.info("Prochaine vérification des initiations dans %.0f s (%s)", wait, next_run.strftime("%d/%m %H:%M"))
        await asyncio.sleep(wait)

    await asyncio.sleep(30)  # petit délai au démarrage
    while True:
        await _sleep_until_705()
        try:
            async with AsyncSessionLocal() as db:
                promoted = await promote_initiated_members(db)
                if promoted:
                    logger.info("Membres activés automatiquement : %s", ", ".join(m.last_name for m in promoted))
        except Exception:
            logger.exception("Erreur dans daily_member_promotion_loop")
