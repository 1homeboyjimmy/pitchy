"""Resident team API kept separate from the accelerator foundation router."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from accelerator_notification_service import process_notification_event
from accelerator_participant_service import participant_profile_with_institute
from accelerator_team_service import (
    cancel_team_invitation,
    attach_team_project,
    cohort_teams_payload,
    create_team,
    create_team_invitation,
    invitation_dict,
    membership_invitation_payload,
    membership_team_payload,
    remove_team_member,
    respond_team_invitation,
    team_dict,
    team_view_access,
    update_team,
    update_team_member,
    update_team_member_contact,
    active_member_count,
    active_team_member,
    ensure_team_mutable,
    get_cohort,
    is_manager,
    owner_membership,
    queue_team_notification,
    require_owner,
    require_teams_module,
)
from auth import get_async_current_user
from db_async import get_async_db
from accelerator_service import add_audit, require_cohort_manager
from models import (
    AcceleratorApplication,
    AcceleratorAuditLog,
    AcceleratorMatchProfile,
    AcceleratorMembership,
    AcceleratorParticipantProfile,
    Project,
    AcceleratorStaff,
    AcceleratorTeam,
    AcceleratorTeamApplication,
    AcceleratorTeamMember,
    AcceleratorTeamTrackerAssignment,
    AcceleratorTrackerAssignment,
    User,
)
from schemas.accelerator_teams import (
    AcceleratorMembershipTeamResponse,
    AcceleratorTeamContactUpdate,
    AcceleratorTeamCreate,
    AcceleratorTeamProjectAttach,
    AcceleratorTeamInvitationCreate,
    AcceleratorTeamInvitationListResponse,
    AcceleratorTeamInvitationResponse,
    AcceleratorTeamInvitationUpdate,
    AcceleratorTeamApplicationCreate,
    AcceleratorTeamApplicationUpdate,
    AcceleratorTeamCaptainTransfer,
    AcceleratorTeamCandidateLookup,
    AcceleratorTeamTrackerAssign,
    AcceleratorTeamListResponse,
    AcceleratorTeamMemberUpdate,
    AcceleratorTeamResponse,
    AcceleratorTeamUpdate,
)


router = APIRouter(prefix="/api/accelerators", tags=["accelerator-teams"])


async def _commit_or_conflict(db: AsyncSession, operation):
    try:
        result = await operation
        await db.commit()
        return result
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Состав команды уже изменился. Обновите страницу и повторите действие.",
        ) from exc


def _schedule_notifications(
    background_tasks: BackgroundTasks, notification_ids: list[int]
) -> None:
    for notification_id in dict.fromkeys(notification_ids):
        background_tasks.add_task(process_notification_event, notification_id)


@router.post(
    "/memberships/{membership_id}/team",
    response_model=AcceleratorTeamResponse,
    response_model_exclude_none=True,
)
async def create_membership_team(
    membership_id: int,
    payload: AcceleratorTeamCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = await _commit_or_conflict(
        db,
        create_team(
            db, membership_id=membership_id, payload=payload, user=user
        ),
    )
    return await team_dict(db, team, viewer=user, access_role="resident")


@router.get(
    "/memberships/{membership_id}/team",
    response_model=AcceleratorMembershipTeamResponse,
    response_model_exclude_none=True,
)
async def get_membership_team(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    return await membership_team_payload(db, membership_id=membership_id, user=user)


@router.put(
    "/teams/{team_id}/project",
    response_model=AcceleratorTeamResponse,
    response_model_exclude_none=True,
)
async def put_team_project(
    team_id: int,
    payload: AcceleratorTeamProjectAttach,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = await _commit_or_conflict(
        db,
        attach_team_project(
            db, team_id=team_id, project_id=payload.project_id, user=user
        ),
    )
    access_role = await team_view_access(db, team=team, user=user)
    return await team_dict(db, team, viewer=user, access_role=access_role)


@router.get(
    "/cohorts/{cohort_id}/teams",
    response_model=AcceleratorTeamListResponse,
    response_model_exclude_none=True,
)
async def list_cohort_teams(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    return await cohort_teams_payload(db, cohort_id=cohort_id, user=user)


@router.put("/teams/{team_id}/tracker")
async def assign_team_tracker(
    team_id: int,
    payload: AcceleratorTeamTrackerAssign,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Команда не найдена")
    cohort = await get_cohort(db, team.cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    tracker = await db.get(User, payload.tracker_user_id)
    if not tracker or not tracker.is_active or tracker.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Активный пользователь не найден")
    staff = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.user_id == tracker.id,
    ))).scalar_one_or_none()
    if staff and staff.role != "tracker":
        raise HTTPException(status_code=409, detail="Пользователь уже назначен в другой роли")
    if not staff:
        db.add(AcceleratorStaff(
            accelerator_id=cohort.accelerator_id,
            user_id=tracker.id,
            role="tracker",
            created_by_user_id=user.id,
        ))
    assignment = (await db.execute(select(AcceleratorTeamTrackerAssignment).where(
        AcceleratorTeamTrackerAssignment.team_id == team.id
    ).with_for_update())).scalar_one_or_none()
    previous_tracker_user_id = assignment.tracker_user_id if assignment else None
    if assignment:
        assignment.tracker_user_id = tracker.id
        assignment.assigned_by_user_id = user.id
        assignment.updated_at = datetime.utcnow()
    else:
        db.add(AcceleratorTeamTrackerAssignment(
            team_id=team.id,
            tracker_user_id=tracker.id,
            assigned_by_user_id=user.id,
        ))
    member_ids = list((await db.execute(select(AcceleratorTeamMember.membership_id).where(
        AcceleratorTeamMember.team_id == team.id,
        AcceleratorTeamMember.status == "active",
    ))).scalars().all())
    cleared = await db.execute(delete(AcceleratorTrackerAssignment).where(
        AcceleratorTrackerAssignment.membership_id.in_(member_ids)
    )) if member_ids and team.attendance_team_id is None else None
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="tracker.team_assigned",
        target_type="team",
        target_id=team.id,
        details={
            "tracker_user_id": tracker.id,
            "previous_tracker_user_id": previous_tracker_user_id,
            "cleared_personal_assignments": int(cleared.rowcount or 0) if cleared else 0,
        },
    )
    await db.commit()
    return {"team_id": team.id, "tracker": {"id": tracker.id, "name": tracker.name, "email": tracker.email}}


@router.get("/cohorts/{cohort_id}/tracker-work-queue")
async def tracker_work_queue(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    teams = list((await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.cohort_id == cohort.id,
        AcceleratorTeam.status == "active",
    ).order_by(AcceleratorTeam.name))).scalars().all())
    active_team_membership_ids: set[int] = set()
    team_issues = []
    for team in teams:
        member_ids = list((await db.execute(select(AcceleratorTeamMember.membership_id).where(
            AcceleratorTeamMember.team_id == team.id,
            AcceleratorTeamMember.status == "active",
        ))).scalars().all())
        active_team_membership_ids.update(member_ids)
        team_assignment = (await db.execute(select(AcceleratorTeamTrackerAssignment, User).join(
            User, User.id == AcceleratorTeamTrackerAssignment.tracker_user_id
        ).where(AcceleratorTeamTrackerAssignment.team_id == team.id))).first()
        if team_assignment:
            continue
        personal_rows = (await db.execute(select(
            AcceleratorTrackerAssignment.membership_id, User.id, User.name
        ).join(User, User.id == AcceleratorTrackerAssignment.tracker_user_id).where(
            AcceleratorTrackerAssignment.membership_id.in_(member_ids)
        ))).all() if member_ids else []
        trackers = {
            tracker_id: tracker_name
            for _, tracker_id, tracker_name in personal_rows
        }
        team_issues.append({
            "team_id": team.id,
            "team_name": team.name,
            "member_count": len(member_ids),
            "issue": "conflict" if personal_rows else "unassigned",
            "personal_trackers": [{"id": tracker_id, "name": name} for tracker_id, name in trackers.items()],
        })
    residents = (await db.execute(select(AcceleratorMembership, User).join(
        User, User.id == AcceleratorMembership.user_id
    ).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status.in_(("enrolled", "suspended")),
    ).order_by(User.name))).all()
    teamless_issues = []
    for membership, person in residents:
        if membership.id in active_team_membership_ids:
            continue
        assigned = (await db.execute(select(AcceleratorTrackerAssignment.id).where(
            AcceleratorTrackerAssignment.membership_id == membership.id
        ).limit(1))).scalar_one_or_none()
        if assigned is None:
            teamless_issues.append({
                "membership_id": membership.id,
                "name": person.name,
                "email": person.email,
            })
    trackers = (await db.execute(select(AcceleratorStaff, User).join(
        User, User.id == AcceleratorStaff.user_id
    ).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.role == "tracker",
    ).order_by(User.name))).all()
    return {
        "teams": team_issues,
        "participants": teamless_issues,
        "trackers": [{"id": person.id, "name": person.name, "email": person.email} for _, person in trackers],
        "team_membership_ids": sorted(active_team_membership_ids),
    }


@router.get("/cohorts/{cohort_id}/matchmaking-history")
async def matchmaking_history(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    rows = list((await db.execute(select(AcceleratorAuditLog).where(
        AcceleratorAuditLog.cohort_id == cohort.id,
        or_(
            AcceleratorAuditLog.action.like("team.%"),
            AcceleratorAuditLog.action.like("tracker.%"),
            AcceleratorAuditLog.action.like("cohort.expert%"),
        ),
    ).order_by(AcceleratorAuditLog.created_at.desc()).limit(200))).scalars().all())
    return [{
        "id": row.id,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "actor_user_id": row.actor_user_id,
        "details": row.details or {},
        "created_at": row.created_at,
    } for row in rows]


@router.patch(
    "/teams/{team_id}",
    response_model=AcceleratorTeamResponse,
    response_model_exclude_none=True,
)
async def patch_team(
    team_id: int,
    payload: AcceleratorTeamUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team, notification_ids = await _commit_or_conflict(
        db, update_team(db, team_id=team_id, payload=payload, user=user)
    )
    _schedule_notifications(background_tasks, notification_ids)
    access_role = await team_view_access(db, team=team, user=user)
    return await team_dict(db, team, viewer=user, access_role=access_role)


@router.post(
    "/teams/{team_id}/invitations",
    response_model=AcceleratorTeamInvitationResponse,
    response_model_exclude_none=True,
)
async def invite_team_member(
    team_id: int,
    payload: AcceleratorTeamInvitationCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    invitation, notification_ids = await _commit_or_conflict(
        db,
        create_team_invitation(db, team_id=team_id, payload=payload, user=user),
    )
    _schedule_notifications(background_tasks, notification_ids)
    return await invitation_dict(db, invitation, viewer=user, access_role="resident")


@router.get(
    "/memberships/{membership_id}/team-invitations",
    response_model=AcceleratorTeamInvitationListResponse,
    response_model_exclude_none=True,
)
async def list_membership_team_invitations(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    return await membership_invitation_payload(
        db, membership_id=membership_id, user=user
    )


@router.patch(
    "/team-invitations/{invitation_id}",
    response_model=AcceleratorTeamInvitationResponse,
    response_model_exclude_none=True,
)
async def answer_team_invitation(
    invitation_id: int,
    payload: AcceleratorTeamInvitationUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    invitation, notification_ids = await _commit_or_conflict(
        db,
        respond_team_invitation(
            db, invitation_id=invitation_id, status=payload.status, user=user,
            leave_current_team=payload.leave_current_team, expected_current_team_id=payload.expected_current_team_id
        ),
    )
    _schedule_notifications(background_tasks, notification_ids)
    return await invitation_dict(db, invitation, viewer=user, access_role="resident")


@router.delete(
    "/team-invitations/{invitation_id}",
    response_model=AcceleratorTeamInvitationResponse,
    response_model_exclude_none=True,
)
async def delete_team_invitation(
    invitation_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    invitation, notification_ids = await _commit_or_conflict(
        db, cancel_team_invitation(db, invitation_id=invitation_id, user=user)
    )
    _schedule_notifications(background_tasks, notification_ids)
    return await invitation_dict(db, invitation, viewer=user, access_role="resident")


@router.patch(
    "/team-members/{member_id}",
    response_model=AcceleratorTeamResponse,
    response_model_exclude_none=True,
)
async def patch_team_member(
    member_id: int,
    payload: AcceleratorTeamMemberUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = await _commit_or_conflict(
        db, update_team_member(db, member_id=member_id, payload=payload, user=user)
    )
    return await team_dict(db, team, viewer=user, access_role="resident")


@router.patch(
    "/team-members/{member_id}/contact",
    response_model=AcceleratorTeamResponse,
    response_model_exclude_none=True,
)
async def patch_team_member_contact(
    member_id: int,
    payload: AcceleratorTeamContactUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = await _commit_or_conflict(
        db,
        update_team_member_contact(
            db, member_id=member_id, payload=payload, user=user
        ),
    )
    return await team_dict(db, team, viewer=user, access_role="resident")


@router.delete(
    "/team-members/{member_id}",
    response_model=AcceleratorTeamResponse,
    response_model_exclude_none=True,
)
async def delete_team_member(
    member_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team, notification_ids = await _commit_or_conflict(
        db, remove_team_member(db, member_id=member_id, user=user)
    )
    _schedule_notifications(background_tasks, notification_ids)
    return await team_dict(db, team, viewer=user, access_role="resident")


def _application_contact(
    application: AcceleratorApplication | None,
    person: User,
    profile: AcceleratorMatchProfile | None = None,
) -> dict:
    payload = application.form_payload if application else {}
    competencies = payload.get("competencies") or []
    if isinstance(competencies, str):
        competencies = [item.strip() for item in competencies.split(",") if item.strip()]
    return {
        "name": person.name,
        "email": person.email,
        "telegram": payload.get("telegram") or ("@" + person.username if person.username else None),
        "profile_id": profile.id if profile else None,
        "bio": profile.bio if profile else None,
        "competencies": profile.expertise if profile and profile.expertise else competencies,
        "needs": profile.needs if profile else [],
        "industries": profile.industries if profile else [],
        "goals": profile.goals if profile else [],
    }


def _project_public_description(project: Project | None) -> dict:
    core = (project.passport or {}).get("core", {}) if project else {}
    summary = core.get("problem") or core.get("solution") or "Описание проекта пока не заполнено"
    details = [
        ("Проблема", core.get("problem")),
        ("Решение", core.get("solution")),
        ("Целевая аудитория", core.get("target_audience")),
        ("Стадия", core.get("stage")),
        ("Бизнес-модель", core.get("business_model")),
        ("География", core.get("geo")),
    ]
    return {
        "summary": str(summary)[:280],
        "details": [{"label": label, "value": str(value)} for label, value in details if value],
    }


async def _team_pool_membership(db: AsyncSession, membership_id: int, user: User):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.user_id != user.id or membership.status != "enrolled":
        raise HTTPException(status_code=404, detail="Активное участие не найдено")
    cohort = await get_cohort(db, membership.cohort_id)
    await require_teams_module(db, cohort)
    return membership, cohort


def _candidate_memberships(cohort_id: int, membership_id: int):
    return (select(AcceleratorMembership)
        .join(User, User.id == AcceleratorMembership.user_id)
        .where(AcceleratorMembership.cohort_id == cohort_id,
               AcceleratorMembership.role == "resident", AcceleratorMembership.status == "enrolled",
               AcceleratorMembership.id != membership_id, User.is_active.is_(True), User.deleted_at.is_(None)))


def _can_invite_candidate(own_team_id, candidate_id, candidate_team, candidate_team_size):
    return (candidate_team is None or (candidate_team.id != own_team_id
            and (candidate_team.owner_membership_id != candidate_id or candidate_team_size == 1)))


@router.post("/memberships/{membership_id}/team-pool/find-by-email")
async def find_team_candidate_by_email(
    membership_id: int,
    payload: AcceleratorTeamCandidateLookup,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort = await _team_pool_membership(db, membership_id, user)
    team_member = await active_team_member(db, membership.id)
    team = await db.get(AcceleratorTeam, team_member.team_id) if team_member else None
    if team is None or team.owner_membership_id != membership.id:
        raise HTTPException(status_code=403, detail="Поиск кандидатов доступен капитану команды")
    from main import _check_rate_limit
    _check_rate_limit(f"team-directory:{user.id}")
    email = payload.email.strip().casefold()
    candidate = await db.scalar(_candidate_memberships(cohort.id, membership.id).where(func.lower(User.email) == email).limit(1))
    if candidate is None:
        return {"membership_id": None}
    candidate_member = await active_team_member(db, candidate.id)
    candidate_team = await db.get(AcceleratorTeam, candidate_member.team_id) if candidate_member else None
    size = await active_member_count(db, candidate_team.id) if candidate_team else 0
    can_invite = _can_invite_candidate(team.id, candidate.id, candidate_team, size)
    return {"membership_id": candidate.id if can_invite else None}


@router.get("/memberships/{membership_id}/team-pool")
async def get_team_pool(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort = await _team_pool_membership(db, membership_id, user)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        own_team_member = await active_team_member(db, membership.id)
        active_rows = (await db.execute(select(AcceleratorTeamMember, AcceleratorTeam)
            .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamMember.team_id)
            .where(AcceleratorTeamMember.status == "active", AcceleratorTeam.status == "active",
                   AcceleratorTeam.cohort_id == cohort.id))).all()
        current_teams = {member.membership_id: (member, team) for member, team in active_rows}
        team_counts = {}
        for member, team in active_rows:
            team_counts[team.id] = team_counts.get(team.id, 0) + 1
        teams = list((await db.execute(select(AcceleratorTeam).where(
            AcceleratorTeam.cohort_id == cohort.id,
            AcceleratorTeam.status == "active",
            AcceleratorTeam.owner_membership_id.is_not(None),
        ).order_by(AcceleratorTeam.created_at))).scalars().all())
        team_rows = []
        for team in teams:
            owner = await owner_membership(db, team)
            owner_user = await db.get(User, owner.user_id)
            owner_application = await db.get(AcceleratorApplication, owner.application_id) if owner.application_id else None
            owner_profile = (await db.execute(select(AcceleratorMatchProfile).where(
                AcceleratorMatchProfile.membership_id == owner.id
            ))).scalar_one_or_none()
            project = await db.get(Project, team.project_id) if team.project_id else None
            team_rows.append({
                "id": team.id,
                "name": team.name,
                "max_members": team.max_members,
                "member_count": team_counts.get(team.id, 0),
                "recruiting_open": bool(team.recruiting_open),
                "captain": _application_contact(owner_application, owner_user, owner_profile),
                **_project_public_description(project),
            })
        candidates = []
        if own_team_member and any(
            team.id == own_team_member.team_id and team.owner_membership_id == membership.id
            for team in teams
        ):
            candidate_rows = (await db.execute(
                _candidate_memberships(cohort.id, membership.id)
                .add_columns(User, AcceleratorApplication, AcceleratorMatchProfile, AcceleratorParticipantProfile.profile)
                .outerjoin(AcceleratorApplication, AcceleratorApplication.id == AcceleratorMembership.application_id)
                .outerjoin(AcceleratorMatchProfile, (AcceleratorMatchProfile.membership_id == AcceleratorMembership.id)
                           & AcceleratorMatchProfile.active.is_(True))
                .outerjoin(AcceleratorParticipantProfile, AcceleratorParticipantProfile.membership_id == AcceleratorMembership.id)
                .order_by(User.name, AcceleratorMembership.id)
            )).all()
            for row, person, application, profile, participant_data in candidate_rows:
                current = current_teams.get(row.id)
                current_team = None
                if current:
                    _, source = current
                    if not _can_invite_candidate(own_team_member.team_id, row.id, source, team_counts[source.id]):
                        continue
                    owner = source.owner_membership_id == row.id
                    current_team = {"id":source.id,"name":source.name,"action":"archive" if owner else "leave"}
                contact = _application_contact(application, person, profile)
                if current:
                    # Contact consent inside an existing team does not publish it to other captains.
                    contact.update(email=None, telegram=None)
                education = participant_profile_with_institute(participant_data or {}, application.form_payload if application else None)
                candidates.append({"membership_id": row.id, "current_team": current_team,
                    "institute": education.get("institute"), "education_course": education.get("education_course"), **contact})
        applications = list((await db.execute(select(AcceleratorTeamApplication).where(
            (AcceleratorTeamApplication.membership_id == membership.id)
            | (AcceleratorTeamApplication.team_id.in_([team.id for team in teams if team.owner_membership_id == membership.id]))
        ).order_by(AcceleratorTeamApplication.created_at.desc()))).scalars().all())
        application_rows = []
        for row in applications:
            applicant = await db.get(AcceleratorMembership, row.membership_id)
            person = await db.get(User, applicant.user_id) if applicant else None
            application = await db.get(AcceleratorApplication, applicant.application_id) if applicant and applicant.application_id else None
            team = await db.get(AcceleratorTeam, row.team_id)
            application_rows.append({
                "id": row.id,
                "team_id": row.team_id,
                "team_name": team.name if team else "Команда",
                "membership_id": row.membership_id,
                "applicant": _application_contact(application, person) if person else None,
                "message": row.message,
                "desired_role": row.desired_role,
                "transfer_context": row.transfer_context,
                "status": row.status,
                "created_at": row.created_at,
                "can_respond": bool(team and team.owner_membership_id == membership.id and row.status == "pending"),
                "can_cancel": bool(row.membership_id == membership.id and row.status == "pending"),
            })
        return {"teams": team_rows, "candidates": candidates, "applications": application_rows}
    return await cached_snapshot(cohort.id, f"resident:get_team_pool:membership:{membership_id}:user:{user.id}", snapshot)


@router.post("/teams/{team_id}/applications")
async def create_team_application(
    team_id: int,
    payload: AcceleratorTeamApplicationCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Команда не найдена")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    ensure_team_mutable(team, cohort)
    if not team.recruiting_open:
        raise HTTPException(status_code=409, detail="Команда закрыла набор")
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ).with_for_update())).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=403, detail="Заявку может подать резидент потока")
    from accelerator_team_transfer import capture_transfer_consent, ensure_join_capacity
    transfer_context = await capture_transfer_consent(db, membership.id, team.id,
        payload.leave_current_team, payload.expected_current_team_id)
    pending = (await db.execute(select(AcceleratorTeamApplication.id).where(
        AcceleratorTeamApplication.membership_id == membership.id,
        AcceleratorTeamApplication.status == "pending",
    ))).scalar_one_or_none()
    if pending is not None:
        raise HTTPException(status_code=409, detail="У вас уже есть заявка, ожидающая решения. Сначала отзовите её.")
    await ensure_join_capacity(db, team, membership.id)
    row = AcceleratorTeamApplication(
        team_id=team.id,
        membership_id=membership.id,
        message=(payload.message or "").strip() or None,
        desired_role=(payload.desired_role or "").strip() or None,
        transfer_context=transfer_context,
    )
    db.add(row)
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id, actor_user_id=user.id,
              action="team.application_created", target_type="team_application", details={"team_id": team.id, "transfer_context": transfer_context})
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Заявка уже отправлена. Обновите страницу.") from exc
    await db.refresh(row)
    return {"id": row.id, "status": row.status}


@router.patch("/team-applications/{application_id}")
async def respond_team_application(
    application_id: int,
    payload: AcceleratorTeamApplicationUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
    background_tasks: BackgroundTasks = None,
):
    from accelerator_team_transfer import lock_join_context, complete_team_join

    async def operation():
        row = await db.get(AcceleratorTeamApplication, application_id)
        if not row:
            raise HTTPException(404, "Заявка не найдена")
        applicant, team = await lock_join_context(db, row.membership_id, row.team_id)
        row = (await db.execute(select(AcceleratorTeamApplication).where(
            AcceleratorTeamApplication.id == application_id).with_for_update()
            .execution_options(populate_existing=True))).scalar_one()
        cohort = await get_cohort(db, team.cohort_id)
        await require_teams_module(db, cohort)
        ensure_team_mutable(team, cohort)
        owner = await owner_membership(db, team, lock=True)
        if payload.status == "cancelled" and applicant.user_id != user.id:
            raise HTTPException(403, "Отозвать заявку может только её автор")
        if payload.status in {"accepted", "declined"} and owner.user_id != user.id:
            raise HTTPException(403, "Решение принимает капитан команды")
        if row.status != "pending":
            raise HTTPException(409, "Решение по заявке уже принято")
        previous_project_id = applicant.project_id
        notifications = []
        if payload.status == "accepted":
            if owner.status != "enrolled":
                raise HTTPException(409, "Участие капитана не активно")
            notifications = await complete_team_join(db, candidate=applicant, target=team, cohort=cohort,
                actor_user_id=user.id, transfer_context=row.transfer_context,
                application_id=row.id, title=row.desired_role)
        row.status = payload.status
        row.responded_by_user_id = user.id
        row.responded_at = datetime.utcnow()
        add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id, actor_user_id=user.id,
            action=f"team.application_{payload.status}", target_type="team_application", target_id=row.id,
            details={"team_id":team.id,"membership_id":applicant.id,
                     "previous_project_id":previous_project_id,"project_id":applicant.project_id,
                     "transfer_context":row.transfer_context})
        await db.flush()
        return {"id":row.id,"status":row.status}, notifications

    result, notifications = await _commit_or_conflict(db, operation())
    if background_tasks is not None:
        _schedule_notifications(background_tasks, notifications)
    return result


@router.patch("/teams/{team_id}/captain")
async def transfer_team_captain(
    team_id: int,
    payload: AcceleratorTeamCaptainTransfer,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    team = (await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.id == team_id
    ).with_for_update())).scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Команда не найдена")
    cohort = await get_cohort(db, team.cohort_id)
    await require_teams_module(db, cohort)
    old_owner = await require_owner(db, team=team, user=user, cohort=cohort)
    target = (await db.execute(select(AcceleratorTeamMember).where(
        AcceleratorTeamMember.team_id == team.id,
        AcceleratorTeamMember.membership_id == payload.membership_id,
        AcceleratorTeamMember.status == "active",
    ).with_for_update())).scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=422, detail="Новый капитан должен состоять в команде")
    old_member = (await db.execute(select(AcceleratorTeamMember).where(
        AcceleratorTeamMember.team_id == team.id,
        AcceleratorTeamMember.membership_id == old_owner.id,
        AcceleratorTeamMember.status == "active",
    ).with_for_update())).scalar_one()
    old_member.role = "cofounder"
    target.role = "owner"
    team.owner_membership_id = target.membership_id
    # Imported team projects follow the captain so a former member cannot
    # retain owner access after leaving the team.
    from models import ProjectTree, AcceleratorProjectMember
    related_ids = set((await db.execute(select(AcceleratorProjectMember.project_id).where(
        AcceleratorProjectMember.team_id == team.id, AcceleratorProjectMember.status == 'active'))).scalars().all())
    if team.project_id:
        related_ids.add(team.project_id)
    target_membership = await db.get(AcceleratorMembership, target.membership_id)
    for project_id in related_ids:
        # A secondary passport may be shared with only a subset of the team.
        if project_id != team.project_id:
            target_grant = (await db.execute(select(AcceleratorProjectMember.id).where(
                AcceleratorProjectMember.project_id == project_id, AcceleratorProjectMember.membership_id == target.membership_id,
                AcceleratorProjectMember.team_id == team.id, AcceleratorProjectMember.status == 'active'))).scalar_one_or_none()
            if target_grant is None:
                raise HTTPException(409, 'Новый капитан должен иметь доступ ко всем связанным паспортам; сначала уточните состав проектов')
        tree = (await db.execute(select(ProjectTree).where(ProjectTree.project_id == project_id))).scalar_one_or_none()
        project = await db.get(Project, project_id)
        if project and project.user_id == old_owner.user_id:
            project.user_id = target_membership.user_id
            if tree:
                tree.user_id = target_membership.user_id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id, actor_user_id=user.id,
              action="team.captain_transferred", target_type="team", target_id=team.id,
              details={"from_membership_id": old_owner.id, "to_membership_id": target.membership_id})
    await db.commit()
    return await team_dict(db, team, viewer=user, access_role="resident")
