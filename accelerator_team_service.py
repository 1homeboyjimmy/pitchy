"""Resident-owned accelerator teams with strict cohort and contact boundaries."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from accelerator_notification_service import enqueue_notification
from accelerator_attendance_reporting import attendance_percent, attendance_summaries
from accelerator_team_roster import active_team_roster, linked_team_roster
from accelerator_service import (
    add_audit,
    is_accelerator_organizer,
    tracker_membership_ids,
)
from models import (
    AcceleratorCohort,
    AcceleratorMatchProfile,
    AcceleratorMembership,
    AcceleratorProgramConfig,
    AcceleratorTeam,
    AcceleratorTeamApplication,
    AcceleratorTeamInvitation,
    AcceleratorTeamMember,
    AcceleratorTeamTrackerAssignment,
    AcceleratorTrackerAssignment,
    Project,
    User,
)
from schemas.accelerator_teams import (
    AcceleratorTeamContactUpdate,
    AcceleratorTeamCreate,
    AcceleratorTeamInvitationCreate,
    AcceleratorTeamMemberUpdate,
    AcceleratorTeamUpdate,
)


INVITATION_TTL_DAYS = 14
FROZEN_COHORT_STATUSES = {"completed", "archived"}


async def get_cohort(db: AsyncSession, cohort_id: int) -> AcceleratorCohort:
    cohort = await db.get(AcceleratorCohort, cohort_id)
    if not cohort:
        raise HTTPException(status_code=404, detail="Поток не найден")
    return cohort


async def require_teams_module(
    db: AsyncSession, cohort: AcceleratorCohort
) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="matchmaking", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("matchmaking"):
        raise HTTPException(
            status_code=409,
            detail="Модуль матчмейкинга не включён для этого потока",
        )
    return config


async def is_manager(db: AsyncSession, user: User, cohort: AcceleratorCohort) -> bool:
    return user.is_admin or await is_accelerator_organizer(
        db, user.id, cohort.accelerator_id
    )


async def membership_read_access(
    db: AsyncSession,
    *,
    membership: AcceleratorMembership,
    user: User,
    cohort: AcceleratorCohort,
) -> str:
    if membership.user_id == user.id:
        return "resident"
    if await is_manager(db, user, cohort):
        return "manager"
    if membership.id in await tracker_membership_ids(db, user.id, cohort.id):
        return "tracker"
    raise HTTPException(status_code=403, detail="Нет доступа к команде резидента")


def ensure_team_mutable(team: AcceleratorTeam, cohort: AcceleratorCohort) -> None:
    if team.status != "active":
        raise HTTPException(status_code=409, detail="Команда уже находится в архиве")
    if cohort.status in FROZEN_COHORT_STATUSES:
        raise HTTPException(status_code=409, detail="Состав завершённого потока заморожен")


async def owner_membership(
    db: AsyncSession, team: AcceleratorTeam, *, lock: bool = False
) -> AcceleratorMembership:
    query = select(AcceleratorMembership).where(
        AcceleratorMembership.id == team.owner_membership_id
    )
    if lock:
        query = query.with_for_update()
    membership = (await db.execute(query)).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=409, detail="Владелец команды недоступен")
    return membership


async def require_owner(
    db: AsyncSession,
    *,
    team: AcceleratorTeam,
    user: User,
    cohort: AcceleratorCohort,
) -> AcceleratorMembership:
    membership = await owner_membership(db, team, lock=True)
    if membership.user_id != user.id:
        raise HTTPException(status_code=403, detail="Управлять командой может только владелец")
    if membership.status != "enrolled":
        raise HTTPException(status_code=409, detail="Участие владельца команды не активно")
    ensure_team_mutable(team, cohort)
    if team.attendance_team_id is not None:
        raise HTTPException(status_code=409, detail="Состав связанной команды меняет организатор")
    return membership


async def expire_pending_invitations(
    db: AsyncSession,
    *,
    cohort: AcceleratorCohort,
    actor_user_id: int | None,
    team_id: int | None = None,
    invitee_membership_id: int | None = None,
) -> list[AcceleratorTeamInvitation]:
    now = datetime.utcnow()
    query = select(AcceleratorTeamInvitation).where(
        AcceleratorTeamInvitation.status == "pending",
        AcceleratorTeamInvitation.expires_at <= now,
    )
    if team_id is not None:
        query = query.where(AcceleratorTeamInvitation.team_id == team_id)
    if invitee_membership_id is not None:
        query = query.where(
            AcceleratorTeamInvitation.invitee_membership_id == invitee_membership_id
        )
    rows = list((await db.execute(query.with_for_update())).scalars().all())
    for row in rows:
        row.status = "expired"
        row.responded_at = now
        add_audit(
            db,
            accelerator_id=cohort.accelerator_id,
            cohort_id=cohort.id,
            actor_user_id=actor_user_id,
            action="team.invitation_expired",
            target_type="team_invitation",
            target_id=row.id,
            details={"team_id": row.team_id},
        )
    if rows:
        await db.flush()
    return rows


async def active_member_count(db: AsyncSession, team_id: int) -> int:
    return int((await db.execute(select(func.count(AcceleratorTeamMember.id)).where(
        AcceleratorTeamMember.team_id == team_id,
        AcceleratorTeamMember.status == "active",
    ))).scalar_one() or 0)


async def pending_invitation_count(db: AsyncSession, team_id: int) -> int:
    return int((await db.execute(select(func.count(AcceleratorTeamInvitation.id)).where(
        AcceleratorTeamInvitation.team_id == team_id,
        AcceleratorTeamInvitation.status == "pending",
        AcceleratorTeamInvitation.expires_at > datetime.utcnow(),
    ))).scalar_one() or 0)


async def active_team_member(
    db: AsyncSession, membership_id: int, *, lock: bool = False
) -> AcceleratorTeamMember | None:
    query = (
        select(AcceleratorTeamMember)
        .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamMember.team_id)
        .where(
            AcceleratorTeamMember.membership_id == membership_id,
            AcceleratorTeamMember.status == "active",
            AcceleratorTeam.status == "active",
        )
    )
    if lock:
        query = query.with_for_update()
    return (await db.execute(query)).scalar_one_or_none()


async def queue_team_notification(
    db: AsyncSession,
    *,
    cohort: AcceleratorCohort,
    recipient: User,
    membership_id: int | None,
    event_type: str,
    subject: str,
    body: str,
    idempotency_key: str,
    metadata: dict,
) -> int:
    event = await enqueue_notification(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        recipient_user_id=recipient.id,
        recipient_email=recipient.email,
        event_type=event_type,
        subject=subject,
        body=body,
        action_url="/accelerator",
        membership_id=membership_id,
        event_metadata=metadata,
        idempotency_key=idempotency_key,
    )
    return event.id


async def find_team_for_membership(
    db: AsyncSession, membership_id: int
) -> AcceleratorTeam | None:
    return (await db.execute(
        select(AcceleratorTeam)
        .join(AcceleratorTeamMember, AcceleratorTeamMember.team_id == AcceleratorTeam.id)
        .where(
            AcceleratorTeamMember.membership_id == membership_id,
            AcceleratorTeamMember.status == "active",
            AcceleratorTeam.status == "active",
        )
        .order_by(AcceleratorTeam.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()


async def invitation_dict(
    db: AsyncSession,
    invitation: AcceleratorTeamInvitation,
    *,
    viewer: User,
    access_role: str,
) -> dict:
    team = await db.get(AcceleratorTeam, invitation.team_id)
    project = await db.get(Project, team.project_id) if team and team.project_id else None
    invitee_membership = await db.get(
        AcceleratorMembership, invitation.invitee_membership_id
    )
    invitee = await db.get(User, invitee_membership.user_id) if invitee_membership else None
    inviter = await db.get(User, invitation.invited_by_user_id)
    cohort = await get_cohort(db, team.cohort_id) if team else None
    now = datetime.utcnow()
    effective_status = (
        "expired"
        if invitation.status == "pending" and invitation.expires_at <= now
        else invitation.status
    )
    owner = await owner_membership(db, team) if team else None
    can_respond = bool(
        effective_status == "pending"
        and invitee_membership
        and invitee_membership.user_id == viewer.id
        and invitee_membership.status == "enrolled"
        and team
        and team.status == "active"
        and cohort
        and cohort.status not in FROZEN_COHORT_STATUSES
    )
    can_cancel = bool(
        effective_status == "pending"
        and access_role == "resident"
        and owner
        and owner.user_id == viewer.id
        and owner.status == "enrolled"
        and team
        and team.status == "active"
        and cohort
        and cohort.status not in FROZEN_COHORT_STATUSES
    )
    invitee_data = {
        "membership_id": invitee_membership.id,
        "name": invitee.name,
    } if invitee_membership and invitee else {
        "membership_id": invitation.invitee_membership_id,
        "name": "Участник недоступен",
    }
    if invitee and (access_role == "manager" or invitee.id == viewer.id):
        invitee_data["email"] = invitee.email
    return {
        "id": invitation.id,
        "team_id": invitation.team_id,
        "status": effective_status,
        "message": invitation.message,
        "expires_at": invitation.expires_at,
        "created_at": invitation.created_at,
        "team": {
            "id": team.id,
            "name": team.name,
            "project": ({"id": project.id, "name": project.name} if project else None),
        } if team else {"id": invitation.team_id, "name": "Команда недоступна", "project": None},
        "invitee": invitee_data,
        "invited_by": {
            "id": inviter.id,
            "name": inviter.name,
            **({"email": inviter.email} if inviter and (access_role == "manager" or inviter.id == viewer.id) else {}),
        } if inviter else {"id": invitation.invited_by_user_id, "name": "Пользователь недоступен"},
        "counterpart_profile_id": invitation.source_match_profile_id,
        "can_respond": can_respond,
        "can_cancel": can_cancel,
    }


async def team_dict(
    db: AsyncSession,
    team: AcceleratorTeam,
    *,
    viewer: User,
    access_role: str,
) -> dict:
    cohort = await get_cohort(db, team.cohort_id)
    project = await db.get(Project, team.project_id) if team.project_id else None
    owner = await owner_membership(db, team) if team.owner_membership_id is not None else None
    tracker_assignment = (await db.execute(
        select(AcceleratorTeamTrackerAssignment).where(
            AcceleratorTeamTrackerAssignment.team_id == team.id
        )
    )).scalar_one_or_none()
    tracker = await db.get(User, tracker_assignment.tracker_user_id) if tracker_assignment else None
    viewer_member = (await db.execute(
        select(AcceleratorTeamMember)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorTeamMember.membership_id,
        )
        .where(
            AcceleratorTeamMember.team_id == team.id,
            AcceleratorTeamMember.status == "active",
            AcceleratorMembership.user_id == viewer.id,
            AcceleratorMembership.status == "enrolled",
        )
        .limit(1)
    )).scalar_one_or_none()
    member_rows = (await db.execute(
        select(AcceleratorTeamMember, AcceleratorMembership, User)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorTeamMember.membership_id,
        )
        .join(User, User.id == AcceleratorMembership.user_id)
        .where(AcceleratorTeamMember.team_id == team.id)
        .order_by(AcceleratorTeamMember.joined_at, AcceleratorTeamMember.id)
    )).all()
    members = []
    for row, membership, person in member_rows:
        show_email = (
            access_role == "manager"
            or person.id == viewer.id
            or (
                access_role == "resident"
                and viewer_member is not None
                and team.status == "active"
                and row.status == "active"
                and membership.status == "enrolled"
            )
        )
        members.append({
            "id": row.id,
            "membership_id": membership.id,
            "role": row.role,
            "title": row.title,
            "status": row.status,
            "share_contact": bool(row.share_contact),
            "person": {
                "id": person.id,
                "name": person.name,
                **({"email": person.email} if show_email and access_role != "tracker" else {}),
            },
        })
    if team.attendance_team_id is not None:
        roster = linked_team_roster().subquery()
        linked_members = (await db.execute(
            select(roster.c.grant_id, AcceleratorMembership, User)
            .join(AcceleratorMembership, AcceleratorMembership.id == roster.c.membership_id)
            .join(User, User.id == AcceleratorMembership.user_id)
            .where(roster.c.team_id == team.id)
            .order_by(User.name, User.id)
        )).all()
        shares_linked_team = access_role == "resident" and any(
            person.id == viewer.id and member.status == "enrolled"
            for _, member, person in linked_members
        )
        members.extend({
            "id": grant_id,
            "membership_id": member.id,
            "role": "owner" if member.id == team.owner_membership_id else "member",
            "status": "active",
            "share_contact": False,
            "person": {"id": person.id, "name": person.name, **(
                {"email": person.email} if access_role == "manager" or viewer.id == person.id
                or (shares_linked_team and member.status == "enrolled") else {}
            )},
        } for grant_id, member, person in linked_members)
    viewer_is_owner = owner is not None and owner.user_id == viewer.id
    invitations = []
    if access_role == "manager" or (access_role == "resident" and viewer_is_owner):
        pending = (await db.execute(select(AcceleratorTeamInvitation).where(
            AcceleratorTeamInvitation.team_id == team.id,
            AcceleratorTeamInvitation.status == "pending",
            AcceleratorTeamInvitation.expires_at > datetime.utcnow(),
        ).order_by(AcceleratorTeamInvitation.created_at))).scalars().all()
        invitations = [
            await invitation_dict(db, row, viewer=viewer, access_role=access_role)
            for row in pending
        ]
    can_manage = bool(
        access_role == "resident"
        and owner is not None
        and viewer_is_owner
        and owner.status == "enrolled"
        and team.status == "active"
        and cohort.status not in FROZEN_COHORT_STATUSES
        and team.attendance_team_id is None
    )
    return {
        "id": team.id,
        "name": team.name,
        "track": team.track,
        "status": team.status,
        "max_members": team.max_members,
        "recruiting_open": bool(team.recruiting_open),
        "owner_membership_id": team.owner_membership_id,
        "attendance_team_id": team.attendance_team_id,
        "project": ({"id": project.id, "name": project.name} if project else None),
        "project_attached": project is not None,
        "project_state": "active" if project else "project_pending",
        "tracker": ({"id": tracker.id, "name": tracker.name} if tracker else None),
        "can_manage": can_manage,
        "can_attach_project": bool(can_manage and project is None),
        "members": members,
        "pending_invitations": invitations,
    }


async def pending_team_application_summary(db: AsyncSession, membership: AcceleratorMembership, cohort: AcceleratorCohort) -> dict | None:
    if membership.status != "enrolled" or cohort.status in FROZEN_COHORT_STATUSES:
        return None
    row = (await db.execute(
        select(AcceleratorTeam.id, func.count(AcceleratorTeamApplication.id))
        .join(AcceleratorTeamApplication, AcceleratorTeamApplication.team_id == AcceleratorTeam.id)
        .where(
            AcceleratorTeam.cohort_id == cohort.id,
            AcceleratorTeam.owner_membership_id == membership.id,
            AcceleratorTeam.status == "active",
            AcceleratorTeam.attendance_team_id.is_(None),
            AcceleratorTeamApplication.status == "pending",
        )
        .group_by(AcceleratorTeam.id)
    )).one_or_none()
    return {"team_id": row[0], "count": row[1]} if row else None


def clean_name(value: str) -> str:
    value = " ".join(value.split())
    if len(value) < 2:
        raise HTTPException(status_code=422, detail="Название команды слишком короткое")
    return value


async def membership_team_payload(
    db: AsyncSession, *, membership_id: int, user: User
) -> dict:
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Участие не найдено")
    cohort = await get_cohort(db, membership.cohort_id)
    await require_teams_module(db, cohort)
    access_role = await membership_read_access(
        db, membership=membership, user=user, cohort=cohort
    )
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        team = await find_team_for_membership(db, membership.id)
        invitations = []
        if access_role != "tracker":
            rows = (await db.execute(select(AcceleratorTeamInvitation).where(
                AcceleratorTeamInvitation.invitee_membership_id == membership.id,
                AcceleratorTeamInvitation.status == "pending",
                AcceleratorTeamInvitation.expires_at > datetime.utcnow(),
            ).order_by(AcceleratorTeamInvitation.created_at.desc()))).scalars().all()
            invitations = [
                await invitation_dict(db, row, viewer=user, access_role=access_role)
                for row in rows
            ]
        from accelerator_team_transfer import transfer_state
        linked = linked_team_roster().subquery()
        additional = (await db.execute(select(AcceleratorTeam).join(linked, linked.c.team_id == AcceleratorTeam.id)
            .where(linked.c.membership_id == membership.id).order_by(AcceleratorTeam.name))).scalars().all()
        return {
            "transfer": await transfer_state(db, membership.id) if access_role == "resident" else None,
            "team": (
                await team_dict(db, team, viewer=user, access_role=access_role)
                if team else None
            ),
            "invitations": invitations,
            "additional_teams": [await team_dict(db, item, viewer=user, access_role=access_role) for item in additional],
            "can_create": bool(
                access_role == "resident"
                and membership.status == "enrolled"
                and team is None
                and cohort.status not in FROZEN_COHORT_STATUSES
            ),
        }
    return await cached_snapshot(cohort.id, f"resident:membership_team_payload:membership:{membership_id}:user:{user.id}", snapshot)


async def membership_invitation_payload(
    db: AsyncSession, *, membership_id: int, user: User
) -> dict:
    payload = await membership_team_payload(
        db, membership_id=membership_id, user=user
    )
    return {"invitations": payload["invitations"]}


async def cohort_teams_payload(
    db: AsyncSession, *, cohort_id: int, user: User
) -> dict:
    cohort = await get_cohort(db, cohort_id)
    await require_teams_module(db, cohort)
    if not await is_manager(db, user, cohort):
        raise HTTPException(status_code=403, detail="Список команд доступен менеджеру потока")
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        teams = (await db.execute(select(AcceleratorTeam).where(
            AcceleratorTeam.cohort_id == cohort.id
        ).order_by(AcceleratorTeam.status, AcceleratorTeam.created_at))).scalars().all()
        payloads = [await team_dict(db, team, viewer=user, access_role="manager") for team in teams]
        config = await db.scalar(select(AcceleratorProgramConfig).where(AcceleratorProgramConfig.cohort_id == cohort.id))
        if config and (config.modules or {}).get("attendance"):
            roster = active_team_roster()
            rows = (await db.execute(select(roster.c.team_id, AcceleratorMembership)
                .join(AcceleratorMembership, AcceleratorMembership.id == roster.c.membership_id)
                .where(roster.c.team_id.in_([team.id for team in teams if team.status == "active"]),
                       AcceleratorMembership.cohort_id == cohort.id, AcceleratorMembership.role == "resident",
                       AcceleratorMembership.status.in_(("enrolled", "completed"))))).all()
            summaries = await attendance_summaries(db, list({member.id: member for _, member in rows}.values()))
            from collections import defaultdict
            counts = defaultdict(lambda: [0, 0])
            separate_teams = {int(team_id) for team_id in (cohort.attendance_policy or {}).get("separate_events_by_team", {})}
            direct_members = set((await db.execute(select(AcceleratorTeamMember.team_id, AcceleratorTeamMember.membership_id).where(
                AcceleratorTeamMember.team_id.in_(separate_teams), AcceleratorTeamMember.status == "active",
            ))).all()) if separate_teams else set()
            for team_id, member in rows:
                if team_id in separate_teams and (team_id, member.id) not in direct_members:
                    continue
                counts[team_id][0] += summaries[member.id]["present"]
                counts[team_id][1] += summaries[member.id]["total"]
            for payload in payloads:
                present, total = counts[payload["id"]]
                payload["attendance_percent"] = attendance_percent(present, total, cohort.attendance_policy)
        return {"teams": payloads}
    return await cached_json(cohort.id, f"cohort_teams_payload:user:{user.id}", snapshot)


async def team_view_access(
    db: AsyncSession, *, team: AcceleratorTeam, user: User
) -> str:
    cohort = await get_cohort(db, team.cohort_id)
    if team.owner_membership_id is not None:
        owner = await owner_membership(db, team)
        if owner.user_id == user.id:
            return "resident"
    own_member = (await db.execute(
        select(AcceleratorTeamMember.id)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorTeamMember.membership_id,
        )
        .where(
            AcceleratorTeamMember.team_id == team.id,
            AcceleratorTeamMember.status == "active",
            AcceleratorMembership.user_id == user.id,
        )
        .limit(1)
    )).scalar_one_or_none()
    if own_member is not None:
        return "resident"
    if await is_manager(db, user, cohort):
        return "manager"
    raise HTTPException(status_code=403, detail="Нет доступа к команде")


async def create_team(
    db: AsyncSession,
    *,
    membership_id: int,
    payload: AcceleratorTeamCreate,
    user: User,
) -> AcceleratorTeam:
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == membership_id
    ).with_for_update())).scalar_one_or_none()
    if (
        not membership
        or membership.user_id != user.id
        or membership.role != "resident"
        or membership.status != "enrolled"
    ):
        raise HTTPException(status_code=404, detail="Активное участие не найдено")
    cohort = await get_cohort(db, membership.cohort_id)
    await require_teams_module(db, cohort)
    if cohort.status in FROZEN_COHORT_STATUSES:
        raise HTTPException(status_code=409, detail="Состав завершённого потока заморожен")
    project = await db.get(Project, membership.project_id) if membership.project_id else None
    if membership.project_id and (not project or project.user_id != membership.user_id):
        raise HTTPException(status_code=409, detail="Канонический проект резидента недоступен")
    if await active_team_member(db, membership.id):
        raise HTTPException(status_code=409, detail="Резидент уже состоит в активной команде")
    duplicate_conditions = [
        (AcceleratorTeam.owner_membership_id == membership.id)
        & (AcceleratorTeam.status == "active")
    ]
    if project:
        duplicate_conditions.append(
            (AcceleratorTeam.cohort_id == cohort.id)
            & (AcceleratorTeam.project_id == project.id)
            & (AcceleratorTeam.status == "active")
        )
    existing = (await db.execute(select(AcceleratorTeam.id).where(
        or_(*duplicate_conditions)
    ).limit(1))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="Команда этого проекта уже существует")
    now = datetime.utcnow()
    team = AcceleratorTeam(
        cohort_id=cohort.id,
        project_id=project.id if project else None,
        owner_membership_id=membership.id,
        name=clean_name(payload.name),
        max_members=payload.max_members,
        status="active",
        created_by_user_id=user.id,
        created_at=now,
        updated_at=now,
    )
    db.add(team)
    await db.flush()
    member = AcceleratorTeamMember(
        team_id=team.id,
        membership_id=membership.id,
        role="owner",
        status="active",
        joined_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(member)
    await db.flush()
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.created",
        target_type="team",
        target_id=team.id,
        details={"project_id": project.id if project else None, "max_members": team.max_members},
    )
    return team


async def attach_team_project(
    db: AsyncSession,
    *,
    team_id: int,
    project_id: int,
    user: User,
) -> AcceleratorTeam:
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Команда не найдена")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    owner = await owner_membership(db, team, lock=True)
    manager = await is_manager(db, user, cohort)
    if owner.user_id != user.id and not manager:
        raise HTTPException(status_code=403, detail="Привязать проект может капитан или организатор")
    if owner.status != "enrolled":
        raise HTTPException(status_code=409, detail="Участие капитана команды не активно")
    project = await db.get(Project, project_id)
    if not project or project.user_id != owner.user_id or project.status != "active":
        raise HTTPException(status_code=422, detail="Выберите активный проект капитана команды")
    if team.project_id == project.id:
        return team
    if team.project_id is not None:
        raise HTTPException(status_code=409, detail="К команде уже привязан другой проект")
    duplicate = (await db.execute(select(AcceleratorTeam.id).where(
        AcceleratorTeam.cohort_id == cohort.id,
        AcceleratorTeam.project_id == project.id,
        AcceleratorTeam.status == "active",
        AcceleratorTeam.id != team.id,
    ).limit(1))).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="Проект уже привязан к другой команде потока")
    team.project_id = project.id
    team.updated_at = datetime.utcnow()
    active_memberships = list((await db.execute(
        select(AcceleratorMembership)
        .join(
            AcceleratorTeamMember,
            AcceleratorTeamMember.membership_id == AcceleratorMembership.id,
        )
        .where(
            AcceleratorTeamMember.team_id == team.id,
            AcceleratorTeamMember.status == "active",
        )
        .with_for_update()
    )).scalars().all())
    for active_membership in active_memberships:
        active_membership.project_id = project.id
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.project_attached",
        target_type="team",
        target_id=team.id,
        details={"project_id": project.id, "owner_membership_id": owner.id},
    )
    await db.flush()
    return team


async def create_team_invitation(
    db: AsyncSession,
    *,
    team_id: int,
    payload: AcceleratorTeamInvitationCreate,
    user: User,
) -> tuple[AcceleratorTeamInvitation, list[int]]:
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Команда не найдена")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    owner = await require_owner(db, team=team, user=user, cohort=cohort)
    await expire_pending_invitations(
        db, cohort=cohort, actor_user_id=user.id, team_id=team.id
    )
    profile = None
    if payload.counterpart_profile_id is not None:
        profile = (await db.execute(select(AcceleratorMatchProfile).where(
            AcceleratorMatchProfile.id == payload.counterpart_profile_id
        ).with_for_update())).scalar_one_or_none()
        if (
            not profile
            or profile.cohort_id != cohort.id
            or profile.role != "resident"
            or not profile.active
            or not profile.membership_id
        ):
            raise HTTPException(status_code=422, detail="Кандидат недоступен для этой команды")
    candidate_membership_id = profile.membership_id if profile else payload.membership_id
    candidate = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == candidate_membership_id
    ).with_for_update())).scalar_one_or_none()
    if (
        not candidate
        or candidate.cohort_id != cohort.id
        or candidate.role != "resident"
        or candidate.status != "enrolled"
    ):
        raise HTTPException(status_code=422, detail="Кандидат не зачислен в этот поток")
    if candidate.id == owner.id:
        raise HTTPException(status_code=409, detail="Нельзя пригласить самого себя")
    from accelerator_team_transfer import transfer_state
    current = await transfer_state(db, candidate.id)
    if current and (current['team_id'] == team.id or not current['allowed']):
        raise HTTPException(status_code=409, detail=current['reason'] or "Кандидат уже состоит в этой команде")
    duplicate = (await db.execute(select(AcceleratorTeamInvitation.id).where(
        AcceleratorTeamInvitation.team_id == team.id,
        AcceleratorTeamInvitation.invitee_membership_id == candidate.id,
        AcceleratorTeamInvitation.status == "pending",
    ).limit(1))).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="Кандидат уже приглашён в эту команду")
    used = await active_member_count(db, team.id) + await pending_invitation_count(
        db, team.id
    )
    if used >= team.max_members:
        raise HTTPException(status_code=409, detail="В команде нет свободных мест")
    now = datetime.utcnow()
    invitation = AcceleratorTeamInvitation(
        team_id=team.id,
        invitee_membership_id=candidate.id,
        source_match_profile_id=profile.id if profile else None,
        invited_by_user_id=user.id,
        message=(payload.message.strip() or None) if payload.message else None,
        status="pending",
        expires_at=now + timedelta(days=INVITATION_TTL_DAYS),
        created_at=now,
        updated_at=now,
    )
    db.add(invitation)
    await db.flush()
    candidate_user = await db.get(User, candidate.user_id)
    notification_id = await queue_team_notification(
        db,
        cohort=cohort,
        recipient=candidate_user,
        membership_id=candidate.id,
        event_type="team_invitation_created",
        subject=f"Приглашение в команду «{team.name}»",
        body=(
            f"{user.name} приглашает вас присоединиться к команде «{team.name}»."
            + (f"\n\n{invitation.message}" if invitation.message else "")
        ),
        idempotency_key=f"team-invitation-created:{invitation.id}",
        metadata={"team_id": team.id, "invitation_id": invitation.id},
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.invitation_created",
        target_type="team_invitation",
        target_id=invitation.id,
        details={
            "team_id": team.id,
            "invitee_membership_id": candidate.id,
            "source_match_profile_id": profile.id if profile else None,
        },
    )
    return invitation, [notification_id]


async def _cancel_other_pending_invitations(
    db: AsyncSession,
    *,
    accepted_invitation_id: int | None,
    accepted_application_id: int | None = None,
    candidate: AcceleratorMembership,
    cohort: AcceleratorCohort,
    actor_user_id: int,
) -> list[int]:
    now = datetime.utcnow()
    rows = list((await db.execute(select(AcceleratorTeamInvitation).where(
        AcceleratorTeamInvitation.invitee_membership_id == candidate.id,
        AcceleratorTeamInvitation.status == "pending",
        AcceleratorTeamInvitation.id != accepted_invitation_id if accepted_invitation_id else True,
    ).with_for_update())).scalars().all())
    notification_ids: list[int] = []
    candidate_user = await db.get(User, candidate.user_id)
    for row in rows:
        row.status = "cancelled"
        row.responded_at = now
        other_team = await db.get(AcceleratorTeam, row.team_id)
        if not other_team:
            continue
        other_owner = await owner_membership(db, other_team)
        other_owner_user = await db.get(User, other_owner.user_id)
        notification_ids.append(await queue_team_notification(
            db,
            cohort=cohort,
            recipient=other_owner_user,
            membership_id=other_owner.id,
            event_type="team_invitation_responded",
            subject="Приглашение в команду закрыто",
            body=(
                f"{candidate_user.name} присоединился к команде; "
                f"приглашение в «{other_team.name}» отменено."
            ),
            idempotency_key=f"team-invitation-auto-cancelled:{row.id}",
            metadata={"team_id": other_team.id, "invitation_id": row.id},
        ))
        add_audit(
            db,
            accelerator_id=cohort.accelerator_id,
            cohort_id=cohort.id,
            actor_user_id=actor_user_id,
            action="team.invitation_auto_cancelled",
            target_type="team_invitation",
            target_id=row.id,
            details={"accepted_invitation_id": accepted_invitation_id, "accepted_application_id": accepted_application_id},
        )
    return notification_ids


async def respond_team_invitation(
    db: AsyncSession,
    *,
    invitation_id: int,
    status: str,
    user: User,
    leave_current_team: bool = False,
    expected_current_team_id: int | None = None,
) -> tuple[AcceleratorTeamInvitation, list[int]]:
    from accelerator_team_transfer import lock_join_context, capture_transfer_consent, complete_team_join
    invitation = await db.get(AcceleratorTeamInvitation, invitation_id)
    candidate = await db.get(AcceleratorMembership, invitation.invitee_membership_id) if invitation else None
    if not invitation or not candidate or candidate.user_id != user.id:
        raise HTTPException(status_code=404, detail="Приглашение не найдено")
    candidate, team = await lock_join_context(db, candidate.id, invitation.team_id)
    invitation = (await db.execute(select(AcceleratorTeamInvitation).where(
        AcceleratorTeamInvitation.id == invitation_id).with_for_update()
        .execution_options(populate_existing=True))).scalar_one()
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    if candidate.status != "enrolled" or candidate.role != "resident":
        raise HTTPException(status_code=409, detail="Участие кандидата не активно")
    if invitation.status != "pending":
        raise HTTPException(status_code=409, detail="Приглашение уже обработано")
    if invitation.expires_at <= datetime.utcnow():
        raise HTTPException(status_code=409, detail="Срок приглашения истёк")
    if status not in ("accepted", "declined"):
        raise HTTPException(status_code=422, detail="Недопустимый ответ на приглашение")
    now = datetime.utcnow()
    notification_ids: list[int] = []
    previous_project_id = candidate.project_id
    if status == "accepted":
        if invitation.source_match_profile_id is not None:
            profile = await db.get(
                AcceleratorMatchProfile, invitation.source_match_profile_id
            )
            if (
                not profile
                or not profile.active
                or profile.role != "resident"
                or profile.cohort_id != cohort.id
                or profile.membership_id != candidate.id
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Профиль кандидата больше не активен",
                )
        consent = await capture_transfer_consent(db, candidate.id, team.id, leave_current_team, expected_current_team_id)
        notification_ids.extend(await complete_team_join(db, candidate=candidate, target=team, cohort=cohort,
            actor_user_id=user.id, transfer_context=consent, invitation_id=invitation.id))
        invitation.status = "accepted"
        invitation.responded_at = now
    else:
        invitation.status = "declined"
        invitation.responded_at = now
    await db.flush()
    owner = await owner_membership(db, team)
    owner_user = await db.get(User, owner.user_id)
    notification_ids.append(await queue_team_notification(
        db,
        cohort=cohort,
        recipient=owner_user,
        membership_id=owner.id,
        event_type="team_invitation_responded",
        subject="Ответ на приглашение в команду",
        body=(
            f"{user.name} {'принял' if status == 'accepted' else 'отклонил'} "
            f"приглашение в команду «{team.name}»."
        ),
        idempotency_key=f"team-invitation-responded:{invitation.id}:{status}",
        metadata={
            "team_id": team.id,
            "invitation_id": invitation.id,
            "status": status,
        },
    ))
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.invitation_responded",
        target_type="team_invitation",
        target_id=invitation.id,
        details={"team_id": team.id, "status": status,
                 "previous_project_id": previous_project_id,
                 "project_id": candidate.project_id},
    )
    return invitation, notification_ids


async def cancel_team_invitation(
    db: AsyncSession,
    *,
    invitation_id: int,
    user: User,
) -> tuple[AcceleratorTeamInvitation, list[int]]:
    invitation = (await db.execute(select(AcceleratorTeamInvitation).where(
        AcceleratorTeamInvitation.id == invitation_id
    ))).scalar_one_or_none()
    if not invitation:
        raise HTTPException(status_code=404, detail="Приглашение не найдено")
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == invitation.team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Приглашение не найдено")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    await require_owner(db, team=team, user=user, cohort=cohort)
    if invitation.status != "pending" or invitation.expires_at <= datetime.utcnow():
        raise HTTPException(status_code=409, detail="Приглашение уже недоступно")
    invitation.status = "cancelled"
    invitation.responded_at = datetime.utcnow()
    candidate = await db.get(AcceleratorMembership, invitation.invitee_membership_id)
    candidate_user = await db.get(User, candidate.user_id) if candidate else None
    notification_ids = []
    if candidate and candidate_user:
        notification_ids.append(await queue_team_notification(
            db,
            cohort=cohort,
            recipient=candidate_user,
            membership_id=candidate.id,
            event_type="team_invitation_removed",
            subject="Приглашение в команду отозвано",
            body=f"Приглашение в команду «{team.name}» было отозвано.",
            idempotency_key=f"team-invitation-removed:{invitation.id}",
            metadata={"team_id": team.id, "invitation_id": invitation.id},
        ))
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.invitation_cancelled",
        target_type="team_invitation",
        target_id=invitation.id,
        details={"team_id": team.id},
    )
    return invitation, notification_ids


async def archive_team_rows(
    db: AsyncSession,
    *,
    team: AcceleratorTeam,
    cohort: AcceleratorCohort,
    actor_user_id: int | None,
    reason: str | None,
    audit_action: str,
) -> list[int]:
    now = datetime.utcnow()
    members = list((await db.execute(select(AcceleratorTeamMember).where(
        AcceleratorTeamMember.team_id == team.id,
        AcceleratorTeamMember.status == "active",
    ).with_for_update())).scalars().all())
    for member in members:
        member.status = "left"
        member.left_at = now
    invitations = list((await db.execute(select(AcceleratorTeamInvitation).where(
        AcceleratorTeamInvitation.team_id == team.id,
        AcceleratorTeamInvitation.status == "pending",
    ).with_for_update())).scalars().all())
    applications = list((await db.execute(select(AcceleratorTeamApplication).where(
        AcceleratorTeamApplication.team_id == team.id,
        AcceleratorTeamApplication.status == "pending",
    ).with_for_update())).scalars().all())
    notification_ids: list[int] = []
    for member in members:
        membership = await db.get(AcceleratorMembership, member.membership_id)
        if (
            membership
            and member.membership_id != team.owner_membership_id
            and membership.project_id == team.project_id
        ):
            membership.project_id = None
        person = await db.get(User, membership.user_id) if membership else None
        if not membership or not person or person.id == actor_user_id:
            continue
        notification_ids.append(await queue_team_notification(
            db,
            cohort=cohort,
            recipient=person,
            membership_id=membership.id,
            event_type="team_archived",
            subject=f"Команда «{team.name}» архивирована",
            body="Состав команды переведён в режим истории и больше не изменяется.",
            idempotency_key=f"team-archived:{team.id}:{member.id}",
            metadata={"team_id": team.id, "team_member_id": member.id},
        ))
    for invitation in invitations:
        invitation.status = "cancelled"
        invitation.responded_at = now
        candidate = await db.get(
            AcceleratorMembership, invitation.invitee_membership_id
        )
        candidate_user = await db.get(User, candidate.user_id) if candidate else None
        if candidate and candidate_user:
            notification_ids.append(await queue_team_notification(
                db,
                cohort=cohort,
                recipient=candidate_user,
                membership_id=candidate.id,
                event_type="team_invitation_removed",
                subject="Приглашение в команду закрыто",
                body=f"Команда «{team.name}» архивирована; приглашение отменено.",
                idempotency_key=f"team-invitation-removed:{invitation.id}",
                metadata={"team_id": team.id, "invitation_id": invitation.id},
            ))
    for application in applications:
        application.status = "cancelled"
        application.responded_by_user_id = actor_user_id
        application.responded_at = now
    team.status = "archived"
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=actor_user_id,
        action=audit_action,
        target_type="team",
        target_id=team.id,
        details={
            "reason": reason,
            "left_member_ids": [row.id for row in members],
            "cancelled_invitation_ids": [row.id for row in invitations],
            "cancelled_application_ids": [row.id for row in applications],
        },
    )
    return notification_ids


async def update_team(
    db: AsyncSession,
    *,
    team_id: int,
    payload: AcceleratorTeamUpdate,
    user: User,
) -> tuple[AcceleratorTeam, list[int]]:
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Команда не найдена")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    manager = await is_manager(db, user, cohort)
    owner = await owner_membership(db, team, lock=True)
    owner_actor = owner.user_id == user.id
    if not manager and not owner_actor:
        raise HTTPException(status_code=403, detail="Нет прав на изменение команды")
    if owner_actor and owner.status != "enrolled":
        raise HTTPException(status_code=409, detail="Участие владельца команды не активно")
    fields = payload.model_fields_set
    if manager and not owner_actor and ({"name", "max_members", "recruiting_open"} & fields):
        raise HTTPException(
            status_code=403,
            detail="Менеджер может только принудительно архивировать команду",
        )
    if payload.status == "archived" and owner_actor and not manager:
        raise HTTPException(
            status_code=403,
            detail="Создатель не может удалить или архивировать команду",
        )
    notification_ids: list[int] = []
    if "name" in fields and payload.name is not None:
        team.name = clean_name(payload.name)
    if "max_members" in fields and payload.max_members is not None:
        await expire_pending_invitations(
            db, cohort=cohort, actor_user_id=user.id, team_id=team.id
        )
        used = await active_member_count(db, team.id) + await pending_invitation_count(
            db, team.id
        )
        if payload.max_members < used:
            raise HTTPException(
                status_code=409,
                detail=f"Сейчас занято или зарезервировано мест: {used}",
            )
        team.max_members = payload.max_members
    if "recruiting_open" in fields and payload.recruiting_open is not None:
        team.recruiting_open = payload.recruiting_open
    if payload.status == "archived":
        notification_ids.extend(await archive_team_rows(
            db,
            team=team,
            cohort=cohort,
            actor_user_id=user.id,
            reason=(payload.reason.strip() or None) if payload.reason else None,
            audit_action="team.force_archived" if manager and not owner_actor else "team.archived",
        ))
    else:
        add_audit(
            db,
            accelerator_id=cohort.accelerator_id,
            cohort_id=cohort.id,
            actor_user_id=user.id,
            action="team.updated",
            target_type="team",
            target_id=team.id,
            details={
                "name": team.name,
                "max_members": team.max_members,
            },
        )
    await db.flush()
    return team, notification_ids


async def lock_team_member_row(db, member_id):
    member = await db.get(AcceleratorTeamMember, member_id)
    if not member:
        raise HTTPException(status_code=404, detail="Участник команды не найден")
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == member.team_id).with_for_update())).scalar_one()
    member = (await db.execute(select(AcceleratorTeamMember).where(
        AcceleratorTeamMember.id == member_id).with_for_update()
        .execution_options(populate_existing=True))).scalar_one()
    return member, team


async def update_team_member(
    db: AsyncSession,
    *,
    member_id: int,
    payload: AcceleratorTeamMemberUpdate,
    user: User,
) -> AcceleratorTeam:
    member, team = await lock_team_member_row(db, member_id)
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    await require_owner(db, team=team, user=user, cohort=cohort)
    if member.status != "active":
        raise HTTPException(status_code=409, detail="Участник уже покинул команду")
    if member.membership_id == team.owner_membership_id or member.role == "owner":
        raise HTTPException(status_code=409, detail="Роль владельца команды неизменяема")
    fields = payload.model_fields_set
    if "role" in fields and payload.role is not None:
        member.role = payload.role
    if "title" in fields:
        member.title = (payload.title.strip() or None) if payload.title else None
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.member_updated",
        target_type="team_member",
        target_id=member.id,
        details={"team_id": team.id, "role": member.role, "title": member.title},
    )
    await db.flush()
    return team


async def update_team_member_contact(
    db: AsyncSession,
    *,
    member_id: int,
    payload: AcceleratorTeamContactUpdate,
    user: User,
) -> AcceleratorTeam:
    member, team = await lock_team_member_row(db, member_id)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == member.membership_id
    ).with_for_update())).scalar_one_or_none()
    if not membership or membership.user_id != user.id:
        raise HTTPException(status_code=404, detail="Участник команды не найден")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    if membership.status != "enrolled" or member.status != "active":
        raise HTTPException(status_code=409, detail="Участие в команде не активно")
    member.share_contact = payload.share_contact
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="team.member_contact_updated",
        target_type="team_member",
        target_id=member.id,
        details={"team_id": team.id, "share_contact": member.share_contact},
    )
    await db.flush()
    return team


async def remove_team_member(
    db: AsyncSession,
    *,
    member_id: int,
    user: User,
) -> tuple[AcceleratorTeam, list[int]]:
    member, team = await lock_team_member_row(db, member_id)
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    target_membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == member.membership_id
    ).with_for_update())).scalar_one_or_none()
    owner = await owner_membership(db, team, lock=True)
    owner_actor = owner.user_id == user.id
    self_actor = target_membership and target_membership.user_id == user.id
    if not owner_actor and not self_actor:
        raise HTTPException(status_code=403, detail="Нет прав на изменение состава команды")
    actor_membership = owner if owner_actor else target_membership
    if actor_membership.status != "enrolled":
        raise HTTPException(status_code=409, detail="Участие в потоке не активно")
    if member.status != "active":
        raise HTTPException(status_code=409, detail="Участник уже покинул команду")
    if member.membership_id == team.owner_membership_id or member.role == "owner":
        raise HTTPException(
            status_code=409,
            detail=(
                "Создатель не может покинуть команду. "
                "Чтобы выйти после смены роли, сначала передайте капитанство."
            ),
        )
    member.status = "left"
    member.left_at = datetime.utcnow()
    if target_membership and target_membership.project_id == team.project_id:
        target_membership.project_id = None
    notification_ids: list[int] = []
    action = "team.member_removed" if owner_actor else "team.member_left"
    if owner_actor and target_membership:
        target_user = await db.get(User, target_membership.user_id)
        notification_ids.append(await queue_team_notification(
            db,
            cohort=cohort,
            recipient=target_user,
            membership_id=target_membership.id,
            event_type="team_member_removed",
            subject=f"Изменение состава команды «{team.name}»",
            body=f"Вы больше не состоите в команде «{team.name}».",
            idempotency_key=f"team-member-removed:{member.id}",
            metadata={"team_id": team.id, "team_member_id": member.id},
        ))
    elif self_actor:
        owner_user = await db.get(User, owner.user_id)
        if owner_user and owner_user.id != user.id:
            notification_ids.append(await queue_team_notification(
                db,
                cohort=cohort,
                recipient=owner_user,
                membership_id=owner.id,
                event_type="team_member_left",
                subject=f"Участник покинул команду «{team.name}»",
                body=f"{user.name} покинул команду «{team.name}».",
                idempotency_key=f"team-member-left:{member.id}",
                metadata={"team_id": team.id, "team_member_id": member.id},
            ))
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action=action,
        target_type="team_member",
        target_id=member.id,
        details={"team_id": team.id, "membership_id": member.membership_id},
    )
    await db.flush()
    return team, notification_ids


async def handle_membership_lifecycle_transition(
    db: AsyncSession,
    *,
    membership: AcceleratorMembership,
    to_status: str,
    actor_user_id: int | None,
    reason: str | None = None,
) -> list[int]:
    """Apply withdrawal cleanup in the caller's membership transaction.

    Completion intentionally does nothing: the team remains a read-only
    snapshot. Suspension also preserves composition but blocks user mutations.
    """
    if to_status != "withdrawn":
        return []
    cohort = await get_cohort(db, membership.cohort_id)
    notification_ids: list[int] = []
    owned_team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.owner_membership_id == membership.id,
        AcceleratorTeam.status == "active",
    ).with_for_update())).scalar_one_or_none()
    if owned_team:
        notification_ids.extend(await archive_team_rows(
            db,
            team=owned_team,
            cohort=cohort,
            actor_user_id=actor_user_id,
            reason=reason,
            audit_action="team.archived_by_owner_withdrawal",
        ))
    else:
        withdrawn_user = await db.get(User, membership.user_id)
        rows = list((await db.execute(select(AcceleratorTeamMember).where(
            AcceleratorTeamMember.membership_id == membership.id,
            AcceleratorTeamMember.status == "active",
        ).with_for_update())).scalars().all())
        now = datetime.utcnow()
        for row in rows:
            row.status = "left"
            row.left_at = now
            team = await db.get(AcceleratorTeam, row.team_id)
            if team:
                if membership.project_id == team.project_id:
                    membership.project_id = None
                owner = await owner_membership(db, team)
                owner_user = await db.get(User, owner.user_id)
                if owner_user and withdrawn_user and owner_user.id != withdrawn_user.id:
                    notification_ids.append(await queue_team_notification(
                        db,
                        cohort=cohort,
                        recipient=owner_user,
                        membership_id=owner.id,
                        event_type="team_member_left",
                        subject=f"Участник покинул команду «{team.name}»",
                        body=(
                            f"{withdrawn_user.name} выбыл из потока и больше не состоит "
                            f"в команде «{team.name}»."
                        ),
                        idempotency_key=f"team-member-withdrawn:{row.id}",
                        metadata={"team_id": team.id, "team_member_id": row.id},
                    ))
                add_audit(
                    db,
                    accelerator_id=cohort.accelerator_id,
                    cohort_id=cohort.id,
                    actor_user_id=actor_user_id,
                    action="team.member_left_by_withdrawal",
                    target_type="team_member",
                    target_id=row.id,
                    details={"team_id": team.id, "reason": reason},
                )

    now = datetime.utcnow()
    invitations = list((await db.execute(select(AcceleratorTeamInvitation).where(
        AcceleratorTeamInvitation.invitee_membership_id == membership.id,
        AcceleratorTeamInvitation.status == "pending",
    ).with_for_update())).scalars().all())
    withdrawn_user = await db.get(User, membership.user_id)
    for invitation in invitations:
        invitation.status = "cancelled"
        invitation.responded_at = now
        team = await db.get(AcceleratorTeam, invitation.team_id)
        if not team:
            continue
        owner = await owner_membership(db, team)
        owner_user = await db.get(User, owner.user_id)
        notification_ids.append(await queue_team_notification(
            db,
            cohort=cohort,
            recipient=owner_user,
            membership_id=owner.id,
            event_type="team_invitation_responded",
            subject="Приглашение в команду закрыто",
            body=(
                f"{withdrawn_user.name} больше не участвует в потоке; "
                f"приглашение в «{team.name}» отменено."
            ),
            idempotency_key=f"team-invitation-withdrawn:{invitation.id}",
            metadata={"team_id": team.id, "invitation_id": invitation.id},
        ))
        add_audit(
            db,
            accelerator_id=cohort.accelerator_id,
            cohort_id=cohort.id,
            actor_user_id=actor_user_id,
            action="team.invitation_cancelled_by_withdrawal",
            target_type="team_invitation",
            target_id=invitation.id,
            details={"team_id": team.id, "reason": reason},
        )
    if owned_team or invitations:
        await db.flush()
    return notification_ids
