"""Domaine 1 — Identité & Accès"""
import enum
from datetime import datetime, date as date_type

# Allumage des feux de la loge : les membres entrés ce jour-là sont fondateurs
LODGE_FOUNDING_DATE = date_type(2022, 12, 21)
from typing import Optional
from sqlalchemy import String, Enum, Boolean, DateTime, Date, Integer, ForeignKey, Text, UniqueConstraint, func, or_, and_
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base
from app.models.meetings import DietaryRestriction


class MembershipType(str, enum.Enum):
    APPARTENANCE = "APPARTENANCE"  # Membre plein : part asso + capitation nationale + part régionale
    AFFILIATION  = "AFFILIATION"   # Affilié : part associative seulement


class MasonicGrade(str, enum.Enum):
    APPRENTI  = "APPRENTI"
    COMPAGNON = "COMPAGNON"
    MAITRE    = "MAITRE"


class MemberStatus(str, enum.Enum):
    ACTIVE   = "ACTIVE"
    A_VENIR  = "A_VENIR"  # pas encore initié — pas de compte, pas de mail, pas de présence attendue
    LEAVE    = "LEAVE"
    RESIGNED = "RESIGNED"
    STRUCK   = "STRUCK"
    DECEASED = "DECEASED"


class LodgeFunction(str, enum.Enum):
    """Offices rituels de la loge — un frère peut en cumuler plusieurs."""
    VM                = "VM"
    PREMIER_S         = "PREMIER_S"
    SECOND_S          = "SECOND_S"
    ORATEUR           = "ORATEUR"
    SECRETAIRE        = "SECRETAIRE"
    TRESORIER         = "TRESORIER"
    EXPERT            = "EXPERT"
    MAITRE_CEREMONIES  = "MAITRE_CEREMONIES"
    HARMONISTE        = "HARMONISTE"       # Maître Harmoniste ← ajout
    HOSPITALIER       = "HOSPITALIER"
    TUILEUR           = "TUILEUR"
    ARCHITECTE        = "ARCHITECTE"
    MAITRE_BANQUETS   = "MAITRE_BANQUETS"
    FRERE             = "FRERE"            # Pas d'office particulier


class ResponsibilityType(str, enum.Enum):
    """
    Catégorie de responsabilité complémentaire.

    OFFICE_SECOND      → un frère cumule deux offices rituels (ex: VM qui assure
                         l'intérim de l'Architecte)
    DELEGUE_CONVENT    → délégué au Convent (1 titulaire + 2 suppléants)
    DELEGUE_CONGRES    → délégué au Congrès (1 titulaire + 2 suppléants)
    WEBMESTRE          → responsable du site web / outils numériques
    CORRESPONDANT_NUM  → correspondant numérique (interlocuteur obédience)
    COMMISSION         → membre d'une commission de la loge (Finance, Solidarité…)
    OTHER              → toute autre responsabilité libre
    """
    OFFICE_SECOND      = "OFFICE_SECOND"
    DELEGUE_CONVENT    = "DELEGUE_CONVENT"
    DELEGUE_CONGRES    = "DELEGUE_CONGRES"
    WEBMESTRE          = "WEBMESTRE"
    CORRESPONDANT_NUM  = "CORRESPONDANT_NUM"
    COMMISSION         = "COMMISSION"
    OTHER              = "OTHER"


class RoleQualifier(str, enum.Enum):
    """
    Précise le rang au sein d'un mandat.
    Utilisé principalement pour les délégations et les commissions.
    """
    TITULAIRE   = "TITULAIRE"    # Délégué titulaire
    SUPPLEANT_1 = "SUPPLEANT_1"  # 1er suppléant
    SUPPLEANT_2 = "SUPPLEANT_2"  # 2e suppléant
    PRESIDENT   = "PRESIDENT"    # Président de commission
    MEMBRE      = "MEMBRE"       # Membre de commission (défaut)


class GroupType(str, enum.Enum):
    GRADE       = "GRADE"
    FUNCTION    = "FUNCTION"
    COMMISSION  = "COMMISSION"
    STATIC      = "STATIC"
    CPANEL_LIST = "CPANEL_LIST"


class AccessLevel(str, enum.Enum):
    READ    = "READ"
    COMMENT = "COMMENT"
    WRITE   = "WRITE"
    ADMIN   = "ADMIN"


class PrincipalType(str, enum.Enum):
    MEMBER   = "MEMBER"
    GROUP    = "GROUP"
    GRADE    = "GRADE"
    FUNCTION = "FUNCTION"


class ResourceType(str, enum.Enum):
    DOC_SPACE   = "DOC_SPACE"
    DOC_FOLDER  = "DOC_FOLDER"
    DOCUMENT    = "DOCUMENT"
    CHANNEL     = "CHANNEL"
    FORUM_THEME = "FORUM_THEME"


class Member(Base):
    __tablename__ = "members"

    id: Mapped[int] = mapped_column(primary_key=True)
    civility: Mapped[Optional[str]]        = mapped_column(String(10))
    last_name: Mapped[str]                 = mapped_column(String(100), index=True)
    first_name: Mapped[str]                = mapped_column(String(100))
    email: Mapped[str]                     = mapped_column(String(200), unique=True, index=True)
    phone: Mapped[Optional[str]]           = mapped_column(String(30))
    birth_date: Mapped[Optional[datetime]] = mapped_column(Date)
    photo_url: Mapped[Optional[str]]       = mapped_column(String(500))

    membership_type: Mapped[MembershipType] = mapped_column(
        Enum(MembershipType), default=MembershipType.APPARTENANCE
    )

    masonic_grade: Mapped[MasonicGrade] = mapped_column(
        Enum(MasonicGrade), default=MasonicGrade.APPRENTI, index=True
    )
    status: Mapped[MemberStatus] = mapped_column(
        Enum(MemberStatus), default=MemberStatus.ACTIVE, index=True
    )
    membership_start_date: Mapped[Optional[datetime]] = mapped_column(Date)  # date d'entrée/affiliation
    status_date: Mapped[Optional[datetime]]           = mapped_column(Date)  # date de départ (démission, radiation…)
    initiation_date: Mapped[Optional[datetime]]   = mapped_column(Date)
    companion_date: Mapped[Optional[datetime]]  = mapped_column(Date)
    master_date: Mapped[Optional[datetime]]     = mapped_column(Date)

    # Fonction principale (titre affiché dans le tableau de la loge)
    lodge_function: Mapped[LodgeFunction] = mapped_column(
        Enum(LodgeFunction), default=LodgeFunction.FRERE
    )
    function_start_date: Mapped[Optional[datetime]] = mapped_column(Date)
    function_end_date: Mapped[Optional[datetime]]   = mapped_column(Date)

    pin_code_hash: Mapped[Optional[str]] = mapped_column(String(200))
    program_optin: Mapped[bool]          = mapped_column(Boolean, default=True)
    # Régime alimentaire par défaut (végétarien, sans porc…) — pré-remplit
    # l'inscription aux agapes de chaque tenue, modifiable au cas par cas.
    dietary_restrictions: Mapped[DietaryRestriction] = mapped_column(
        Enum(DietaryRestriction), default=DietaryRestriction.NONE
    )
    # Précisions libres sur le régime (ex : "sans alcool" même cuisiné dans
    # une sauce, ou au contraire alcool cuisiné toléré) — la case à cocher
    # seule ne dit pas ce niveau de nuance au Maître des Banquets.
    dietary_notes: Mapped[Optional[str]] = mapped_column(String(300))
    # Notifications email : True = reçoit un email à chaque message reçu sur le portail
    email_notifications: Mapped[bool]   = mapped_column(Boolean, default=True)
    # Présence — dernière activité authentifiée sur le portail (battement, cf. app/dependencies.py)
    last_activity_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    # Centre de notifications — dernière ouverture de la cloche (cf. app/services/notifications.py)
    notifications_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # Préférences par catégorie pour la cloche de notifications (True = affiché)
    notif_messages: Mapped[bool] = mapped_column(Boolean, default=True)
    notif_planches: Mapped[bool] = mapped_column(Boolean, default=True)
    notif_polls: Mapped[bool]    = mapped_column(Boolean, default=True)
    notif_forum: Mapped[bool]    = mapped_column(Boolean, default=True)

    # Import d'emails externes par transfert — chaque membre peut activer une
    # adresse de transfert personnelle (jeton imprévisible) pour faire
    # suivre un email reçu sur sa messagerie personnelle vers ses Messages
    # du portail, pièce jointe comprise (cf. app/services/planche_importer.py).
    email_import_token: Mapped[Optional[str]]   = mapped_column(String(64), unique=True, nullable=True)
    email_import_enabled: Mapped[bool]          = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    # Relations
    user: Mapped[Optional["User"]]                       = relationship(back_populates="member", uselist=False)
    group_memberships: Mapped[list["GroupMember"]]       = relationship(back_populates="member")
    responsibilities: Mapped[list["MemberResponsibility"]] = relationship(
        back_populates="member",
        order_by="MemberResponsibility.type",
        cascade="all, delete-orphan",
    )

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def is_active(self) -> bool:
        return self.status == MemberStatus.ACTIVE

    @property
    def is_founder(self) -> bool:
        """Membre fondateur : entré à l'allumage des feux (même parti depuis)."""
        return self.membership_start_date == LODGE_FOUNDING_DATE

    @property
    def active_responsibilities(self) -> list["MemberResponsibility"]:
        return [r for r in self.responsibilities if r.is_active]


# Statuts de départ : un membre y reste rattaché tant que sa date de départ
# (status_date) n'est pas encore dépassée, et redevable de la capitation pour
# l'année civile où le départ intervient (règle de la loge : capitation due
# en année pleine, quel que soit le mois de départ).
_LEAVING_STATUSES = (MemberStatus.RESIGNED, MemberStatus.STRUCK, MemberStatus.DECEASED)


def member_active_now_condition(as_of: date_type | None = None):
    """Condition SQLAlchemy : membre actif à la date as_of (aujourd'hui par
    défaut) — y compris un départ déjà enregistré (démission/radiation/décès)
    dont la date n'était pas encore atteinte à cette date-là, donc encore
    actif à ce moment. Avec as_of = date d'une tenue passée, permet de savoir
    qui était membre ce jour-là (ex : feuille d'émargement)."""
    ref = as_of or date_type.today()
    return or_(
        Member.status == MemberStatus.ACTIVE,
        and_(
            Member.status.in_(_LEAVING_STATUSES),
            Member.status_date.isnot(None),
            Member.status_date > ref,
        ),
    )


def member_liable_for_year_condition(year_start: date_type):
    """Condition SQLAlchemy : membre redevable de la capitation pour l'année
    civile commençant à year_start — actif, ou parti pendant/après cette
    année (donc présent au moins une partie de l'année, capitation due en
    année pleine). Un membre parti AVANT le début de cette année n'apparaît
    plus (mais reste consultable via sa fiche pour l'historique/les
    éventuels arriérés en cas de réintégration)."""
    return or_(
        Member.status == MemberStatus.ACTIVE,
        and_(
            Member.status.in_(_LEAVING_STATUSES),
            or_(Member.status_date.is_(None), Member.status_date >= year_start),
        ),
    )


class MemberResponsibility(Base):
    """
    Responsabilités complémentaires d'un frère :
    - Office rituel cumulé (ex: VM + Expert par intérim)
    - Délégation au Congrès ou au Convent
    - Membre d'une commission de la loge
    - Toute autre responsabilité
    Un frère peut en avoir autant qu'il veut.
    """
    __tablename__ = "member_responsibilities"

    id: Mapped[int]        = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(
        ForeignKey("members.id", ondelete="CASCADE"), index=True
    )
    masonic_year_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("masonic_years.id"), index=True
    )

    type: Mapped[ResponsibilityType] = mapped_column(Enum(ResponsibilityType))

    # Rang dans le mandat (titulaire / suppléant 1 / suppléant 2 / membre / président)
    qualifier: Mapped[Optional[RoleQualifier]] = mapped_column(
        Enum(RoleQualifier), nullable=True
    )

    # Label libre — ex: "Convent GLNF 6026", "Commission Finances"
    label: Mapped[str] = mapped_column(String(300))

    # Si office cumulé : quel office ?
    lodge_function: Mapped[Optional[LodgeFunction]] = mapped_column(Enum(LodgeFunction))

    # Si commission : lien vers le groupe (Group.type == COMMISSION)
    group_id: Mapped[Optional[int]] = mapped_column(ForeignKey("groups.id"), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    start_date: Mapped[Optional[date_type]] = mapped_column(Date)
    end_date: Mapped[Optional[date_type]]   = mapped_column(Date)
    notes: Mapped[Optional[str]]            = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    member: Mapped["Member"] = relationship(back_populates="responsibilities")

    def __repr__(self) -> str:
        return f"<Responsibility {self.type} — {self.label}>"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int]        = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id", ondelete="CASCADE"), unique=True)
    login: Mapped[str]         = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    is_active: Mapped[bool]    = mapped_column(Boolean, default=True)
    is_admin: Mapped[bool]     = mapped_column(Boolean, default=False)
    last_login_at: Mapped[Optional[datetime]]    = mapped_column(DateTime)
    created_at: Mapped[datetime]                 = mapped_column(DateTime, server_default=func.now())
    reset_token: Mapped[Optional[str]]           = mapped_column(String(100), nullable=True)
    reset_token_expires: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # 2FA TOTP (optionnel, uniquement pour les admins)
    totp_secret: Mapped[Optional[str]]  = mapped_column(String(64), nullable=True)
    totp_enabled: Mapped[bool]          = mapped_column(Boolean, default=False)

    member: Mapped["Member"] = relationship(back_populates="user")


class Group(Base):
    __tablename__ = "groups"

    id: Mapped[int]   = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    description: Mapped[Optional[str]] = mapped_column(Text)
    type: Mapped[GroupType] = mapped_column(Enum(GroupType))

    grade_filter: Mapped[Optional[str]]      = mapped_column(String(50))
    function_filter: Mapped[Optional[str]]   = mapped_column(String(50))
    cpanel_address: Mapped[Optional[str]]    = mapped_column(String(200))
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    is_auto: Mapped[bool]                    = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    members: Mapped[list["GroupMember"]] = relationship(back_populates="group")


class GroupMember(Base):
    __tablename__ = "group_members"
    __table_args__ = (UniqueConstraint("group_id", "member_id"),)

    group_id: Mapped[int]  = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id", ondelete="CASCADE"), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    group: Mapped["Group"]   = relationship(back_populates="members")
    member: Mapped["Member"] = relationship(back_populates="group_memberships")


class Permission(Base):
    __tablename__ = "permissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    resource_type: Mapped[ResourceType]   = mapped_column(Enum(ResourceType))
    resource_id: Mapped[int]              = mapped_column(Integer, index=True)
    principal_type: Mapped[PrincipalType] = mapped_column(Enum(PrincipalType))
    principal_id: Mapped[int]             = mapped_column(Integer)
    access_level: Mapped[AccessLevel]     = mapped_column(Enum(AccessLevel))
    created_at: Mapped[datetime]          = mapped_column(DateTime, server_default=func.now())
