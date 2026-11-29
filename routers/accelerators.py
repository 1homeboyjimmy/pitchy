from __future__ import annotations

from accelerator_attendance_reporting import attendance_summaries, effective_attendance_records, validate_attendance_policy
from accelerator_team_roster import active_team_roster
from accelerator_team_service import pending_team_application_summary

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging
import os
import re
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from email_validator import EmailNotValidError, validate_email
from dateutil.parser import parse as parse_date
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from project_breakdown import accelerator_project_description
from accelerator_project_selection import ResidentProjectSelection, project_options, select_project

from accelerator_service import (
    add_audit,
    accelerator_membership_quota_snapshot,
    accelerator_quota_snapshot,
    assign_quota_override,
    has_active_personal_override,
    is_accelerator_organizer,
    membership_tracker_user_ids,
    membership_trackers_batch,
    accelerator_membership_quotas_batch,
    normalize_resident_limits,
    require_cohort_manager,
    require_cohort_reader,
    require_tracker_membership_access,
    tracker_membership_ids,
)
from accelerator_project_audit_service import discuss_project_audit, generate_project_audit
from accelerator_csv import csv_content, csv_datetime, csv_filename
from accelerator_form_import import parse_form_export
from accelerator_homework_service import (submission_context, scoped_submission, participant_results,
    attribution_ids, readable_attempts, effective_due_at, exception_rule, attempt_status)
from models import AcceleratorHomeworkParticipant, AcceleratorHomeworkException
from schemas.accelerators import HomeworkExceptionUpsert, HomeworkCreditGrant


from accelerator_program_progress_service import (
    ProgramProgressService,
    stage_completion_policy,
)
from accelerator_tracking_signals_service import TrackingSignalsService
from accelerator_tracking_facts import load_tracking_facts
from accelerator_application_service import (
    MANAGER_TRANSITIONS,
    accept_invitation,
    approve_application,
    create_application_invitation,
    record_application_event,
    transition_application,
)
from accelerator_notification_service import enqueue_notification, process_notification_event
from accelerator_team_service import handle_membership_lifecycle_transition
from auth import get_async_current_user, require_async_admin
from db_async import get_async_db
from email_templates import accelerator_invitation_reminder
from llm_client import get_instructor_client
from models import (
    Accelerator,
    AcceleratorApplication,
    AcceleratorApplicationEvent,
    AcceleratorApplicationFormVersion,
    AcceleratorAuditLog,
    AcceleratorAttendanceRecord,
    AcceleratorArtifact,
    AcceleratorCohort,
    AcceleratorDemoDay,
    AcceleratorDemoDayExpert,
    AcceleratorDemoDayProject,
    AcceleratorDemoDayScore,
    AcceleratorEvent,
    AcceleratorEventChange,
    AcceleratorEventHomeworkLink,
    AcceleratorFile,
    AcceleratorInvitation,
    AcceleratorHomeworkAssignment,
    AcceleratorHomeworkAttempt,
    AcceleratorHomeworkSubmission,
    AcceleratorHomeworkTarget,
    AcceleratorMembership,
    AcceleratorMembershipEvent,
    AcceleratorMatch,
    AcceleratorMatchProfile,
    AcceleratorNotification,
    AcceleratorNotificationOutbox,
    AcceleratorOrganization,
    AcceleratorProgramConfig,
    AcceleratorProgramAction,
    AcceleratorProgramMaterial,
    AcceleratorProgramMaterialProgress,
    AcceleratorProgramStage,
    AcceleratorProgramStageProgress,
    AcceleratorParticipantProfile,
    AcceleratorProgressCheckin,
    AcceleratorProjectAudit,
    AcceleratorProjectAuditTaskLink,
    AcceleratorRecommendation,
    AcceleratorRecommendationDismissal,
    AcceleratorResidentQuotaOverride,
    AcceleratorStaff,
    AcceleratorTrackingFeedback,
    AcceleratorTrackingSignalState,
    AcceleratorTrackingTask,
    AcceleratorTodayRecommendationCache,
    AcceleratorTrackerAssignment,
    AcceleratorTeam,
    AcceleratorTeamMember,
    AcceleratorTeamTrackerAssignment,
    Project,
    User,
)
from schemas.accelerators import (
    AcceleratorCreate,
    AcceleratorSetupCreate,
    AcceleratorUpdate,
    ApplicationRevisionUpdate,
    ApplicationFormDraftUpdate,
    ApplicationCreate,
    ApplicationReview,
    ApplicationStatusUpdate,
    CohortCreate,
    CohortUpdate,
    CohortQuotaAssign,
    CohortExpertAssign,
    InvitationAccept,
    HomeworkAssignmentCreate,
    HomeworkPitchyCohortUpdate,
    HomeworkPitchyToolsUpdate,
    HomeworkReview,
    HomeworkSubmissionUpsert,
    AttendanceMark,
    EventCreate,
    EventDetailsUpdate,
    EventCancel,
    EventFollowupUpdate,
    EventReschedule,
    FeedbackRead,
    OrganizationCreate,
    OrganizerAssign,
    TrackerAssign,
    TrackerAssignmentsUpdate,
    MembershipTrackerUpdate,
    ProgramConfigUpdate,
    ProgramMaterialCreate,
    ProgramStageCreate,
    ProgramStageManualComplete,
    ProgramStageReorder,
    ProgramStageWaive,
    RecommendationCreate,
    TodayAIRecommendationSelection,
    PublicApplicationCreate,
    ResidentQuotaAssign,
    StatusUpdate,
    MembershipStatusUpdate,
    ProgressCheckinUpsert,
    TrackingFeedbackCreate,
    TrackingSignalStateUpdate,
    TrackingTaskBulkCreate,
    TrackingTaskCreate,
    TrackingTaskUpdate,
    ProjectAuditChatRequest,
    ProjectAuditCreate,
    ProjectAuditTaskCreate,
    DemoDayCreate,
    DemoDayExpertAssign,
    DemoDayMaterialsUpdate,
    DemoDayProjectDecision,
    DemoDayProjectSelect,
    DemoDayScoreUpsert,
    DemoDayStatusUpdate,
    MatchProfileData,
    MatchPoolProfileCreate,
    MatchCreate,
    MatchStatusUpdate,
)


router = APIRouter(prefix="/api/accelerators", tags=["accelerators"])

from accelerator_participant_service import ParticipantProfileUpdate, participant_profile_with_institute


@router.patch("/memberships/{membership_id}/participant-profile")
async def update_participant_profile(
    membership_id: int, payload: ParticipantProfileUpdate,
    user: User = Depends(get_async_current_user), db: AsyncSession = Depends(get_async_db),
):
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == membership_id
    ).with_for_update())).scalar_one_or_none()
    if not membership:
        raise HTTPException(404, "Участник не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    manager = user.is_admin or await is_accelerator_organizer(db, user.id, cohort.accelerator_id)
    if membership.user_id != user.id and not manager:
        raise HTTPException(403, "Нет доступа к профилю")
    updates = payload.model_dump(exclude_unset=True)
    if "tags" in updates and not manager:
        raise HTTPException(403, "Теги назначает организатор")
    if "tags" in updates and updates["tags"] is None:
        raise HTTPException(422, "Укажите список тегов")
    row = (await db.execute(select(AcceleratorParticipantProfile).where(
        AcceleratorParticipantProfile.membership_id == membership.id
    ))).scalar_one_or_none()
    if not row:
        row = AcceleratorParticipantProfile(membership_id=membership.id, profile={}, visibility={"organizer": True, "mentor": False, "public": False})
        db.add(row)
    profile = {**(row.profile or {}), **updates}
    if "institute" in updates:
        profile.pop("university", None)
    row.profile = profile
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id, actor_user_id=user.id,
              action="participant.profile_updated", target_type="membership", target_id=membership.id,
              details={"fields": sorted(updates)})
    await db.commit()
    return {"profile": row.profile}
logger = logging.getLogger("app.accelerator_project_audit")

DEFAULT_MODULES = {
    "applications": True,
    "program": True,
    "program_progress": True,
    "homework": False,
    "attendance": False,
    "progress_tracking": False,
    "trackers": True,
    "matchmaking": False,
    "project_audit": False,
    "demo_day": False,
    "pitchy_artifacts": False,
    "alumni": False,
}
LOCKED_BASE_MODULES = {"applications": True, "program": True}
COHORT_STATUS_TRANSITIONS = {
    "draft": {"accepting", "archived"},
    "accepting": {"draft", "active", "archived"},
    "active": {"completed", "archived"},
    "completed": {"archived"},
    "archived": set(),
}
MEMBERSHIP_STATUS_TRANSITIONS = {
    # The resident confirms joining the cohort themselves. Managers may only
    # withdraw an accepted invitation; they do not perform a second enrollment.
    "accepted": {"withdrawn"},
    "enrolled": {"suspended", "completed", "withdrawn"},
    "suspended": {"enrolled", "withdrawn"},
    "completed": set(),
    "withdrawn": set(),
}


def require_global_admin_user(user: User) -> None:
    """Defense in depth for business operations reserved for Pitchy admins."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Требуются права главного администратора")


def accelerator_dict(row: Accelerator) -> dict:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "name": row.name,
        "organization": row.organization,
        "description": row.description,
        "status": row.status,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def cohort_dict(row: AcceleratorCohort) -> dict:
    return {
        "id": row.id,
        "accelerator_id": row.accelerator_id,
        "name": row.name,
        "status": row.status,
        "timezone": row.timezone,
        "attendance_scope": row.attendance_scope,
        "attendance_policy": row.attendance_policy,
        "starts_at": row.starts_at,
        "ends_at": row.ends_at,
        "application_form_schema": row.application_form_schema or {},
        "application_form_version": row.application_form_version,
        "application_form_draft_revision": row.application_form_draft_revision,
        "application_form_has_draft": row.application_form_draft is not None,
        "homework_pitchy_enabled": bool(row.homework_pitchy_enabled),
        "default_quota_config": row.default_quota_config,
        "project_audit_limit": row.project_audit_limit,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def application_dict(row: AcceleratorApplication) -> dict:
    return {
        "id": row.id,
        "cohort_id": row.cohort_id,
        "user_id": row.user_id,
        "project_id": row.project_id,
        "applicant_name": row.applicant_name,
        "applicant_email": row.applicant_email,
        "application_type": row.application_type,
        "status": row.status,
        "form_payload": row.form_payload or {},
        "form_version": row.form_version,
        "form_schema_snapshot": row.form_schema_snapshot or {},
        "source_type": row.source_type,
        "source_batch_id": row.source_batch_id,
        "source_row": row.source_row,
        "reviewed_by_user_id": row.reviewed_by_user_id,
        "review_comment": row.review_comment,
        "submitted_at": row.submitted_at,
        "reviewed_at": row.reviewed_at,
        "privacy_consent_at": row.privacy_consent_at,
        "program_rules_consent_at": row.program_rules_consent_at,
    }


@router.post("/cohorts/{cohort_id}/applications/import")
async def import_application_answers(
    cohort_id: int,
    file: UploadFile = File(...),
    mapping_json: str = Form("{}"),
    sheet: str = Form(""),
    source: str = Form("other"),
    default_type: str = Form(""),
    commit: bool = Form(False),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if source not in {"google_forms", "yandex_forms", "other"}:
        raise HTTPException(422, "Неизвестный источник ответов")
    content = await file.read(5_000_001)
    parsed = parse_form_export(content, file.filename or "", sheet)
    try:
        mapping = json.loads(mapping_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(422, "Некорректное сопоставление столбцов") from exc
    if not isinstance(mapping, dict):
        raise HTTPException(422, "Некорректное сопоставление столбцов")
    headers = parsed["headers"]
    if not mapping:
        if commit:
            raise HTTPException(422, "Сначала сопоставьте столбцы")
        return {
            "headers": headers, "sheets": parsed["sheets"], "sheet": parsed["sheet"],
            "sample": parsed["rows"][:5], "total": len(parsed["rows"]),
        }
    for field_name, column in mapping.items():
        if field_name not in {"name", "email", "type", "project_name", "submitted_at"} or not isinstance(column, int) or isinstance(column, bool) or column < 0 or column >= len(headers):
            raise HTTPException(422, "Некорректное сопоставление столбцов")
    if "name" not in mapping or "email" not in mapping or len(set(mapping.values())) != len(mapping):
        raise HTTPException(422, "Укажите отдельные столбцы имени и email")
    if "type" not in mapping and default_type not in {"project", "participant"}:
        raise HTTPException(422, "Выберите тип заявок без отдельного столбца")
    batch_id = hashlib.sha256(content + parsed["sheet"].encode()).hexdigest()
    previous = (await db.execute(select(AcceleratorApplication.applicant_email, AcceleratorApplication.source_batch_id, AcceleratorApplication.source_row).where(
        AcceleratorApplication.cohort_id == cohort.id
    ))).all()
    known_emails = {email.casefold() for email, _, _ in previous if email}
    known_rows = {(batch, row) for _, batch, row in previous if batch and row}
    columns = [
        (index, "project_name" if index == mapping.get("project_name") else "external_" + str(index), label)
        for index, label in enumerate(headers) if index not in {mapping.get("name"), mapping.get("email"), mapping.get("type"), mapping.get("submitted_at")}
    ]
    schema_snapshot = {
        "title": "Импортированные ответы",
        "source": source,
        "fields": [{"key": key, "label": label, "type": "textarea"} for _, key, label in columns],
    }
    report = []
    counts = {"ready": 0, "duplicate": 0, "invalid": 0, "imported": 0}
    pending = []
    for offset, values in zip(parsed["row_numbers"], parsed["rows"]):
        name = values[mapping["name"]].strip()
        raw_email = values[mapping["email"]].strip()
        reason = ""
        try:
            email = validate_email(raw_email, check_deliverability=False).normalized.casefold()
        except EmailNotValidError:
            email = ""
            reason = "Некорректный email"
        if not name:
            reason = "Не указано имя"
        row_type = values[mapping["type"]].strip().casefold() if "type" in mapping else default_type
        if row_type in {"с проектом", "проект", "project"}:
            row_type = "project"
        elif row_type in {"без проекта", "участник", "participant"}:
            row_type = "participant"
        else:
            reason = "Не указан тип заявки"
        submitted_at = datetime.utcnow()
        if "submitted_at" in mapping and values[mapping["submitted_at"]].strip():
            try:
                parsed_date = parse_date(values[mapping["submitted_at"]])
                submitted_at = parsed_date.astimezone(timezone.utc).replace(tzinfo=None) if parsed_date.tzinfo else parsed_date
            except (ValueError, OverflowError):
                reason = "Некорректная дата подачи"
        duplicate = email in known_emails or (batch_id, offset) in known_rows
        state = "invalid" if reason else "duplicate" if duplicate else "ready"
        counts[state] += 1
        report.append({"row": offset, "name": name, "email": raw_email, "status": state, "reason": reason or ("Ответ уже есть в потоке" if duplicate else "")})
        if state == "ready":
            known_emails.add(email)
            pending.append(AcceleratorApplication(
                cohort_id=cohort.id, applicant_name=name, applicant_email=email,
                application_type=row_type, status="submitted",
                form_payload={key: values[index] for index, key, _ in columns},
                form_version=0, form_schema_snapshot=schema_snapshot,
                source_type=source, source_batch_id=batch_id, source_row=offset,
                submitted_at=submitted_at,
            ))
    if commit and pending:
        db.add_all(pending)
        try:
            await db.flush()
            add_audit(
                db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                actor_user_id=user.id, action="application.imported",
                target_type="cohort", target_id=cohort.id,
                details={"batch_id": batch_id, "source": source, "count": len(pending)},
            )
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(409, "Данные изменились во время импорта. Проверьте файл повторно.") from exc
        counts["imported"] = len(pending)
    return {
        "headers": headers, "sheets": parsed["sheets"], "sheet": parsed["sheet"],
        "batch_id": batch_id, "total": len(parsed["rows"]),
        "counts": counts, "rows": report[:200], "truncated": len(report) > 200,
    }


async def require_homework_module(db: AsyncSession, cohort: AcceleratorCohort) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="homework", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("homework"):
        raise HTTPException(status_code=409, detail="Модуль домашних заданий не включён для этого потока")
    return config


async def require_attendance_module(db: AsyncSession, cohort: AcceleratorCohort) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="attendance", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("attendance"):
        raise HTTPException(status_code=409, detail="Модуль посещаемости не включён для этого потока")
    return config


async def require_progress_tracking_module(
    db: AsyncSession, cohort: AcceleratorCohort
) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="progress_tracking", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("progress_tracking"):
        raise HTTPException(status_code=409, detail="Модуль трекинга прогресса не включён для этого потока")
    return config


async def require_project_audit_module(
    db: AsyncSession, cohort: AcceleratorCohort
) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="project_audit", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("project_audit"):
        raise HTTPException(status_code=409, detail="Модуль аудита проекта не включён для этого потока")
    return config


async def require_demo_day_module(
    db: AsyncSession, cohort: AcceleratorCohort
) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="demo_day", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("demo_day"):
        raise HTTPException(status_code=409, detail="Модуль демо-дня не включён для этого потока")
    return config


async def require_pitchy_artifacts_module(
    db: AsyncSession, cohort: AcceleratorCohort
) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="pitchy_artifacts", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("pitchy_artifacts"):
        raise HTTPException(
            status_code=409,
            detail="Связка с инструментами Pitchy не включена для этого потока",
        )
    return config


async def require_matchmaking_module(
    db: AsyncSession, cohort: AcceleratorCohort
) -> AcceleratorProgramConfig:
    from accelerator_operations_service import ensure_module_runtime_enabled

    await ensure_module_runtime_enabled(db, module_key="matchmaking", cohort=cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    if not config or not (config.modules or {}).get("matchmaking"):
        raise HTTPException(status_code=409, detail="Модуль матчмейкинга не включён для этого потока")
    return config


async def get_resident_membership(
    db: AsyncSession, membership_id: int, user: User, *, enrolled: bool = True
) -> AcceleratorMembership:
    membership = await db.get(AcceleratorMembership, membership_id)
    if (
        not membership
        or membership.user_id != user.id
        or membership.role != "resident"
        or (enrolled and membership.status != "enrolled")
    ):
        raise HTTPException(status_code=404, detail="Участие не найдено")
    return membership


def program_material_dict(row: AcceleratorProgramMaterial, completed_ids: set[int] | None = None) -> dict:
    return {
        "id": row.id,
        "title": row.title,
        "kind": row.kind,
        "url": row.url,
        "content": row.content,
        "position": row.position,
        "required": row.required,
        "completed": row.id in completed_ids if completed_ids is not None else False,
    }


async def stage_materials(db: AsyncSession, stage_id: int) -> list[AcceleratorProgramMaterial]:
    return list((await db.execute(select(AcceleratorProgramMaterial).where(
        AcceleratorProgramMaterial.stage_id == stage_id
    ).order_by(AcceleratorProgramMaterial.position))).scalars().all())


async def stage_timeline(
    db: AsyncSession,
    stage: AcceleratorProgramStage,
    *,
    published_only: bool,
) -> list[dict]:
    materials = await stage_materials(db, stage.id)
    homework_query = select(AcceleratorHomeworkAssignment).where(
        AcceleratorHomeworkAssignment.stage_id == stage.id,
        AcceleratorHomeworkAssignment.status != "archived",
    )
    event_query = select(AcceleratorEvent).where(
        AcceleratorEvent.stage_id == stage.id,
        AcceleratorEvent.status != "archived",
    )
    if published_only:
        homework_query = homework_query.where(
            AcceleratorHomeworkAssignment.status == "published"
        )
        event_query = event_query.where(
            AcceleratorEvent.status.in_(("published", "completed", "cancelled"))
        )
    homework = (await db.execute(homework_query)).scalars().all()
    events = (await db.execute(event_query)).scalars().all()
    timeline = [{
        "key": f"material:{material.id}",
        "kind": "material",
        "id": material.id,
        "title": material.title,
        "sort_at": stage.unlock_at,
        "required": material.required,
        "status": None,
    } for material in materials]
    timeline.extend({
        "key": f"homework:{assignment.id}",
        "kind": "homework",
        "id": assignment.id,
        "title": assignment.title,
        "sort_at": assignment.due_at,
        "required": True,
        "status": assignment.status,
    } for assignment in homework)
    timeline.extend({
        "key": f"event:{event.id}",
        "kind": "event",
        "id": event.id,
        "title": event.title,
        "sort_at": event.starts_at,
        "required": False,
        "status": event.status,
        "event_format": event.event_format,
    } for event in events)
    return sorted(
        timeline,
        key=lambda item: (
            item["sort_at"] is None,
            item["sort_at"] or datetime.max,
            item["kind"],
            item["id"],
        ),
    )


async def ensure_stage_for_cohort(
    db: AsyncSession, stage_id: int | None, cohort_id: int
) -> AcceleratorProgramStage | None:
    if stage_id is None:
        return None
    stage = await db.get(AcceleratorProgramStage, stage_id)
    if not stage or stage.cohort_id != cohort_id:
        raise HTTPException(status_code=422, detail="Этап программы не относится к этому потоку")
    return stage


async def get_homework_assignment_or_404(db: AsyncSession, assignment_id: int) -> AcceleratorHomeworkAssignment:
    assignment = await db.get(AcceleratorHomeworkAssignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=404, detail="Домашнее задание не найдено")
    return assignment


async def validate_homework_targets(
    db: AsyncSession, cohort_id: int, membership_ids: list[int]
) -> list[AcceleratorMembership]:
    if not membership_ids:
        return []
    rows = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id.in_(membership_ids),
        AcceleratorMembership.cohort_id == cohort_id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalars().all()
    if {row.id for row in rows} != set(membership_ids):
        raise HTTPException(status_code=422, detail="Часть выбранных резидентов не зачислена в этот поток")
    return rows


async def homework_recipients(
    db: AsyncSession, assignment: AcceleratorHomeworkAssignment
) -> list[tuple[AcceleratorMembership, User]]:
    query = (
        select(AcceleratorMembership, User)
        .join(User, User.id == AcceleratorMembership.user_id)
        .where(
            AcceleratorMembership.cohort_id == assignment.cohort_id,
            AcceleratorMembership.role == "resident",
            AcceleratorMembership.status == "enrolled",
            User.deleted_at.is_(None),
            User.is_active.is_(True),
        )
    )
    if assignment.audience == "selected":
        target_ids = select(AcceleratorHomeworkTarget.membership_id).where(
            AcceleratorHomeworkTarget.assignment_id == assignment.id
        )
        query = query.where(AcceleratorMembership.id.in_(target_ids))
    return list((await db.execute(query.order_by(AcceleratorMembership.id))).all())


def homework_submission_dict(row: AcceleratorHomeworkSubmission, *, resident: User | None = None) -> dict:
    return {
        "id": row.id,
        "assignment_id": row.assignment_id,
        "membership_id": row.membership_id,
        "team_id": row.team_id,
        "context": row.context or {},
        "resident": ({"id": resident.id, "name": resident.name, "email": resident.email} if resident else None),
        "answer_text": row.answer_text,
        "attachments": row.attachments or [],
        "quiz_answers": row.quiz_answers or {},
        "score": row.score,
        "passed": row.passed,
        "status": row.status,
        "attempt_count": row.attempt_count,
        "submitted_at": row.submitted_at,
        "reviewed_by_user_id": row.reviewed_by_user_id,
        "review_comment": row.review_comment,
        "reviewed_at": row.reviewed_at,
        "is_late": False,
    }


def homework_display_status(
    assignment: AcceleratorHomeworkAssignment,
    submission: AcceleratorHomeworkSubmission | None,
) -> str:
    if submission:
        if assignment.assignment_type == "quiz" and submission.passed is False:
            return "needs_revision"
        return {
            "submitted": "review_pending",
            "needs_revision": "needs_revision",
            "accepted": "accepted",
        }.get(submission.status, submission.status)
    if assignment.due_at and assignment.due_at < datetime.utcnow():
        return "overdue"
    return "not_started"


async def homework_review_access(
    db: AsyncSession,
    *,
    user: User,
    cohort: AcceleratorCohort,
    submission: AcceleratorHomeworkSubmission,
) -> str:
    if user.is_admin or await is_accelerator_organizer(
        db, user.id, cohort.accelerator_id
    ):
        return "manager"
    if submission.team_id is not None:
        assigned = (await db.execute(
            select(AcceleratorTeamTrackerAssignment.id).where(
                AcceleratorTeamTrackerAssignment.team_id == submission.team_id,
                AcceleratorTeamTrackerAssignment.tracker_user_id == user.id,
            )
        )).scalar_one_or_none()
        if assigned is not None:
            return "tracker"
        raise HTTPException(
            status_code=403,
            detail="Командный ответ проверяет назначенный трекер команды",
        )
    membership = await db.get(AcceleratorMembership, submission.membership_id)
    if membership and membership.id in await tracker_membership_ids(
        db, user.id, cohort.id
    ):
        return "tracker"
    raise HTTPException(status_code=403, detail="Нет доступа к проверке этого ответа")


def homework_quiz_results(
    assignment: AcceleratorHomeworkAssignment,
    attempt: AcceleratorHomeworkAttempt,
) -> list[dict]:
    answers = attempt.quiz_answers or {}
    result = []
    for question in assignment.quiz_config or []:
        question_id = str(question.get("id") or "")
        selected_id = answers.get(question_id)
        options = question.get("options") or []
        selected = next(
            (option for option in options if str(option.get("id")) == selected_id),
            None,
        )
        correct = next(
            (option for option in options if option.get("correct") is True),
            None,
        )
        result.append({
            "question_id": question_id,
            "prompt": question.get("prompt"),
            "selected_option_id": selected_id,
            "selected_option_label": selected.get("label") if selected else None,
            "correct_option_id": str(correct.get("id")) if correct else None,
            "correct_option_label": correct.get("label") if correct else None,
            "correct": bool(
                selected_id is not None
                and correct
                and selected_id == str(correct.get("id"))
            ),
        })
    return result


async def get_accelerator_or_404(db: AsyncSession, accelerator_id: int) -> Accelerator:
    row = await db.get(Accelerator, accelerator_id)
    if not row:
        raise HTTPException(status_code=404, detail="Акселератор не найден")
    return row


async def get_cohort_or_404(db: AsyncSession, cohort_id: int) -> AcceleratorCohort:
    row = await db.get(AcceleratorCohort, cohort_id)
    if not row:
        raise HTTPException(status_code=404, detail="Поток не найден")
    return row


def require_mutable_cohort(cohort: AcceleratorCohort) -> None:
    if cohort.status in {"completed", "archived"}:
        raise HTTPException(
            status_code=409,
            detail="Завершённый поток доступен только для просмотра",
        )


def validate_application_form(schema: dict, payload: dict, application_type: str = "project") -> None:
    if not isinstance(payload, dict) or not payload:
        raise HTTPException(status_code=422, detail="Заявка должна содержать заполненную форму")
    required = set(schema.get("required") or []) if isinstance(schema, dict) else set()
    fields = schema.get("fields") or [] if isinstance(schema, dict) else []
    hidden_keys: set[str] = set()
    for field in fields:
        if not isinstance(field, dict) or not field.get("key"):
            continue
        application_types = field.get("application_types")
        if application_types and application_type not in application_types:
            hidden_keys.add(field["key"])
            continue
        if field.get("required"):
            required.add(field["key"])
        value = payload.get(field["key"])
        if field.get("type") == "file" and value not in (None, "", []):
            if not isinstance(value, list) or len(value) > 5 or any(
                not isinstance(item, str) or not item.startswith("/api/accelerators/files/")
                for item in value
            ):
                raise HTTPException(status_code=422, detail=f"Поле {field['key']}: прикрепите не более пяти загруженных файлов")
    required -= hidden_keys
    missing = [key for key in sorted(required) if payload.get(key) in (None, "", [])]
    if missing:
        raise HTTPException(status_code=422, detail=f"Не заполнены обязательные поля: {', '.join(missing)}")


ACCELERATOR_UPLOAD_DIR = Path(os.getenv("ACCELERATOR_UPLOAD_DIR", "accelerator_uploads"))
ACCELERATOR_FILE_RULES = {
    ".jpg": ("image/jpeg", 10), ".jpeg": ("image/jpeg", 10),
    ".png": ("image/png", 10), ".webp": ("image/webp", 10),
    ".pdf": ("application/pdf", 25),
    ".doc": ("application/msword", 25),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", 25),
    ".xls": ("application/vnd.ms-excel", 25),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 25),
    ".csv": ("text/csv", 25),
    ".ppt": ("application/vnd.ms-powerpoint", 50),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", 50),
    ".txt": ("text/plain", 10), ".md": ("text/markdown", 10),
    ".mp3": ("audio/mpeg", 100), ".wav": ("audio/wav", 100),
    ".m4a": ("audio/mp4", 100),
    ".mp4": ("video/mp4", 500), ".mov": ("video/quicktime", 500),
    ".webm": ("video/webm", 500),
}


def accelerator_file_signature_matches(extension: str, head: bytes) -> bool:
    if extension in {".txt", ".md", ".csv"}:
        return b"\x00" not in head
    if extension in {".doc", ".xls", ".ppt"}:
        return head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    if extension in {".docx", ".xlsx", ".pptx"}:
        return head.startswith(b"PK\x03\x04")
    checks = {
        ".jpg": head.startswith(b"\xff\xd8\xff"),
        ".jpeg": head.startswith(b"\xff\xd8\xff"),
        ".png": head.startswith(b"\x89PNG\r\n\x1a\n"),
        ".webp": head.startswith(b"RIFF") and head[8:12] == b"WEBP",
        ".pdf": head.startswith(b"%PDF-"),
        ".mp3": head.startswith(b"ID3") or head.startswith((b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")),
        ".wav": head.startswith(b"RIFF") and head[8:12] == b"WAVE",
        ".m4a": head[4:8] == b"ftyp",
        ".mp4": head[4:8] == b"ftyp",
        ".mov": head[4:8] == b"ftyp",
        ".webm": head.startswith(b"\x1a\x45\xdf\xa3"),
    }
    return checks.get(extension, False)


async def save_accelerator_file(
    db: AsyncSession,
    *,
    cohort: AcceleratorCohort,
    upload: UploadFile,
    purpose: str,
    uploader_user_id: int | None,
) -> AcceleratorFile:
    stale_rows = list((await db.execute(select(AcceleratorFile).where(
        AcceleratorFile.application_id.is_(None),
        AcceleratorFile.submission_id.is_(None),
        AcceleratorFile.purpose.notin_(("event", "program", "attendance_correction")),
        AcceleratorFile.created_at < datetime.utcnow() - timedelta(hours=24),
    ).limit(200))).scalars().all())
    for stale in stale_rows:
        (ACCELERATOR_UPLOAD_DIR / stale.stored_name).unlink(missing_ok=True)
        await db.delete(stale)
    original_name = Path(upload.filename or "").name.strip()
    extension = Path(original_name).suffix.lower()
    rule = ACCELERATOR_FILE_RULES.get(extension)
    if not original_name or not rule:
        raise HTTPException(status_code=415, detail="Этот формат файла не поддерживается")
    expected_mime, max_mb = rule
    supplied_mime = (upload.content_type or "").lower().split(";", 1)[0]
    compatible_mimes = {expected_mime, "application/octet-stream"}
    if extension == ".csv":
        compatible_mimes.add("application/vnd.ms-excel")
    if extension == ".md":
        compatible_mimes.add("text/plain")
    if supplied_mime and supplied_mime not in compatible_mimes:
        raise HTTPException(status_code=415, detail="Тип файла не соответствует его расширению")
    token = secrets.token_urlsafe(32)
    stored_name = f"{token}{extension}"
    ACCELERATOR_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = ACCELERATOR_UPLOAD_DIR / stored_name
    max_bytes = max_mb * 1024 * 1024
    size = 0
    head = b""
    try:
        with path.open("wb") as target:
            while chunk := await upload.read(1024 * 1024):
                if len(head) < 32:
                    head = (head + chunk)[:32]
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(status_code=413, detail=f"Максимальный размер этого формата — {max_mb} МБ")
                target.write(chunk)
        if not size:
            raise HTTPException(status_code=400, detail="Файл пуст")
        if not accelerator_file_signature_matches(extension, head):
            raise HTTPException(status_code=415, detail="Содержимое файла не соответствует его расширению")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    row = AcceleratorFile(
        token=token,
        cohort_id=cohort.id,
        uploader_user_id=uploader_user_id,
        purpose=purpose,
        original_name=original_name[:500],
        stored_name=stored_name,
        mime_type=expected_mime,
        size_bytes=size,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def add_initial_form_version(
    db: AsyncSession, cohort: AcceleratorCohort, *, publisher_user_id: int | None
) -> None:
    db.add(AcceleratorApplicationFormVersion(
        cohort_id=cohort.id,
        version=cohort.application_form_version or 1,
        schema=cohort.application_form_schema or {},
        published_by_user_id=publisher_user_id,
    ))


def accelerator_file_dict(row: AcceleratorFile) -> dict:
    return {
        "name": row.original_name,
        "mime_type": row.mime_type,
        "size_bytes": row.size_bytes,
        "url": f"/api/accelerators/files/{row.token}",
    }


def accelerator_file_tokens(value) -> set[str]:
    tokens: set[str] = set()
    if isinstance(value, dict):
        for item in value.values():
            tokens.update(accelerator_file_tokens(item))
    elif isinstance(value, list):
        for item in value:
            tokens.update(accelerator_file_tokens(item))
    elif isinstance(value, str) and value.startswith("/api/accelerators/files/"):
        tokens.add(value.rsplit("/", 1)[-1])
    return tokens


async def claim_program_material_files(
    db: AsyncSession,
    *,
    cohort_id: int,
    materials: list[ProgramMaterialCreate],
) -> None:
    tokens = {
        (material.url or "").strip().rsplit("/", 1)[-1]
        for material in materials
        if material.kind == "file"
    }
    if not tokens:
        return
    rows = list((await db.execute(select(AcceleratorFile).where(
        AcceleratorFile.token.in_(tokens)
    ).with_for_update())).scalars().all())
    if len(rows) != len(tokens) or any(
        row.cohort_id != cohort_id
        or row.purpose not in {"program_draft", "program"}
        for row in rows
    ):
        raise HTTPException(status_code=422, detail="Один из файлов материала недоступен")
    for row in rows:
        row.purpose = "program"


async def claim_accelerator_files(
    db: AsyncSession,
    *,
    cohort_id: int,
    tokens: set[str],
    purpose: str,
    application_id: int | None = None,
    submission_id: int | None = None,
    uploader_user_id: int | None = None,
) -> None:
    if not tokens:
        return
    rows = list((await db.execute(select(AcceleratorFile).where(
        AcceleratorFile.token.in_(tokens)
    ).with_for_update())).scalars().all())
    if len(rows) != len(tokens) or any(
        row.cohort_id != cohort_id
        or row.purpose != purpose
        or (row.application_id is not None and row.application_id != application_id)
        or (row.submission_id is not None and row.submission_id != submission_id)
        or (uploader_user_id is not None and row.uploader_user_id != uploader_user_id
            and not (purpose == "homework" and submission_id is not None and row.submission_id == submission_id))
        for row in rows
    ):
        raise HTTPException(status_code=422, detail="Один из файлов недоступен или уже использован")
    if sum(row.size_bytes for row in rows) > 1024 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Общий размер файлов превышает 1 ГБ")
    for row in rows:
        row.application_id = application_id
        row.submission_id = submission_id


def setup_slug(name: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return (value or "organization")[:90]


@router.post("/organizations")
async def create_organization(
    payload: OrganizationCreate,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    slug = payload.slug.strip().lower()
    existing = (await db.execute(select(AcceleratorOrganization.id).where(
        AcceleratorOrganization.slug == slug
    ))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Организация с таким идентификатором уже существует")
    organization = AcceleratorOrganization(
        name=payload.name.strip(),
        slug=slug,
        description=payload.description,
        created_by_user_id=admin.id,
    )
    db.add(organization)
    await db.commit()
    await db.refresh(organization)
    return {
        "id": organization.id,
        "name": organization.name,
        "slug": organization.slug,
        "description": organization.description,
        "status": organization.status,
    }


@router.get("/organizations")
async def list_organizations(
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    rows = (await db.execute(
        select(AcceleratorOrganization).order_by(AcceleratorOrganization.name)
    )).scalars().all()
    return [{
        "id": row.id,
        "name": row.name,
        "slug": row.slug,
        "description": row.description,
        "status": row.status,
    } for row in rows]


@router.post("/setup")
async def setup_accelerator(
    payload: AcceleratorSetupCreate,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Atomically creates the minimum usable accelerator foundation."""
    unknown_modules = set(payload.modules) - set(DEFAULT_MODULES)
    if unknown_modules:
        raise HTTPException(
            status_code=422,
            detail=f"Недоступные модули: {', '.join(sorted(unknown_modules))}",
        )
    if payload.organization_id:
        organization = await db.get(AcceleratorOrganization, payload.organization_id)
        if not organization or organization.status != "active":
            raise HTTPException(status_code=404, detail="Активная организация не найдена")
    else:
        base_slug = setup_slug(payload.organization_name or "organization")
        slug = base_slug
        suffix = 1
        while (await db.execute(select(AcceleratorOrganization.id).where(
            AcceleratorOrganization.slug == slug
        ))).scalar_one_or_none():
            suffix += 1
            slug = f"{base_slug[:110]}-{suffix}"
        organization = AcceleratorOrganization(
            name=(payload.organization_name or "").strip(),
            slug=slug,
            description=payload.organization_description,
            created_by_user_id=admin.id,
        )
        db.add(organization)
        await db.flush()

    accelerator = Accelerator(
        organization_id=organization.id,
        name=payload.accelerator_name.strip(),
        organization=organization.name,
        description=payload.accelerator_description,
        created_by_user_id=admin.id,
    )
    db.add(accelerator)
    await db.flush()
    cohort = AcceleratorCohort(
        accelerator_id=accelerator.id,
        name=payload.cohort_name.strip(),
        timezone=payload.timezone.strip(),
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        application_form_schema=payload.application_form_schema,
        default_quota_config=payload.default_quota_config,
        default_quota_updated_by_user_id=admin.id if payload.default_quota_config else None,
        created_by_user_id=admin.id,
    )
    db.add(cohort)
    await db.flush()
    add_initial_form_version(db, cohort, publisher_user_id=admin.id)
    modules = {**DEFAULT_MODULES, **payload.modules}
    db.add(AcceleratorProgramConfig(
        cohort_id=cohort.id,
        version=1,
        modules=modules,
        locked_modules=LOCKED_BASE_MODULES.copy(),
        updated_by_user_id=admin.id,
    ))
    add_audit(
        db,
        accelerator_id=accelerator.id,
        cohort_id=cohort.id,
        actor_user_id=admin.id,
        action="accelerator.setup_completed",
        target_type="accelerator",
        target_id=accelerator.id,
        details={"organization_id": organization.id, "modules": modules},
    )
    await db.commit()
    await db.refresh(accelerator)
    await db.refresh(cohort)
    return {
        "accelerator": {**accelerator_dict(accelerator), "access_role": "global_admin"},
        "cohort": cohort_dict(cohort),
        "organization": {
            "id": organization.id,
            "name": organization.name,
            "slug": organization.slug,
        },
    }
@router.post("")
async def create_accelerator(
    payload: AcceleratorCreate,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    row = Accelerator(
        organization_id=payload.organization_id,
        name=payload.name.strip(),
        organization=payload.organization.strip() if payload.organization else None,
        description=payload.description,
        created_by_user_id=admin.id,
    )
    if payload.organization_id:
        organization = await db.get(AcceleratorOrganization, payload.organization_id)
        if not organization or organization.status != "active":
            raise HTTPException(status_code=404, detail="Активная организация не найдена")
    db.add(row)
    await db.flush()
    add_audit(
        db,
        accelerator_id=row.id,
        actor_user_id=admin.id,
        action="accelerator.created",
        target_type="accelerator",
        target_id=row.id,
    )
    await db.commit()
    await db.refresh(row)
    return accelerator_dict(row)


@router.get("")
async def list_accelerators(
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    if user.is_admin:
        rows = (await db.execute(select(Accelerator).order_by(Accelerator.created_at.desc()))).scalars().all()
        access_roles = {row.id: "global_admin" for row in rows}
    else:
        staff_rows = (await db.execute(
            select(AcceleratorStaff.accelerator_id, AcceleratorStaff.role).where(
                AcceleratorStaff.user_id == user.id,
                AcceleratorStaff.role == "organizer",
            )
        )).all()
        tracker_accelerator_ids = set((await db.execute(
            select(AcceleratorCohort.accelerator_id)
            .join(
                AcceleratorMembership,
                AcceleratorMembership.cohort_id == AcceleratorCohort.id,
            )
            .join(
                AcceleratorTrackerAssignment,
                AcceleratorTrackerAssignment.membership_id == AcceleratorMembership.id,
            )
            .where(AcceleratorTrackerAssignment.tracker_user_id == user.id)
        )).scalars().all())
        tracker_accelerator_ids.update((await db.execute(
            select(AcceleratorCohort.accelerator_id)
            .join(AcceleratorTeam, AcceleratorTeam.cohort_id == AcceleratorCohort.id)
            .join(
                AcceleratorTeamTrackerAssignment,
                AcceleratorTeamTrackerAssignment.team_id == AcceleratorTeam.id,
            )
            .where(
                AcceleratorTeamTrackerAssignment.tracker_user_id == user.id,
                AcceleratorTeam.status == "active",
            )
        )).scalars().all())
        resident_rows = (await db.execute(
            select(AcceleratorCohort.accelerator_id)
            .join(AcceleratorMembership, AcceleratorMembership.cohort_id == AcceleratorCohort.id)
            .where(AcceleratorMembership.user_id == user.id)
        )).scalars().all()
        expert_accelerator_ids = set((await db.execute(
            select(AcceleratorCohort.accelerator_id)
            .join(AcceleratorMatch, AcceleratorMatch.cohort_id == AcceleratorCohort.id)
            .join(AcceleratorMatchProfile, AcceleratorMatchProfile.id == AcceleratorMatch.counterpart_profile_id)
            .where(
                AcceleratorMatch.status == "active",
                AcceleratorMatchProfile.user_id == user.id,
                AcceleratorMatchProfile.role == "expert",
            )
        )).scalars().all())
        expert_accelerator_ids.update((await db.execute(
            select(AcceleratorCohort.accelerator_id)
            .join(AcceleratorDemoDay, AcceleratorDemoDay.cohort_id == AcceleratorCohort.id)
            .join(
                AcceleratorDemoDayExpert,
                AcceleratorDemoDayExpert.demo_day_id == AcceleratorDemoDay.id,
            )
            .where(AcceleratorDemoDayExpert.user_id == user.id)
        )).scalars().all())
        staff_roles = {accelerator_id: role for accelerator_id, role in staff_rows}
        for tracker_accelerator_id in tracker_accelerator_ids:
            staff_roles.setdefault(tracker_accelerator_id, "tracker")
        for expert_accelerator_id in expert_accelerator_ids:
            staff_roles.setdefault(expert_accelerator_id, "expert")
        staff_ids = set(staff_roles)
        resident_ids = set(resident_rows)
        access_roles = {
            accelerator_id: staff_roles.get(accelerator_id, "resident")
            for accelerator_id in staff_ids | resident_ids
        }
        rows = (await db.execute(
            select(Accelerator)
            .where(Accelerator.id.in_(access_roles))
            .order_by(Accelerator.created_at.desc())
        )).scalars().all()
    return [{**accelerator_dict(row), "access_role": access_roles[row.id]} for row in rows]


@router.patch("/{accelerator_id}")
async def update_accelerator(
    accelerator_id: int,
    payload: AcceleratorUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    accelerator = await get_accelerator_or_404(db, accelerator_id)
    if not user.is_admin and not await is_accelerator_organizer(db, user.id, accelerator_id):
        raise HTTPException(status_code=403, detail="Нет прав на настройку акселератора")
    if payload.name is not None:
        accelerator.name = payload.name.strip()
    if "description" in payload.model_fields_set:
        accelerator.description = payload.description
    add_audit(
        db,
        accelerator_id=accelerator.id,
        actor_user_id=user.id,
        action="accelerator.updated",
        target_type="accelerator",
        target_id=accelerator.id,
        details={"updated_fields": sorted(payload.model_fields_set)},
    )
    await db.commit()
    await db.refresh(accelerator)
    return accelerator_dict(accelerator)


@router.get("/me/memberships")
async def list_my_accelerator_memberships(
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    """Resident-only projection; never exposes other participants or applications."""
    rows = (await db.execute(
        select(
            AcceleratorMembership,
            AcceleratorCohort,
            Accelerator,
            AcceleratorProgramConfig,
            Project,
            AcceleratorApplication.form_payload,
        )
        .join(AcceleratorCohort, AcceleratorCohort.id == AcceleratorMembership.cohort_id)
        .join(Accelerator, Accelerator.id == AcceleratorCohort.accelerator_id)
        .join(AcceleratorProgramConfig, AcceleratorProgramConfig.cohort_id == AcceleratorCohort.id)
        .outerjoin(Project, Project.id == AcceleratorMembership.project_id)
        .outerjoin(AcceleratorApplication, AcceleratorApplication.id == AcceleratorMembership.application_id)
        .where(
            AcceleratorMembership.user_id == user.id,
            AcceleratorMembership.role == "resident",
            AcceleratorMembership.status != "withdrawn",
        )
        .order_by(AcceleratorMembership.created_at.desc())
    )).all()
    from accelerator_dashboard_cache import cached_workspace
    async def snapshot():
        memberships = []
        for membership, cohort, accelerator, program, project, application_data in rows:
            from project_passport_access import passport_context
            can_edit_passport = (await passport_context(db, project, user))[1] if project else False
            import passport as passport_lib
            from accelerator_participant_service import registration_required
            profile_row = (await db.execute(select(AcceleratorParticipantProfile).where(AcceleratorParticipantProfile.membership_id == membership.id))).scalar_one_or_none()
            profile_data = participant_profile_with_institute(
                (profile_row.profile or {}) if profile_row else {}, application_data
            )
            memberships.append({
                "participant_profile": profile_data,
                "registration_required": registration_required(profile_data),
                "membership_id": membership.id,
                "application_id": membership.application_id,
                "status": membership.status,
                "accepted_at": membership.accepted_at,
                "enrolled_at": membership.enrolled_at,
                "ended_at": membership.ended_at,
                "accelerator": {
                    "id": accelerator.id,
                    "name": accelerator.name,
                    "description": accelerator.description,
                    "status": accelerator.status,
                },
                "cohort": {
                    "id": cohort.id,
                    "name": cohort.name,
                    "status": cohort.status,
                    "timezone": cohort.timezone,
                    "starts_at": cohort.starts_at,
                    "ends_at": cohort.ends_at,
                },
                "project": ({
                    "id": project.id,
                    "name": project.name,
                    "readiness_index": passport_lib.compute_readiness(project.passport),
                    "can_edit_passport": can_edit_passport,
                    **accelerator_project_description(project),
                    "status": project.status,
                } if project else None),
                # Program contents become available only after explicit enrollment.
                "modules": (
                    program.modules
                    if membership.status == "enrolled"
                    else (
                        {"alumni": True}
                        if membership.status == "completed"
                        and (program.modules or {}).get("alumni")
                        else {}
                    )
                ),
            })
        effective_quotas = {}
        for resource in ("messages", "roadmaps", "custdev", "grants"):
            snapshot = await accelerator_quota_snapshot(db, user.id, resource)
            if snapshot:
                effective_quotas[resource] = {
                    "membership_id": snapshot["membership"].id,
                    "limit": snapshot["limit"],
                    "used": snapshot["used"],
                    "remaining": snapshot["remaining"],
                    "source": snapshot["override"].source,
                    "starts_at": snapshot["override"].starts_at,
                    "ends_at": snapshot["override"].ends_at,
                }
        return {"memberships": memberships, "effective_quotas": effective_quotas}
    return await cached_workspace([row[1].id for row in rows], f"resident:workspace:user:{user.id}", snapshot)


@router.post("/{accelerator_id}/organizers")
async def assign_organizer(
    accelerator_id: int,
    payload: OrganizerAssign,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    accelerator = await get_accelerator_or_404(db, accelerator_id)
    organizer = await db.get(User, payload.user_id)
    if not organizer or organizer.deleted_at is not None or not organizer.is_active:
        raise HTTPException(status_code=404, detail="Активный пользователь не найден")
    existing = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == accelerator_id,
        AcceleratorStaff.user_id == payload.user_id,
    ))).scalar_one_or_none()
    if existing:
        return {
            "id": existing.id, "accelerator_id": accelerator_id, "user_id": payload.user_id,
            "name": organizer.name, "email": organizer.email, "role": existing.role,
        }
    staff = AcceleratorStaff(
        accelerator_id=accelerator_id,
        user_id=payload.user_id,
        role="organizer",
        created_by_user_id=admin.id,
    )
    db.add(staff)
    await db.flush()
    add_audit(
        db,
        accelerator_id=accelerator.id,
        actor_user_id=admin.id,
        action="organizer.assigned",
        target_type="user",
        target_id=payload.user_id,
    )
    await db.commit()
    return {
        "id": staff.id, "accelerator_id": accelerator_id, "user_id": payload.user_id,
        "name": organizer.name, "email": organizer.email, "role": staff.role,
    }


@router.get("/{accelerator_id}/organizers")
async def list_organizers(
    accelerator_id: int,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    await get_accelerator_or_404(db, accelerator_id)
    rows = (await db.execute(
        select(AcceleratorStaff, User)
        .join(User, User.id == AcceleratorStaff.user_id)
        .where(AcceleratorStaff.accelerator_id == accelerator_id)
        .order_by(User.name, User.email)
    )).all()
    return [{
        "id": staff.id,
        "user_id": user.id,
        "name": user.name,
        "email": user.email,
        "role": staff.role,
        "created_at": staff.created_at,
    } for staff, user in rows]


@router.get("/{accelerator_id}/organizer-candidates")
async def search_organizer_candidates(
    accelerator_id: int,
    q: str = Query(min_length=2, max_length=200),
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    await get_accelerator_or_404(db, accelerator_id)
    search = f"%{q.strip()}%"
    assigned_ids = select(AcceleratorStaff.user_id).where(
        AcceleratorStaff.accelerator_id == accelerator_id
    )
    rows = (await db.execute(
        select(User)
        .where(
            User.is_active.is_(True),
            User.deleted_at.is_(None),
            User.id.not_in(assigned_ids),
            or_(User.name.ilike(search), User.email.ilike(search)),
        )
        .order_by(User.name, User.email)
        .limit(20)
    )).scalars().all()
    return [{"id": row.id, "name": row.name, "email": row.email} for row in rows]


@router.delete("/{accelerator_id}/organizers/{user_id}", status_code=204)
async def remove_organizer(
    accelerator_id: int,
    user_id: int,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    await get_accelerator_or_404(db, accelerator_id)
    staff = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == accelerator_id,
        AcceleratorStaff.user_id == user_id,
    ))).scalar_one_or_none()
    if not staff:
        raise HTTPException(status_code=404, detail="Организатор не найден")
    await db.delete(staff)
    add_audit(
        db,
        accelerator_id=accelerator_id,
        actor_user_id=admin.id,
        action="organizer.removed",
        target_type="user",
        target_id=user_id,
    )
    await db.commit()
    return Response(status_code=204)


async def validate_tracker_memberships(
    db: AsyncSession, cohort_id: int, membership_ids: list[int]
) -> list[AcceleratorMembership]:
    if not membership_ids:
        return []
    rows = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id.in_(membership_ids),
        AcceleratorMembership.cohort_id == cohort_id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status.in_(("enrolled", "suspended")),
    ))).scalars().all()
    if {row.id for row in rows} != set(membership_ids):
        raise HTTPException(
            status_code=422,
            detail="Трекеру можно назначить только зачисленных или приостановленных резидентов этого потока",
        )
    team_membership = (await db.execute(select(AcceleratorTeamMember.membership_id).where(
        AcceleratorTeamMember.membership_id.in_(membership_ids),
        AcceleratorTeamMember.status == "active",
    ).limit(1))).scalar_one_or_none()
    if team_membership is not None:
        raise HTTPException(
            status_code=422,
            detail="Персонального трекера можно назначить только участнику без команды",
        )
    return list(rows)


async def replace_tracker_assignments(
    db: AsyncSession,
    *,
    cohort: AcceleratorCohort,
    tracker_user_id: int,
    membership_ids: list[int],
    actor_user_id: int,
) -> None:
    await validate_tracker_memberships(db, cohort.id, membership_ids)
    cohort_membership_ids = select(AcceleratorMembership.id).where(
        AcceleratorMembership.cohort_id == cohort.id
    )
    await db.execute(delete(AcceleratorTrackerAssignment).where(
        AcceleratorTrackerAssignment.tracker_user_id == tracker_user_id,
        AcceleratorTrackerAssignment.membership_id.in_(cohort_membership_ids),
    ))
    if membership_ids:
        await db.execute(delete(AcceleratorTrackerAssignment).where(
            AcceleratorTrackerAssignment.membership_id.in_(membership_ids),
        ))
    for membership_id in membership_ids:
        db.add(AcceleratorTrackerAssignment(
            tracker_user_id=tracker_user_id,
            membership_id=membership_id,
            assigned_by_user_id=actor_user_id,
        ))


async def remove_tracker_staff_if_unused(
    db: AsyncSession, *, accelerator_id: int, tracker_user_id: int
) -> None:
    await db.flush()
    remaining = (await db.execute(
        select(AcceleratorTrackerAssignment.id)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorTrackerAssignment.membership_id,
        )
        .join(AcceleratorCohort, AcceleratorCohort.id == AcceleratorMembership.cohort_id)
        .where(
            AcceleratorTrackerAssignment.tracker_user_id == tracker_user_id,
            AcceleratorCohort.accelerator_id == accelerator_id,
        )
        .limit(1)
    )).scalar_one_or_none()
    if remaining is not None:
        return
    team_remaining = (await db.execute(
        select(AcceleratorTeamTrackerAssignment.id)
        .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamTrackerAssignment.team_id)
        .join(AcceleratorCohort, AcceleratorCohort.id == AcceleratorTeam.cohort_id)
        .where(
            AcceleratorTeamTrackerAssignment.tracker_user_id == tracker_user_id,
            AcceleratorCohort.accelerator_id == accelerator_id,
            AcceleratorTeam.status == "active",
        )
        .limit(1)
    )).scalar_one_or_none()
    if team_remaining is not None:
        return
    staff = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == accelerator_id,
        AcceleratorStaff.user_id == tracker_user_id,
        AcceleratorStaff.role == "tracker",
    ))).scalar_one_or_none()
    if staff:
        await db.delete(staff)


@router.get("/cohorts/{cohort_id}/trackers")
async def list_trackers(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        rows = (await db.execute(
            select(AcceleratorStaff, User)
            .join(User, User.id == AcceleratorStaff.user_id)
            .where(
                AcceleratorStaff.accelerator_id == cohort.accelerator_id,
                AcceleratorStaff.role == "tracker",
            )
            .order_by(User.name, User.email)
        )).all()
        result = []
        for staff, tracker in rows:
            membership_ids = list((await db.execute(
                select(AcceleratorTrackerAssignment.membership_id)
                .join(
                    AcceleratorMembership,
                    AcceleratorMembership.id == AcceleratorTrackerAssignment.membership_id,
                )
                .where(
                    AcceleratorTrackerAssignment.tracker_user_id == tracker.id,
                    AcceleratorMembership.cohort_id == cohort.id,
                )
                .order_by(AcceleratorTrackerAssignment.membership_id)
            )).scalars().all())
            team_ids = list((await db.execute(
                select(AcceleratorTeamTrackerAssignment.team_id)
                .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamTrackerAssignment.team_id)
                .where(
                    AcceleratorTeamTrackerAssignment.tracker_user_id == tracker.id,
                    AcceleratorTeam.cohort_id == cohort.id,
                    AcceleratorTeam.status == "active",
                )
                .order_by(AcceleratorTeamTrackerAssignment.team_id)
            )).scalars().all())
            result.append({
                "staff_id": staff.id,
                "user_id": tracker.id,
                "name": tracker.name,
                "email": tracker.email,
                "membership_ids": membership_ids,
                "team_ids": team_ids,
            })
        return result
    return await cached_json(cohort.id, f"list_trackers:user:{user.id}", snapshot)


@router.get("/cohorts/{cohort_id}/tracker-candidates")
async def search_tracker_candidates(
    cohort_id: int,
    q: str = Query(min_length=2, max_length=200),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    search = f"%{q.strip()}%"
    organizer_ids = select(AcceleratorStaff.user_id).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.role == "organizer",
    )
    assigned_here_ids = (
        select(AcceleratorTrackerAssignment.tracker_user_id)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorTrackerAssignment.membership_id,
        )
        .where(AcceleratorMembership.cohort_id == cohort.id)
    )
    team_assigned_here_ids = (
        select(AcceleratorTeamTrackerAssignment.tracker_user_id)
        .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamTrackerAssignment.team_id)
        .where(AcceleratorTeam.cohort_id == cohort.id)
        .where(AcceleratorTeam.status == "active")
    )
    rows = (await db.execute(select(User).where(
        User.is_active.is_(True),
        User.is_admin.is_(False),
        User.deleted_at.is_(None),
        User.id.not_in(organizer_ids),
        User.id.not_in(assigned_here_ids),
        User.id.not_in(team_assigned_here_ids),
        or_(User.name.ilike(search), User.email.ilike(search)),
    ).order_by(User.name, User.email).limit(20))).scalars().all()
    return [{"id": row.id, "name": row.name, "email": row.email} for row in rows]


@router.post("/cohorts/{cohort_id}/trackers")
async def assign_tracker(
    cohort_id: int,
    payload: TrackerAssign,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    tracker = await db.get(User, payload.user_id)
    if not tracker or not tracker.is_active or tracker.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Активный пользователь не найден")
    staff = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.user_id == tracker.id,
    ))).scalar_one_or_none()
    if staff and staff.role != "tracker":
        raise HTTPException(status_code=409, detail="Пользователь уже назначен организатором")
    if not staff:
        staff = AcceleratorStaff(
            accelerator_id=cohort.accelerator_id,
            user_id=tracker.id,
            role="tracker",
            created_by_user_id=user.id,
        )
        db.add(staff)
        await db.flush()
    await replace_tracker_assignments(
        db,
        cohort=cohort,
        tracker_user_id=tracker.id,
        membership_ids=payload.membership_ids,
        actor_user_id=user.id,
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracker.assigned", target_type="user",
        target_id=tracker.id, details={"membership_ids": payload.membership_ids},
    )
    await db.commit()
    return {
        "staff_id": staff.id, "user_id": tracker.id, "name": tracker.name,
        "email": tracker.email, "membership_ids": payload.membership_ids,
    }


@router.put("/cohorts/{cohort_id}/trackers/{tracker_user_id}")
async def update_tracker_assignments(
    cohort_id: int,
    tracker_user_id: int,
    payload: TrackerAssignmentsUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    staff = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.user_id == tracker_user_id,
        AcceleratorStaff.role == "tracker",
    ))).scalar_one_or_none()
    if not staff:
        raise HTTPException(status_code=404, detail="Трекер не найден")
    await replace_tracker_assignments(
        db,
        cohort=cohort,
        tracker_user_id=tracker_user_id,
        membership_ids=payload.membership_ids,
        actor_user_id=user.id,
    )
    await remove_tracker_staff_if_unused(
        db,
        accelerator_id=cohort.accelerator_id,
        tracker_user_id=tracker_user_id,
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracker.assignments_updated", target_type="user",
        target_id=tracker_user_id, details={"membership_ids": payload.membership_ids},
    )
    await db.commit()
    return {"user_id": tracker_user_id, "membership_ids": payload.membership_ids}


@router.delete("/cohorts/{cohort_id}/trackers/{tracker_user_id}", status_code=204)
async def remove_tracker(
    cohort_id: int,
    tracker_user_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    cohort_membership_ids = select(AcceleratorMembership.id).where(
        AcceleratorMembership.cohort_id == cohort.id
    )
    result = await db.execute(delete(AcceleratorTrackerAssignment).where(
        AcceleratorTrackerAssignment.tracker_user_id == tracker_user_id,
        AcceleratorTrackerAssignment.membership_id.in_(cohort_membership_ids),
    ))
    team_result = await db.execute(delete(AcceleratorTeamTrackerAssignment).where(
        AcceleratorTeamTrackerAssignment.tracker_user_id == tracker_user_id,
        AcceleratorTeamTrackerAssignment.team_id.in_(
            select(AcceleratorTeam.id).where(AcceleratorTeam.cohort_id == cohort.id)
        ),
    ))
    if not result.rowcount and not team_result.rowcount:
        raise HTTPException(status_code=404, detail="Назначения трекера не найдены")
    await remove_tracker_staff_if_unused(
        db,
        accelerator_id=cohort.accelerator_id,
        tracker_user_id=tracker_user_id,
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracker.removed", target_type="user",
        target_id=tracker_user_id,
    )
    await db.commit()
    return Response(status_code=204)


@router.post("/{accelerator_id}/cohorts")
async def create_cohort(
    accelerator_id: int,
    payload: CohortCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    accelerator = await get_accelerator_or_404(db, accelerator_id)
    if not user.is_admin and not await is_accelerator_organizer(db, user.id, accelerator_id):
        raise HTTPException(status_code=403, detail="Нет прав на создание потока")
    if payload.ends_at and payload.starts_at and payload.ends_at <= payload.starts_at:
        raise HTTPException(status_code=422, detail="Дата окончания потока должна быть позже даты начала")
    cohort = AcceleratorCohort(
        accelerator_id=accelerator.id,
        name=payload.name.strip(),
        timezone=payload.timezone,
        attendance_scope=payload.attendance_scope,
        attendance_policy=payload.attendance_policy.model_dump() if payload.attendance_policy else None,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        application_form_schema=payload.application_form_schema,
        created_by_user_id=user.id,
    )
    db.add(cohort)
    await db.flush()
    await validate_attendance_policy(db, cohort.id, payload.attendance_policy)
    add_initial_form_version(db, cohort, publisher_user_id=user.id)
    db.add(AcceleratorProgramConfig(
        cohort_id=cohort.id,
        version=1,
        modules=DEFAULT_MODULES.copy(),
        locked_modules=LOCKED_BASE_MODULES.copy(),
        updated_by_user_id=user.id,
    ))
    add_audit(
        db,
        accelerator_id=accelerator.id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="cohort.created",
        target_type="cohort",
        target_id=cohort.id,
    )
    await db.commit()
    await db.refresh(cohort)
    return cohort_dict(cohort)


@router.get("/{accelerator_id}/cohorts")
async def list_cohorts(
    accelerator_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    await get_accelerator_or_404(db, accelerator_id)
    cohort_query = select(AcceleratorCohort).where(AcceleratorCohort.accelerator_id == accelerator_id)
    if not user.is_admin:
        cohort_query = cohort_query.where(AcceleratorCohort.admin_only.is_(False))
    if not user.is_admin and not await is_accelerator_organizer(db, user.id, accelerator_id):
        tracker_cohort_ids = set((await db.execute(
            select(AcceleratorMembership.cohort_id)
            .join(
                AcceleratorTrackerAssignment,
                AcceleratorTrackerAssignment.membership_id == AcceleratorMembership.id,
            )
            .where(AcceleratorTrackerAssignment.tracker_user_id == user.id)
        )).scalars().all())
        tracker_cohort_ids.update((await db.execute(
            select(AcceleratorTeam.cohort_id)
            .join(
                AcceleratorTeamTrackerAssignment,
                AcceleratorTeamTrackerAssignment.team_id == AcceleratorTeam.id,
            )
            .where(AcceleratorTeamTrackerAssignment.tracker_user_id == user.id)
            .where(AcceleratorTeam.status == "active")
        )).scalars().all())
        expert_cohort_ids = set((await db.execute(
            select(AcceleratorMatch.cohort_id)
            .join(AcceleratorMatchProfile, AcceleratorMatchProfile.id == AcceleratorMatch.counterpart_profile_id)
            .where(
                AcceleratorMatchProfile.user_id == user.id,
                AcceleratorMatchProfile.role == "expert",
                AcceleratorMatch.status == "active",
            )
        )).scalars().all())
        expert_cohort_ids.update((await db.execute(
            select(AcceleratorDemoDay.cohort_id)
            .join(
                AcceleratorDemoDayExpert,
                AcceleratorDemoDayExpert.demo_day_id == AcceleratorDemoDay.id,
            )
            .where(AcceleratorDemoDayExpert.user_id == user.id)
        )).scalars().all())
        staff_cohort_ids = tracker_cohort_ids | expert_cohort_ids
        if staff_cohort_ids:
            cohort_query = cohort_query.where(AcceleratorCohort.id.in_(staff_cohort_ids))
            rows = (await db.execute(
                cohort_query.order_by(AcceleratorCohort.created_at.desc())
            )).scalars().all()
            return [cohort_dict(row) for row in rows]
        resident_cohort_ids = select(AcceleratorMembership.cohort_id).where(
            AcceleratorMembership.user_id == user.id,
            AcceleratorMembership.role == "resident",
        )
        has_membership = (await db.execute(
            select(AcceleratorMembership.id)
            .join(AcceleratorCohort, AcceleratorCohort.id == AcceleratorMembership.cohort_id)
            .where(
                AcceleratorCohort.accelerator_id == accelerator_id,
                AcceleratorMembership.user_id == user.id,
                AcceleratorMembership.role == "resident",
            )
            .limit(1)
        )).scalar_one_or_none()
        if has_membership is None:
            raise HTTPException(status_code=403, detail="Нет доступа к акселератору")
        cohort_query = cohort_query.where(AcceleratorCohort.id.in_(resident_cohort_ids))
    rows = (await db.execute(
        cohort_query.order_by(AcceleratorCohort.created_at.desc())
    )).scalars().all()
    return [cohort_dict(row) for row in rows]


@router.patch("/cohorts/{cohort_id}/status")
async def update_cohort_status(
    cohort_id: int,
    payload: StatusUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    previous = cohort.status
    if payload.status == previous:
        return cohort_dict(cohort)
    if payload.status == "completed":
        raise HTTPException(
            status_code=409,
            detail="Завершите поток через итоговые решения по каждому резиденту",
        )
    allowed = COHORT_STATUS_TRANSITIONS.get(previous, set())
    if payload.status not in allowed:
        raise HTTPException(
            status_code=409,
            detail=f"Нельзя перевести поток из статуса «{previous}» в «{payload.status}»",
        )
    cohort.status = payload.status
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="cohort.status_changed",
        target_type="cohort",
        target_id=cohort.id,
        details={"from": previous, "to": payload.status},
    )
    await db.commit()
    await db.refresh(cohort)
    return cohort_dict(cohort)


@router.patch("/cohorts/{cohort_id}")
async def update_cohort(
    cohort_id: int,
    payload: CohortUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if payload.project_audit_limit is not None:
        require_global_admin_user(user)
        cohort.project_audit_limit = payload.project_audit_limit
    if payload.name is not None:
        cohort.name = payload.name.strip()
    if payload.attendance_scope is not None:
        cohort.attendance_scope = payload.attendance_scope
    if "attendance_policy" in payload.model_fields_set:
        await validate_attendance_policy(db, cohort.id, payload.attendance_policy)
        cohort.attendance_policy = payload.attendance_policy.model_dump() if payload.attendance_policy else None
    if payload.timezone is not None:
        cohort.timezone = payload.timezone.strip()
    if "starts_at" in payload.model_fields_set:
        cohort.starts_at = payload.starts_at
    if "ends_at" in payload.model_fields_set:
        cohort.ends_at = payload.ends_at
    if cohort.starts_at and cohort.ends_at and cohort.ends_at <= cohort.starts_at:
        raise HTTPException(status_code=422, detail="Дата окончания потока должна быть позже даты начала")
    if payload.application_form_schema is not None:
        # Backward-compatible clients save a working draft. Publishing is an
        # explicit action so a live public form never changes by accident.
        cohort.application_form_draft = payload.application_form_schema
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="cohort.updated",
        target_type="cohort",
        target_id=cohort.id,
        details={"updated_fields": sorted(payload.model_fields_set)},
    )
    await db.commit()
    await db.refresh(cohort)
    return cohort_dict(cohort)


@router.get("/cohorts/{cohort_id}/application-form/draft")
async def get_application_form_draft(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    return {
        "cohort_id": cohort.id,
        "published_version": cohort.application_form_version,
        "published_schema": cohort.application_form_schema or {},
        "draft_schema": cohort.application_form_draft or cohort.application_form_schema or {},
        "draft_revision": cohort.application_form_draft_revision,
        "has_unpublished_changes": cohort.application_form_draft is not None,
    }


@router.put("/cohorts/{cohort_id}/application-form/draft")
async def save_application_form_draft(
    cohort_id: int,
    payload: ApplicationFormDraftUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = (await db.execute(
        select(AcceleratorCohort).where(AcceleratorCohort.id == cohort_id).with_for_update()
    )).scalar_one_or_none()
    if not cohort:
        raise HTTPException(status_code=404, detail="Поток не найден")
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if payload.expected_revision is not None and payload.expected_revision != cohort.application_form_draft_revision:
        raise HTTPException(status_code=409, detail="Черновик был изменён другим пользователем. Обновите страницу перед сохранением.")
    cohort.application_form_draft = payload.form_schema
    cohort.application_form_draft_revision += 1
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="application_form.draft_saved",
        target_type="cohort", target_id=cohort.id,
        details={"published_version": cohort.application_form_version},
    )
    await db.commit()
    return {
        "cohort_id": cohort.id,
        "published_version": cohort.application_form_version,
        "draft_schema": cohort.application_form_draft,
        "draft_revision": cohort.application_form_draft_revision,
        "has_unpublished_changes": True,
    }


@router.post("/cohorts/{cohort_id}/application-form/publish")
async def publish_application_form(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = (await db.execute(
        select(AcceleratorCohort)
        .where(AcceleratorCohort.id == cohort_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not cohort:
        raise HTTPException(status_code=404, detail="Поток не найден")
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if cohort.application_form_draft is None:
        raise HTTPException(status_code=409, detail="Нет неопубликованных изменений анкеты")
    next_version = (cohort.application_form_version or 1) + 1
    cohort.application_form_schema = cohort.application_form_draft
    cohort.application_form_draft = None
    cohort.application_form_draft_revision += 1
    cohort.application_form_version = next_version
    db.add(AcceleratorApplicationFormVersion(
        cohort_id=cohort.id,
        version=next_version,
        schema=cohort.application_form_schema,
        published_by_user_id=user.id,
    ))
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="application_form.published",
        target_type="cohort", target_id=cohort.id,
        details={"version": next_version},
    )
    await db.commit()
    await db.refresh(cohort)
    return cohort_dict(cohort)


@router.get("/cohorts/{cohort_id}/application-form/versions")
async def list_application_form_versions(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    rows = (await db.execute(
        select(AcceleratorApplicationFormVersion)
        .where(AcceleratorApplicationFormVersion.cohort_id == cohort.id)
        .order_by(AcceleratorApplicationFormVersion.version.desc())
    )).scalars().all()
    return [{
        "id": row.id,
        "version": row.version,
        "schema": row.schema or {},
        "published_by_user_id": row.published_by_user_id,
        "published_at": row.published_at,
        "current": row.version == cohort.application_form_version,
    } for row in rows]


@router.get("/cohorts/{cohort_id}/program-config")
async def get_program_config(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    if not user.is_admin and not await is_accelerator_organizer(db, user.id, cohort.accelerator_id):
        tracker_access = bool(await tracker_membership_ids(db, user.id, cohort.id))
        expert_access = (await db.execute(
            select(AcceleratorMatch.id)
            .join(AcceleratorMatchProfile, AcceleratorMatchProfile.id == AcceleratorMatch.counterpart_profile_id)
            .where(
                AcceleratorMatch.cohort_id == cohort.id,
                AcceleratorMatch.status == "active",
                AcceleratorMatchProfile.user_id == user.id,
                AcceleratorMatchProfile.role == "expert",
            )
            .limit(1)
        )).scalar_one_or_none() is not None
        if not expert_access:
            expert_access = (await db.execute(
                select(AcceleratorDemoDayExpert.id)
                .join(
                    AcceleratorDemoDay,
                    AcceleratorDemoDay.id == AcceleratorDemoDayExpert.demo_day_id,
                )
                .where(
                    AcceleratorDemoDay.cohort_id == cohort.id,
                    AcceleratorDemoDayExpert.user_id == user.id,
                )
                .limit(1)
            )).scalar_one_or_none() is not None
        member = (await db.execute(select(AcceleratorMembership.id).where(
            AcceleratorMembership.cohort_id == cohort.id,
            AcceleratorMembership.user_id == user.id,
            AcceleratorMembership.status == "enrolled",
        ))).scalar_one_or_none()
        if member is None and not tracker_access and not expert_access:
            raise HTTPException(status_code=403, detail="Нет доступа к потоку")
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        config = (await db.execute(select(AcceleratorProgramConfig).where(
            AcceleratorProgramConfig.cohort_id == cohort.id
        ))).scalar_one()
        modules = {key: bool((config.modules or {}).get(key, default)) for key, default in DEFAULT_MODULES.items()}
        locked = {key: value for key, value in (config.locked_modules or {}).items() if key in DEFAULT_MODULES}
        return {"cohort_id": cohort.id, "version": config.version, "modules": modules, "locked_modules": locked}
    return await cached_json(cohort.id, f"get_program_config:user:{user.id}", snapshot)


@router.patch("/cohorts/{cohort_id}/program-config")
async def update_program_config(
    cohort_id: int,
    payload: ProgramConfigUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    # Product modules define what Pitchy sells to an accelerator. They are
    # provisioned only by Pitchy owners (global admins), never by a customer
    # organizer. Keep this check server-side so a hidden UI cannot be bypassed.
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Настройка разделов доступна только владельцам Pitchy")
    require_mutable_cohort(cohort)
    config = (await db.execute(
        select(AcceleratorProgramConfig)
        .where(AcceleratorProgramConfig.cohort_id == cohort.id)
        .with_for_update()
    )).scalar_one()
    if payload.version != config.version:
        raise HTTPException(status_code=409, detail="Настройки уже изменились; обновите страницу")
    unknown = set(payload.modules) - set(DEFAULT_MODULES)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Неизвестные модули: {', '.join(sorted(unknown))}")
    next_modules = {
        key: payload.modules.get(key, bool((config.modules or {}).get(key, default)))
        for key, default in DEFAULT_MODULES.items()
    }
    for key, required_value in (config.locked_modules or {}).items():
        if next_modules.get(key) != required_value:
            raise HTTPException(status_code=409, detail=f"Модуль {key} зафиксирован главным администратором")
    previous = config.modules or {}
    config.modules = next_modules
    config.version += 1
    config.updated_by_user_id = user.id
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="program_config.updated",
        target_type="program_config",
        target_id=config.id,
        details={"from": previous, "to": next_modules, "version": config.version},
    )
    await db.commit()
    return {"cohort_id": cohort.id, "version": config.version, "modules": config.modules, "locked_modules": config.locked_modules}


async def stage_actions(db: AsyncSession, stage_id: int) -> list[AcceleratorProgramAction]:
    return list((await db.execute(select(AcceleratorProgramAction).where(
        AcceleratorProgramAction.stage_id == stage_id
    ).order_by(AcceleratorProgramAction.position))).scalars().all())


def artifact_dict(row: AcceleratorArtifact, *, include_private: bool = True) -> dict:
    data = {
        "id": row.id,
        "action_id": row.action_id,
        "membership_id": row.membership_id,
        "project_id": row.project_id,
        "artifact_type": row.artifact_type,
        "status": row.status,
        "title": row.title,
        "visibility": row.visibility or {},
        "shared_at": row.shared_at,
        "completed_at": row.completed_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
    if include_private:
        data.update({
            "summary": row.summary,
            "url": row.url,
            "source_type": row.source_type,
            "source_id": row.source_id,
        })
    return data


def program_action_dict(
    row: AcceleratorProgramAction, artifact: AcceleratorArtifact | None = None
) -> dict:
    return {
        "id": row.id,
        "action_type": row.action_type,
        "title": row.title,
        "description": row.description,
        "position": row.position,
        "required": row.required,
        "config": row.config or {},
        "artifact": artifact_dict(artifact) if artifact else None,
    }


async def manager_stage_dict(db: AsyncSession, stage: AcceleratorProgramStage) -> dict:
    materials = await stage_materials(db, stage.id)
    actions = await stage_actions(db, stage.id)
    homework_ids = list((await db.execute(select(AcceleratorHomeworkAssignment.id).where(
        AcceleratorHomeworkAssignment.stage_id == stage.id
    ))).scalars().all())
    return {
        "id": stage.id,
        "cohort_id": stage.cohort_id,
        "title": stage.title,
        "description": stage.description,
        "position": stage.position,
        "unlock_at": stage.unlock_at,
        "due_at": stage.due_at,
        "required": stage.required,
        "completion_policy": stage_completion_policy(stage),
        "status": stage.status,
        "published_at": stage.published_at,
        "materials": [program_material_dict(row) for row in materials],
        "actions": [program_action_dict(row) for row in actions],
        "homework_assignment_ids": homework_ids,
        "timeline": await stage_timeline(db, stage, published_only=False),
    }


async def resident_program_rows(
    db: AsyncSession, membership: AcceleratorMembership
) -> list[dict]:
    await complete_due_events(db, membership.cohort_id)
    stages = list((await db.execute(select(AcceleratorProgramStage).where(
        AcceleratorProgramStage.cohort_id == membership.cohort_id,
        AcceleratorProgramStage.status == "published",
    ).order_by(AcceleratorProgramStage.position))).scalars().all())
    progress = await ProgramProgressService(db).get_membership_progress(membership.id)
    progress_by_stage = {row["stage_id"]: row for row in progress["stages"]}
    completed_material_ids = set((await db.execute(select(AcceleratorProgramMaterialProgress.material_id).where(
        AcceleratorProgramMaterialProgress.membership_id == membership.id
    ))).scalars().all())
    artifact_rows = list((await db.execute(select(AcceleratorArtifact).where(
        AcceleratorArtifact.membership_id == membership.id
    ))).scalars().all())
    artifacts_by_action = {row.action_id: row for row in artifact_rows}
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == membership.cohort_id
    ))).scalar_one_or_none()
    artifacts_enabled = bool(config and (config.modules or {}).get("pitchy_artifacts"))
    track_progress = (config.modules or {}).get("program_progress", True) if config else True
    result = []
    for stage in stages:
        stage_progress = progress_by_stage[stage.id]
        locked = track_progress and stage_progress["state"] == "locked"
        materials = await stage_materials(db, stage.id)
        actions = await stage_actions(db, stage.id) if artifacts_enabled else []
        result.append({
            "id": stage.id,
            "title": stage.title,
            "description": stage.description,
            "position": stage.position,
            "unlock_at": stage.unlock_at,
            "due_at": stage.due_at,
            "required": stage.required,
            "state": stage_progress["state"],
            "completion_source": stage_progress["completion_source"],
            "waiver_reason": stage_progress["waiver_reason"],
            "completed_required": stage_progress["completed_required"],
            "required_total": stage_progress["required_total"],
            "blockers": stage_progress["blockers"],
            "requirements": stage_progress["requirements"],
            "materials": [] if locked else [
                program_material_dict(row, completed_material_ids) for row in materials
            ],
            "actions": [] if locked else [
                program_action_dict(row, artifacts_by_action.get(row.id)) for row in actions
            ],
            "timeline": [] if locked else await stage_timeline(
                db, stage, published_only=True
            ),
        })
    return result


@router.get("/cohorts/{cohort_id}/program-stages")
async def list_program_stages(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    await complete_due_events(db, cohort.id)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        rows = (await db.execute(select(AcceleratorProgramStage).where(
            AcceleratorProgramStage.cohort_id == cohort.id,
            AcceleratorProgramStage.status != "archived",
        ).order_by(AcceleratorProgramStage.position))).scalars().all()
        return [await manager_stage_dict(db, row) for row in rows]
    return await cached_json(cohort.id, f"list_program_stages:user:{user.id}", snapshot)


@router.post("/cohorts/{cohort_id}/program-stages")
async def create_program_stage(
    cohort_id: int,
    payload: ProgramStageCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await claim_program_material_files(
        db, cohort_id=cohort.id, materials=payload.materials
    )
    max_position = (await db.execute(select(func.max(AcceleratorProgramStage.position)).where(
        AcceleratorProgramStage.cohort_id == cohort.id
    ))).scalar_one()
    stage = AcceleratorProgramStage(
        cohort_id=cohort.id,
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        position=(max_position or 0) + 1,
        unlock_at=payload.unlock_at,
        due_at=payload.due_at,
        required=payload.required,
        completion_policy=payload.completion_policy,
        created_by_user_id=user.id,
        updated_by_user_id=user.id,
    )
    db.add(stage)
    await db.flush()
    for position, material in enumerate(payload.materials, start=1):
        db.add(AcceleratorProgramMaterial(
            stage_id=stage.id,
            title=material.title.strip(),
            kind=material.kind,
            url=(material.url or "").strip() or None,
            content=(material.content or "").strip() or None,
            position=position,
            required=material.required,
        ))
    for position, action in enumerate(payload.actions, start=1):
        db.add(AcceleratorProgramAction(
            stage_id=stage.id,
            action_type=action.action_type,
            title=action.title.strip(),
            description=(action.description or "").strip() or None,
            position=position,
            required=action.required,
            config=action.config,
        ))
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="program_stage.created",
              target_type="program_stage", target_id=stage.id)
    await db.commit()
    return await manager_stage_dict(db, stage)


@router.put("/program-stages/{stage_id}")
async def update_program_stage(
    stage_id: int,
    payload: ProgramStageCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    stage = (await db.execute(select(AcceleratorProgramStage).where(
        AcceleratorProgramStage.id == stage_id
    ).with_for_update())).scalar_one_or_none()
    if not stage:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    cohort = await get_cohort_or_404(db, stage.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if stage.status != "draft":
        raise HTTPException(status_code=409, detail="Опубликованный этап нельзя менять")
    await claim_program_material_files(
        db, cohort_id=cohort.id, materials=payload.materials
    )
    stage.title = payload.title.strip()
    stage.description = (payload.description or "").strip() or None
    stage.unlock_at = payload.unlock_at
    stage.due_at = payload.due_at
    stage.required = payload.required
    stage.completion_policy = payload.completion_policy
    stage.updated_by_user_id = user.id
    await db.execute(delete(AcceleratorProgramMaterial).where(
        AcceleratorProgramMaterial.stage_id == stage.id
    ))
    await db.execute(delete(AcceleratorProgramAction).where(
        AcceleratorProgramAction.stage_id == stage.id
    ))
    for position, material in enumerate(payload.materials, start=1):
        db.add(AcceleratorProgramMaterial(
            stage_id=stage.id, title=material.title.strip(), kind=material.kind,
            url=(material.url or "").strip() or None,
            content=(material.content or "").strip() or None,
            position=position, required=material.required,
        ))
    for position, action in enumerate(payload.actions, start=1):
        db.add(AcceleratorProgramAction(
            stage_id=stage.id, action_type=action.action_type,
            title=action.title.strip(),
            description=(action.description or "").strip() or None,
            position=position, required=action.required, config=action.config,
        ))
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="program_stage.updated",
              target_type="program_stage", target_id=stage.id)
    await db.commit()
    return await manager_stage_dict(db, stage)


@router.post("/program-stages/{stage_id}/publish")
async def publish_program_stage(
    stage_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    stage = await db.get(AcceleratorProgramStage, stage_id)
    if not stage:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    cohort = await get_cohort_or_404(db, stage.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if stage.status != "draft":
        raise HTTPException(status_code=409, detail="Этап уже опубликован")
    stage.status = "published"
    stage.published_at = datetime.utcnow()
    stage.updated_by_user_id = user.id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="program_stage.published",
              target_type="program_stage", target_id=stage.id)
    await db.commit()
    return await manager_stage_dict(db, stage)


@router.post("/program-stages/{stage_id}/duplicate")
async def duplicate_program_stage(
    stage_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    source = await db.get(AcceleratorProgramStage, stage_id)
    if not source:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    cohort = await get_cohort_or_404(db, source.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    max_position = (await db.execute(select(func.max(AcceleratorProgramStage.position)).where(
        AcceleratorProgramStage.cohort_id == cohort.id
    ))).scalar_one() or 0
    duplicate = AcceleratorProgramStage(
        cohort_id=cohort.id, title=f"{source.title} — копия", description=source.description,
        position=max_position + 1, unlock_at=source.unlock_at, due_at=source.due_at,
        required=source.required, completion_policy=source.completion_policy or {},
        created_by_user_id=user.id, updated_by_user_id=user.id,
    )
    db.add(duplicate)
    await db.flush()
    for material in await stage_materials(db, source.id):
        db.add(AcceleratorProgramMaterial(
            stage_id=duplicate.id, title=material.title, kind=material.kind, url=material.url,
            content=material.content, position=material.position, required=material.required,
        ))
    for action in await stage_actions(db, source.id):
        db.add(AcceleratorProgramAction(
            stage_id=duplicate.id, action_type=action.action_type,
            title=action.title, description=action.description,
            position=action.position, required=action.required, config=action.config or {},
        ))
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="program_stage.duplicated",
              target_type="program_stage", target_id=duplicate.id, details={"source_id": source.id})
    await db.commit()
    return await manager_stage_dict(db, duplicate)


@router.post("/program-stages/{stage_id}/archive")
async def archive_program_stage(
    stage_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    stage = await db.get(AcceleratorProgramStage, stage_id)
    if not stage:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    cohort = await get_cohort_or_404(db, stage.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if stage.status == "archived":
        raise HTTPException(status_code=409, detail="Этап уже в архиве")
    stage.status = "archived"
    stage.position = -stage.id
    stage.updated_by_user_id = user.id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="program_stage.archived",
              target_type="program_stage", target_id=stage.id)
    await db.commit()
    return await manager_stage_dict(db, stage)


@router.put("/cohorts/{cohort_id}/program-stages/reorder")
async def reorder_program_stages(
    cohort_id: int,
    payload: ProgramStageReorder,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    stages = list((await db.execute(select(AcceleratorProgramStage).where(
        AcceleratorProgramStage.cohort_id == cohort.id,
        AcceleratorProgramStage.status != "archived",
    ).with_for_update())).scalars().all())
    if {stage.id for stage in stages} != set(payload.stage_ids):
        raise HTTPException(status_code=422, detail="Передайте все этапы потока без повторов")
    by_id = {stage.id: stage for stage in stages}
    for offset, stage in enumerate(stages, start=1):
        stage.position = -offset
    await db.flush()
    for position, stage_id in enumerate(payload.stage_ids, start=1):
        by_id[stage_id].position = position
        by_id[stage_id].updated_by_user_id = user.id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="program_stage.reordered",
              target_type="cohort", target_id=cohort.id,
              details={"stage_ids": payload.stage_ids})
    await db.commit()
    return [await manager_stage_dict(db, by_id[stage_id]) for stage_id in payload.stage_ids]


@router.get("/memberships/{membership_id}/program-stages")
async def list_resident_program_stages(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await get_resident_membership(db, membership_id, user)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        return await resident_program_rows(db, membership)
    return await cached_snapshot(membership.cohort_id, f"resident:list_resident_program_stages:membership:{membership_id}:user:{user.id}", snapshot)


@router.post("/program/materials/{material_id}/complete")
async def complete_program_material(
    material_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    material = await db.get(AcceleratorProgramMaterial, material_id)
    if not material:
        raise HTTPException(status_code=404, detail="Материал не найден")
    stage = await db.get(AcceleratorProgramStage, material.stage_id)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == stage.cohort_id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=404, detail="Материал не найден")
    rows = await resident_program_rows(db, membership)
    state = next((row["state"] for row in rows if row["id"] == stage.id), None)
    if state not in ("available", "in_progress", "overdue", "completed"):
        raise HTTPException(status_code=409, detail="Этап программы пока закрыт")
    existing = (await db.execute(select(AcceleratorProgramMaterialProgress).where(
        AcceleratorProgramMaterialProgress.material_id == material.id,
        AcceleratorProgramMaterialProgress.membership_id == membership.id,
    ))).scalar_one_or_none()
    if not existing:
        db.add(AcceleratorProgramMaterialProgress(material_id=material.id, membership_id=membership.id))
        await db.flush()
        stage_state = await ProgramProgressService(db).complete_or_reconcile_stage(
            membership.id, stage.id
        )
        cohort = await get_cohort_or_404(db, membership.cohort_id)
        add_audit(
            db,
            accelerator_id=cohort.accelerator_id,
            cohort_id=cohort.id,
            actor_user_id=user.id,
            action="program_material.completed",
            target_type="program_material",
            target_id=material.id,
            details={"membership_id": membership.id, "stage_id": stage.id},
        )
        if stage_state["became_completed"]:
            add_audit(
                db,
                accelerator_id=cohort.accelerator_id,
                cohort_id=cohort.id,
                actor_user_id=user.id,
                action="program_stage.completed",
                target_type="program_stage",
                target_id=stage.id,
                details={"membership_id": membership.id, "source": "auto"},
            )
        await db.commit()
    return {"material_id": material.id, "completed": True}


@router.post("/program/stages/{stage_id}/complete")
async def complete_program_stage(
    stage_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    stage = await db.get(AcceleratorProgramStage, stage_id)
    if not stage:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == stage.cohort_id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    rows = await resident_program_rows(db, membership)
    stage_row = next((row for row in rows if row["id"] == stage.id), None)
    if not stage_row:
        raise HTTPException(status_code=404, detail="Этап программы не найден")
    if stage_row["state"] in ("completed", "waived"):
        stage_state = await ProgramProgressService(db).complete_or_reconcile_stage(
            membership.id, stage.id
        )
        cohort = await get_cohort_or_404(db, membership.cohort_id)
        completion_logs = list((await db.execute(select(AcceleratorAuditLog).where(
            AcceleratorAuditLog.accelerator_id == cohort.accelerator_id,
            AcceleratorAuditLog.action == "program_stage.completed",
            AcceleratorAuditLog.target_type == "program_stage",
            AcceleratorAuditLog.target_id == stage.id,
        ))).scalars().all())
        if not any(
            (row.details or {}).get("membership_id") == membership.id
            for row in completion_logs
        ):
            add_audit(
                db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                actor_user_id=user.id, action="program_stage.completed",
                target_type="program_stage", target_id=stage.id,
                details={
                    "membership_id": membership.id,
                    "source": stage_state["completion_source"] or "auto",
                },
            )
        await db.commit()
        return {"stage_id": stage.id, "completed": True}
    if stage_row["state"] == "locked":
        raise HTTPException(status_code=409, detail="Этап программы пока закрыт")
    if stage_row["completion_source"] != "auto":
        blocker = (stage_row["blockers"] or [{}])[0]
        raise HTTPException(
            status_code=409,
            detail=blocker.get("reason") or "Этап пока нельзя завершить",
        )
    await ProgramProgressService(db).complete_or_reconcile_stage(membership.id, stage.id)
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="program_stage.completed",
        target_type="program_stage",
        target_id=stage.id,
        details={"membership_id": membership.id, "source": "auto"},
    )
    await db.commit()
    return {"stage_id": stage.id, "completed": True}


@router.post("/program/stages/{stage_id}/complete-manually")
async def complete_program_stage_manually(
    stage_id: int,
    payload: ProgramStageManualComplete,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    stage = await db.get(AcceleratorProgramStage, stage_id)
    membership = await db.get(AcceleratorMembership, payload.membership_id)
    if not stage or not membership or membership.cohort_id != stage.cohort_id:
        raise HTTPException(status_code=404, detail="Этап или резидент не найден")
    cohort = await get_cohort_or_404(db, stage.cohort_id)
    await require_tracker_membership_access(db, user, membership)
    explanation = await ProgramProgressService(db).explain_stage_state(
        membership.id, stage.id
    )
    if explanation["blockers"] and not all(
        row["kind"] == "manual_confirmation" for row in explanation["blockers"]
    ):
        raise HTTPException(status_code=409, detail=explanation["blockers"][0]["reason"])
    progress = (await db.execute(select(AcceleratorProgramStageProgress).where(
        AcceleratorProgramStageProgress.stage_id == stage.id,
        AcceleratorProgramStageProgress.membership_id == membership.id,
    ))).scalar_one_or_none()
    if not progress:
        progress = AcceleratorProgramStageProgress(
            stage_id=stage.id, membership_id=membership.id
        )
        db.add(progress)
    progress.completed_at = datetime.utcnow()
    progress.completion_source = "manual"
    progress.waiver_reason = None
    progress.completed_by_user_id = user.id
    progress.last_evaluated_at = datetime.utcnow()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="program_stage.completed_manually",
        target_type="program_stage", target_id=stage.id,
        details={"membership_id": membership.id, "reason": payload.reason},
    )
    await db.commit()
    return await ProgramProgressService(db).explain_stage_state(membership.id, stage.id)


@router.post("/program/stages/{stage_id}/waive")
async def waive_program_stage(
    stage_id: int,
    payload: ProgramStageWaive,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    stage = await db.get(AcceleratorProgramStage, stage_id)
    membership = await db.get(AcceleratorMembership, payload.membership_id)
    if not stage or not membership or membership.cohort_id != stage.cohort_id:
        raise HTTPException(status_code=404, detail="Этап или резидент не найден")
    cohort = await get_cohort_or_404(db, stage.cohort_id)
    await require_cohort_manager(db, user, cohort)
    progress = (await db.execute(select(AcceleratorProgramStageProgress).where(
        AcceleratorProgramStageProgress.stage_id == stage.id,
        AcceleratorProgramStageProgress.membership_id == membership.id,
    ))).scalar_one_or_none()
    if not progress:
        progress = AcceleratorProgramStageProgress(
            stage_id=stage.id, membership_id=membership.id
        )
        db.add(progress)
    progress.completed_at = datetime.utcnow()
    progress.completion_source = "waived"
    progress.waiver_reason = payload.reason.strip()
    progress.completed_by_user_id = user.id
    progress.last_evaluated_at = datetime.utcnow()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="program_stage.waived",
        target_type="program_stage", target_id=stage.id,
        details={"membership_id": membership.id, "reason": payload.reason.strip()},
    )
    await db.commit()
    return await ProgramProgressService(db).explain_stage_state(membership.id, stage.id)


@router.get("/cohorts/{cohort_id}/homework")
async def list_homework_assignments(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    await require_homework_module(db, cohort)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        assignment_query = select(AcceleratorHomeworkAssignment).where(
            AcceleratorHomeworkAssignment.cohort_id == cohort.id,
            AcceleratorHomeworkAssignment.status != "archived",
        )
        assigned_ids: set[int] | None = None
        if access_role == "tracker":
            assigned_ids = await tracker_membership_ids(db, user.id, cohort.id)
            assignment_query = assignment_query.where(AcceleratorHomeworkAssignment.status == "published")
        assignments = (await db.execute(
            assignment_query.order_by(AcceleratorHomeworkAssignment.created_at.desc())
        )).scalars().all()
        result = []
        if assigned_ids is not None:
            enrolled_count = (await db.execute(select(func.count(AcceleratorMembership.id)).where(
                AcceleratorMembership.id.in_(assigned_ids),
                AcceleratorMembership.status == "enrolled",
            ))).scalar_one()
        else:
            enrolled_count = (await db.execute(select(func.count(AcceleratorMembership.id)).where(
                AcceleratorMembership.cohort_id == cohort.id,
                AcceleratorMembership.role == "resident",
                AcceleratorMembership.status == "enrolled",
            ))).scalar_one()
        for assignment in assignments:
            target_ids = list((await db.execute(select(AcceleratorHomeworkTarget.membership_id).where(
                AcceleratorHomeworkTarget.assignment_id == assignment.id
            ))).scalars().all())
            if assigned_ids is not None:
                target_ids = [membership_id for membership_id in target_ids if membership_id in assigned_ids]
                if assignment.audience == "selected" and not target_ids:
                    continue
            status_query = (
                select(AcceleratorHomeworkSubmission.status, func.count(AcceleratorHomeworkSubmission.id))
                .where(AcceleratorHomeworkSubmission.assignment_id == assignment.id)
            )
            if assigned_ids is not None:
                status_query = status_query.where(AcceleratorHomeworkSubmission.membership_id.in_(assigned_ids))
            status_rows = (await db.execute(
                status_query.group_by(AcceleratorHomeworkSubmission.status)
            )).all()
            status_counts = {status: count for status, count in status_rows}
            eligible_ids = [m.id for m, _ in await homework_recipients(db, assignment)]
            if assigned_ids is not None: eligible_ids = [mid for mid in eligible_ids if mid in assigned_ids]
            attributed = await participant_results(db, eligible_ids, [assignment.id])
            participant_counts = {}
            for attributed_result in attributed.values():
                participant_counts[attributed_result.status] = participant_counts.get(attributed_result.status, 0) + 1
            result.append({
                "id": assignment.id,
                "cohort_id": assignment.cohort_id,
                "stage_id": assignment.stage_id,
                "title": assignment.title,
                "description": assignment.description,
                "assignment_type": assignment.assignment_type,
                "submission_mode": assignment.submission_mode,
                "min_participants": assignment.min_participants,
                "require_project": assignment.require_project,
                "quiz_questions": assignment.quiz_config or [],
                "passing_score": assignment.passing_score,
                "max_attempts": assignment.max_attempts,
                "pitchy_enabled": bool(assignment.pitchy_enabled),
                "pitchy_tools": assignment.pitchy_tools or [],
                "due_at": assignment.due_at,
                "status": assignment.status,
                "audience": assignment.audience,
                "target_membership_ids": target_ids,
                "target_count": len(target_ids) if assignment.audience == "selected" else enrolled_count,
                "allow_resubmit": assignment.allow_resubmit,
                "published_at": assignment.published_at,
                "created_at": assignment.created_at,
                "submission_counts": status_counts,
                "participant_counts": participant_counts,
            })
        return result
    return await cached_json(cohort.id, f"list_homework_assignments:user:{user.id}", snapshot)


@router.get("/cohorts/{cohort_id}/homework-review-queue")
async def homework_review_queue(
    cohort_id: int,
    stage_id: int | None = Query(default=None, gt=0),
    assignment_id: int | None = Query(default=None, gt=0),
    membership_id: int | None = Query(default=None, gt=0),
    team_id: int | None = Query(default=None, gt=0),
    tracker_user_id: int | None = Query(default=None, gt=0),
    status: str | None = Query(
        default=None,
        pattern="^(review_pending|submitted|needs_revision|accepted)$",
    ),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    await require_homework_module(db, cohort)
    query = (
        select(
            AcceleratorHomeworkSubmission,
            AcceleratorHomeworkAssignment,
            AcceleratorMembership,
            User,
            AcceleratorTeam,
        )
        .join(
            AcceleratorHomeworkAssignment,
            AcceleratorHomeworkAssignment.id
            == AcceleratorHomeworkSubmission.assignment_id,
        )
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id
            == AcceleratorHomeworkSubmission.membership_id,
        )
        .join(User, User.id == AcceleratorMembership.user_id)
        .outerjoin(
            AcceleratorTeam,
            AcceleratorTeam.id == AcceleratorHomeworkSubmission.team_id,
        )
        .where(AcceleratorHomeworkAssignment.cohort_id == cohort.id)
    )
    if stage_id is not None:
        query = query.where(AcceleratorHomeworkAssignment.stage_id == stage_id)
    if assignment_id is not None:
        query = query.where(
            AcceleratorHomeworkSubmission.assignment_id == assignment_id
        )
    if membership_id is not None:
        query = query.where(
            AcceleratorHomeworkSubmission.id.in_(select(AcceleratorHomeworkAttempt.submission_id).join(
                AcceleratorHomeworkParticipant, AcceleratorHomeworkParticipant.attempt_id==AcceleratorHomeworkAttempt.id).where(
                AcceleratorHomeworkParticipant.membership_id==membership_id))
        )
    if team_id is not None:
        query = query.where(AcceleratorHomeworkSubmission.team_id == team_id)
    if status == "review_pending":
        query = query.where(
            AcceleratorHomeworkSubmission.status == "submitted",
            or_(
                AcceleratorHomeworkAssignment.assignment_type != "quiz",
                AcceleratorHomeworkSubmission.passed.is_not(False),
            ),
        )
    elif status == "needs_revision":
        query = query.where(or_(
            AcceleratorHomeworkSubmission.status == "needs_revision",
            (
                (AcceleratorHomeworkAssignment.assignment_type == "quiz")
                & AcceleratorHomeworkSubmission.passed.is_(False)
            ),
        ))
    elif status == "submitted":
        query = query.where(AcceleratorHomeworkSubmission.status == "submitted")
    elif status == "accepted":
        query = query.where(AcceleratorHomeworkSubmission.status == "accepted")
    rows = (await db.execute(
        query.order_by(
            AcceleratorHomeworkSubmission.status != "submitted",
            AcceleratorHomeworkSubmission.submitted_at,
        )
    )).all()
    result = []
    for submission, assignment, membership, resident, team in rows:
        if access_role == "tracker":
            try:
                await homework_review_access(
                    db, user=user, cohort=cohort, submission=submission
                )
            except HTTPException:
                continue
        if submission.team_id is not None:
            tracker_ids = list((await db.execute(
                select(AcceleratorTeamTrackerAssignment.tracker_user_id).where(
                    AcceleratorTeamTrackerAssignment.team_id == submission.team_id
                )
            )).scalars().all())
        else:
            tracker_ids = sorted(
                await membership_tracker_user_ids(db, membership.id)
            )
        if tracker_user_id is not None and tracker_user_id not in tracker_ids:
            continue
        tracker_rows = (await db.execute(
            select(User.id, User.name).where(User.id.in_(tracker_ids))
        )).all() if tracker_ids else []
        data = homework_submission_dict(submission, resident=resident)
        data.update({
            "display_status": homework_display_status(assignment, submission),
            "assignment": {
                "id": assignment.id,
                "title": assignment.title,
                "stage_id": assignment.stage_id,
                "assignment_type": assignment.assignment_type,
                "submission_mode": assignment.submission_mode,
            "min_participants": assignment.min_participants,
            "require_project": assignment.require_project,
                "due_at": assignment.due_at,
                "passing_score": assignment.passing_score,
                "max_attempts": assignment.max_attempts,
            },
            "team": {"id": team.id, "name": team.name} if team else None,
            "trackers": [
                {"id": tracker_id, "name": tracker_name}
                for tracker_id, tracker_name in tracker_rows
            ],
        })
        result.append(data)
    return {"access_role": access_role, "items": result}


@router.put("/cohorts/{cohort_id}/homework-pitchy")
async def update_homework_pitchy_feature(
    cohort_id: int,
    payload: HomeworkPitchyCohortUpdate,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    if not admin.is_admin:
        raise HTTPException(status_code=403, detail="Требуются права глобального администратора")
    cohort = await get_cohort_or_404(db, cohort_id)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    previous = bool(cohort.homework_pitchy_enabled)
    cohort.homework_pitchy_enabled = payload.enabled
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=admin.id,
        action="homework.pitchy_feature_updated",
        target_type="cohort",
        target_id=cohort.id,
        details={"enabled": payload.enabled, "previous_enabled": previous},
    )
    await db.commit()
    return {"cohort_id": cohort.id, "enabled": payload.enabled}


@router.put("/homework/{assignment_id}/pitchy-tools")
async def update_homework_pitchy_tools(
    assignment_id: int,
    payload: HomeworkPitchyToolsUpdate,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    if not admin.is_admin:
        raise HTTPException(status_code=403, detail="Требуются права глобального администратора")
    assignment = (await db.execute(
        select(AcceleratorHomeworkAssignment)
        .where(AcceleratorHomeworkAssignment.id == assignment_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Домашнее задание не найдено")
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    if payload.tools and not assignment.pitchy_enabled:
        raise HTTPException(
            status_code=409,
            detail="Сначала разрешите Pitchy в этом домашнем задании",
        )
    previous = assignment.pitchy_tools or []
    assignment.pitchy_tools = list(payload.tools)
    assignment.updated_by_user_id = admin.id
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=admin.id,
        action="homework.pitchy_tools_updated",
        target_type="homework_assignment",
        target_id=assignment.id,
        details={"tools": payload.tools, "previous_tools": previous},
    )
    await db.commit()
    return {
        "assignment_id": assignment.id,
        "pitchy_enabled": bool(assignment.pitchy_enabled),
        "pitchy_tools": assignment.pitchy_tools,
    }


@router.post("/cohorts/{cohort_id}/homework")
async def create_homework_assignment(
    cohort_id: int,
    payload: HomeworkAssignmentCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    await validate_homework_targets(db, cohort.id, payload.target_membership_ids)
    await ensure_stage_for_cohort(db, payload.stage_id, cohort.id)
    if payload.due_at and payload.due_at <= datetime.utcnow():
        raise HTTPException(status_code=422, detail="Дедлайн должен быть в будущем")
    assignment = AcceleratorHomeworkAssignment(
        cohort_id=cohort.id,
        stage_id=payload.stage_id,
        title=payload.title.strip(),
        description=payload.description.strip(),
        due_at=payload.due_at,
        audience=payload.audience,
        allow_resubmit=payload.allow_resubmit,
        assignment_type=payload.assignment_type,
        submission_mode=payload.submission_mode,
        min_participants=payload.min_participants, require_project=payload.require_project,
        quiz_config=payload.quiz_questions or None,
        passing_score=payload.passing_score,
        max_attempts=payload.max_attempts,
        pitchy_enabled=(
            payload.pitchy_enabled
            if payload.pitchy_enabled is not None
            else bool(cohort.homework_pitchy_enabled)
        ),
        created_by_user_id=user.id,
        updated_by_user_id=user.id,
    )
    db.add(assignment)
    await db.flush()
    for membership_id in payload.target_membership_ids:
        db.add(AcceleratorHomeworkTarget(
            assignment_id=assignment.id,
            membership_id=membership_id,
        ))
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.created",
        target_type="homework_assignment",
        target_id=assignment.id,
        details={"audience": assignment.audience, "target_membership_ids": payload.target_membership_ids},
    )
    await db.commit()
    return {"id": assignment.id, "status": assignment.status}


@router.put("/homework/{assignment_id}")
async def update_homework_assignment(
    assignment_id: int,
    payload: HomeworkAssignmentCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = (await db.execute(select(AcceleratorHomeworkAssignment).where(
        AcceleratorHomeworkAssignment.id == assignment_id
    ).with_for_update())).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Домашнее задание не найдено")
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    if assignment.status != "draft":
        raise HTTPException(status_code=409, detail="После публикации задание нельзя редактировать")
    await validate_homework_targets(db, cohort.id, payload.target_membership_ids)
    await ensure_stage_for_cohort(db, payload.stage_id, cohort.id)
    if payload.due_at and payload.due_at <= datetime.utcnow():
        raise HTTPException(status_code=422, detail="Дедлайн должен быть в будущем")
    assignment.title = payload.title.strip()
    assignment.stage_id = payload.stage_id
    assignment.description = payload.description.strip()
    assignment.due_at = payload.due_at
    assignment.audience = payload.audience
    assignment.allow_resubmit = payload.allow_resubmit
    assignment.assignment_type = payload.assignment_type
    assignment.submission_mode = payload.submission_mode
    assignment.min_participants = payload.min_participants
    assignment.require_project = payload.require_project
    assignment.quiz_config = payload.quiz_questions or None
    assignment.passing_score = payload.passing_score
    assignment.max_attempts = payload.max_attempts
    if payload.pitchy_enabled is not None:
        assignment.pitchy_enabled = payload.pitchy_enabled
        if not payload.pitchy_enabled:
            assignment.pitchy_tools = []
    assignment.updated_by_user_id = user.id
    await db.execute(delete(AcceleratorHomeworkTarget).where(
        AcceleratorHomeworkTarget.assignment_id == assignment.id
    ))
    for membership_id in payload.target_membership_ids:
        db.add(AcceleratorHomeworkTarget(assignment_id=assignment.id, membership_id=membership_id))
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.updated",
        target_type="homework_assignment",
        target_id=assignment.id,
    )
    await db.commit()
    return {"id": assignment.id, "status": assignment.status}


@router.post("/homework/{assignment_id}/publish")
async def publish_homework_assignment(
    assignment_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = (await db.execute(select(AcceleratorHomeworkAssignment).where(
        AcceleratorHomeworkAssignment.id == assignment_id
    ).with_for_update())).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Домашнее задание не найдено")
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_homework_module(db, cohort)
    require_mutable_cohort(cohort)
    if assignment.status != "draft":
        raise HTTPException(status_code=409, detail="Задание уже опубликовано")
    recipients = await homework_recipients(db, assignment)
    if not recipients:
        raise HTTPException(status_code=409, detail="В аудитории задания нет зачисленных резидентов")
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    assignment.status = "published"
    assignment.published_at = datetime.utcnow()
    assignment.updated_by_user_id = user.id
    frontend_url = os.getenv("FRONTEND_URL", "https://pitchy.pro").rstrip("/")
    notification_ids = []
    for membership, resident in recipients:
        deadline = f"\nДедлайн: {assignment.due_at.strftime('%d.%m.%Y %H:%M')}" if assignment.due_at else ""
        notification = await enqueue_notification(
            db,
            accelerator_id=accelerator.id,
            cohort_id=cohort.id,
            recipient_email=resident.email, recipient_user_id=resident.id,
            event_type="homework_published",
            subject=f"Новое задание: {assignment.title}",
            body=(
                f"Здравствуйте, {resident.name}!\n\nВ потоке «{cohort.name}» опубликовано задание "
                f"«{assignment.title}».{deadline}\n\nОткрыть: {frontend_url}/accelerator"
            ),
            idempotency_key=f"homework-published:{assignment.id}:{membership.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db,
        accelerator_id=accelerator.id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.published",
        target_type="homework_assignment",
        target_id=assignment.id,
        details={"recipient_count": len(recipients)},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return {"id": assignment.id, "status": assignment.status, "recipient_count": len(recipients)}


@router.post("/homework/{assignment_id}/remind")
async def remind_homework_assignment(
    assignment_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    if assignment.status != "published":
        raise HTTPException(status_code=409, detail="Напоминание доступно только для опубликованного задания")
    recipients = await homework_recipients(db, assignment)
    completed_statuses = (
        ("accepted",)
        if assignment.assignment_type == "quiz"
        else ("accepted", "submitted")
    )
    attributed = await participant_results(db, [m.id for m, _ in recipients], [assignment.id])
    completed_or_waiting_ids = {mid for (aid,mid), result in attributed.items() if result.status in completed_statuses}
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    frontend_url = os.getenv("FRONTEND_URL", "https://pitchy.pro").rstrip("/")
    notification_ids = []
    today = datetime.utcnow().date().isoformat()
    for membership, resident in recipients:
        if membership.id in completed_or_waiting_ids:
            continue
        notification = await enqueue_notification(
            db,
            accelerator_id=accelerator.id,
            cohort_id=cohort.id,
            recipient_email=resident.email, recipient_user_id=resident.id,
            event_type="homework_reminder",
            subject=f"Напоминание о задании: {assignment.title}",
            body=f"Здравствуйте, {resident.name}!\n\nЗадание «{assignment.title}» ожидает выполнения или доработки.\n\nОткрыть: {frontend_url}/accelerator",
            idempotency_key=f"homework-reminder:{assignment.id}:{membership.id}:{today}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db,
        accelerator_id=accelerator.id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.reminded",
        target_type="homework_assignment",
        target_id=assignment.id,
        details={"recipient_count": len(notification_ids)},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return {"id": assignment.id, "reminded": len(notification_ids)}


@router.post("/homework/{assignment_id}/duplicate")
async def duplicate_homework_assignment(
    assignment_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    source = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, source.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    duplicate = AcceleratorHomeworkAssignment(
        cohort_id=source.cohort_id, stage_id=source.stage_id,
        title=f"{source.title} — копия", description=source.description,
        due_at=source.due_at if source.due_at and source.due_at > datetime.utcnow() else None,
        audience=source.audience, allow_resubmit=source.allow_resubmit,
        assignment_type=source.assignment_type, submission_mode=source.submission_mode,
        min_participants=source.min_participants, require_project=source.require_project,
        quiz_config=source.quiz_config, passing_score=source.passing_score,
        max_attempts=source.max_attempts, pitchy_enabled=source.pitchy_enabled,
        pitchy_tools=source.pitchy_tools or [],
        created_by_user_id=user.id, updated_by_user_id=user.id,
    )
    db.add(duplicate)
    await db.flush()
    target_ids = list((await db.execute(select(AcceleratorHomeworkTarget.membership_id).where(
        AcceleratorHomeworkTarget.assignment_id == source.id
    ))).scalars().all())
    for membership_id in target_ids:
        db.add(AcceleratorHomeworkTarget(assignment_id=duplicate.id, membership_id=membership_id))
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="homework.duplicated",
              target_type="homework_assignment", target_id=duplicate.id,
              details={"source_id": source.id})
    await db.commit()
    return {"id": duplicate.id, "status": duplicate.status}


@router.post("/homework/{assignment_id}/archive")
async def archive_homework_assignment(
    assignment_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    if assignment.status == "archived":
        raise HTTPException(status_code=409, detail="Задание уже в архиве")
    assignment.status = "archived"
    assignment.archived_at = datetime.utcnow()
    assignment.updated_by_user_id = user.id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="homework.archived",
              target_type="homework_assignment", target_id=assignment.id)
    await db.commit()
    return {"id": assignment.id, "status": assignment.status}



async def homework_exception_target(db, assignment_id, membership_id, user):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_homework_module(db, cohort)
    membership = await db.get(AcceleratorMembership, membership_id)
    if (
        not membership
        or membership.cohort_id != cohort.id
        or membership.role != "resident"
        or membership.status != "enrolled"
    ):
        raise HTTPException(404, "Зачисленный резидент не найден")
    if (
        assignment.audience == "selected"
        and not (
            await db.execute(
                select(AcceleratorHomeworkTarget.id).where(
                    AcceleratorHomeworkTarget.assignment_id == assignment.id,
                    AcceleratorHomeworkTarget.membership_id == membership.id,
                )
            )
        ).first()
    ):
        raise HTTPException(409, "Задание не назначено этому резиденту")
    return assignment, cohort, membership


@router.get("/homework/{assignment_id}/exceptions")
async def list_homework_exceptions(
    assignment_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    rows = (
        await db.execute(
            select(AcceleratorHomeworkException).where(
                AcceleratorHomeworkException.assignment_id == assignment_id
            )
        )
    ).scalars()
    return [
        {
            "membership_id": r.membership_id,
            "allow_individual": r.allow_individual,
            "due_at": r.due_at,
            "reason": r.reason,
        }
        for r in rows
    ]


@router.put("/homework/{assignment_id}/exceptions/{membership_id}")
async def set_homework_exception(
    assignment_id: int,
    membership_id: int,
    payload: HomeworkExceptionUpsert,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment, cohort, membership = await homework_exception_target(
        db, assignment_id, membership_id, user
    )
    # Serialize exception changes with submission scope resolution.
    await db.execute(
        select(AcceleratorMembership)
        .where(AcceleratorMembership.id == membership_id)
        .with_for_update()
    )
    from accelerator_homework_service import exception_rule

    rule = await exception_rule(db, assignment_id, membership_id)
    if not rule:
        rule = AcceleratorHomeworkException(
            assignment_id=assignment_id, membership_id=membership_id
        )
        db.add(rule)
    rule.allow_individual = payload.allow_individual
    rule.due_at = payload.due_at
    rule.reason = payload.reason.strip()
    rule.created_by_user_id = user.id
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.exception_updated",
        target_type="membership",
        target_id=membership_id,
        details={"assignment_id": assignment_id, **payload.model_dump(mode="json")},
    )
    await db.commit()
    return {
        "membership_id": membership_id,
        "allow_individual": rule.allow_individual,
        "due_at": rule.due_at,
        "reason": rule.reason,
    }


@router.get("/homework/{assignment_id}/credit-options")
async def homework_credit_options(
    assignment_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_cohort_manager(db, user, cohort)
    rows = (
        await db.execute(
            select(AcceleratorHomeworkAttempt)
            .join(
                AcceleratorHomeworkSubmission,
                AcceleratorHomeworkSubmission.id
                == AcceleratorHomeworkAttempt.submission_id,
            )
            .where(
                AcceleratorHomeworkSubmission.assignment_id == assignment_id,
                or_(AcceleratorHomeworkAttempt.review_status == "accepted",
                    and_(AcceleratorHomeworkAttempt.review_status.is_(None),
                        AcceleratorHomeworkAttempt.attempt_number==AcceleratorHomeworkSubmission.attempt_count,
                        AcceleratorHomeworkSubmission.status=="accepted")),
            )
            .order_by(AcceleratorHomeworkAttempt.created_at.desc())
        )
    ).scalars()
    return [
        {
            "attempt_id": r.id,
            "attempt_number": r.attempt_number,
            "context": r.context or {},
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.post("/homework/{assignment_id}/credits/{membership_id}")
async def grant_homework_credit(
    assignment_id: int,
    membership_id: int,
    payload: HomeworkCreditGrant,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment, cohort, membership = await homework_exception_target(
        db, assignment_id, membership_id, user
    )
    attempt = (
        await db.execute(
            select(AcceleratorHomeworkAttempt)
            .where(AcceleratorHomeworkAttempt.id == payload.attempt_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    submission = (
        await db.get(AcceleratorHomeworkSubmission, attempt.submission_id)
        if attempt
        else None
    )
    if (
        not attempt
        or not submission
        or submission.assignment_id != assignment_id
        or attempt_status(attempt, submission) != "accepted"
    ):
        raise HTTPException(409, "Выберите принятую версию работы именно этого задания")
    existing = (
        await db.execute(
            select(AcceleratorHomeworkParticipant.id).where(
                AcceleratorHomeworkParticipant.attempt_id == attempt.id,
                AcceleratorHomeworkParticipant.membership_id == membership.id,
            )
        )
    ).first()
    if not existing:
        db.add(
            AcceleratorHomeworkParticipant(
                attempt_id=attempt.id,
                membership_id=membership.id,
                granted_by_user_id=user.id,
            )
        )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.credit_granted",
        target_type="membership",
        target_id=membership_id,
        details={
            "assignment_id": assignment.id,
            "attempt_id": attempt.id,
            "reason": payload.reason,
        },
    )
    await db.flush()
    if assignment.stage_id:
        await ProgramProgressService(db).complete_or_reconcile_stage(
            membership.id, assignment.stage_id
        )
    await db.commit()
    return {"credited": True, "membership_id": membership.id, "attempt_id": attempt.id}


@router.get("/memberships/{membership_id}/homework")
async def list_resident_homework(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.user_id != user.id or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Участие не найдено")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_homework_module(db, cohort)
    if membership.status != "enrolled":
        return []
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        selected_assignment_ids = select(AcceleratorHomeworkTarget.assignment_id).where(
            AcceleratorHomeworkTarget.membership_id == membership.id
        )
        assignments = (await db.execute(select(AcceleratorHomeworkAssignment).where(
            AcceleratorHomeworkAssignment.cohort_id == cohort.id,
            AcceleratorHomeworkAssignment.status == "published",
            or_(
                AcceleratorHomeworkAssignment.audience == "cohort",
                AcceleratorHomeworkAssignment.id.in_(selected_assignment_ids),
            ),
        ).order_by(
            AcceleratorHomeworkAssignment.due_at.is_(None),
            AcceleratorHomeworkAssignment.due_at,
            AcceleratorHomeworkAssignment.published_at.desc(),
        ))).scalars().all()
        results = await participant_results(db, [membership.id], [row.id for row in assignments])
        result = []
        for assignment in assignments:
            submission = results.get((assignment.id, membership.id))
            context, blocked_reason = await submission_context(db, assignment, membership)
            workspace = await scoped_submission(db, assignment, membership, context)
            due_at = await effective_due_at(db, assignment, membership.id)
            rule = await exception_rule(db, assignment.id, membership.id)
            submission_data = homework_submission_dict(submission) if submission else None
            if submission_data:
                submission_data["is_late"] = bool(due_at and submission.submitted_at > due_at)
            result.append({
                "id": assignment.id,
                "cohort_id": assignment.cohort_id,
                "stage_id": assignment.stage_id,
                "title": assignment.title,
                "description": assignment.description,
                "assignment_type": assignment.assignment_type,
                "submission_mode": assignment.submission_mode,
                "min_participants": assignment.min_participants,
                "require_project": assignment.require_project,
                "quiz_questions": [
                    {
                        "id": question.get("id"),
                        "prompt": question.get("prompt"),
                        "options": [
                            {"id": option.get("id"), "label": option.get("label")}
                            for option in question.get("options", [])
                        ],
                    }
                    for question in (assignment.quiz_config or [])
                ],
                "passing_score": assignment.passing_score,
                "max_attempts": assignment.max_attempts,
                "pitchy_enabled": bool(assignment.pitchy_enabled),
                "pitchy_tools": (
                    assignment.pitchy_tools or []
                    if assignment.pitchy_enabled
                    else []
                ),
                "due_at": due_at,
                "allow_resubmit": assignment.allow_resubmit,
                "published_at": assignment.published_at,
                "is_overdue": bool(due_at and due_at < datetime.utcnow() and not submission),
                "display_status": homework_display_status(assignment, submission) if submission else ("overdue" if due_at and due_at < datetime.utcnow() else "not_started"),
                "individual_instructions": rule.reason if rule and rule.allow_individual else None,
                "submission": submission_data,
                "workspace_submission": homework_submission_dict(workspace) if workspace else None,
                "submission_context": context,
                "blocked_reason": blocked_reason,
                "expected_revision": workspace.attempt_count if workspace else 0,
                "can_submit": not blocked_reason and (not workspace or workspace.status == "needs_revision" or (
                    assignment.allow_resubmit and (assignment.assignment_type != "quiz" or workspace.attempt_count < assignment.max_attempts))),
            })
        return result
    return await cached_snapshot(cohort.id, f"resident:list_resident_homework:membership:{membership_id}:user:{user.id}", snapshot)


@router.post("/homework/{assignment_id}/submission")
async def submit_homework(
    assignment_id: int,
    payload: HomeworkSubmissionUpsert,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_homework_module(db, cohort)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalar_one_or_none()
    if not membership or assignment.status != "published":
        raise HTTPException(status_code=404, detail="Домашнее задание недоступно")
    if assignment.audience == "selected":
        targeted = (await db.execute(select(AcceleratorHomeworkTarget.id).where(
            AcceleratorHomeworkTarget.assignment_id == assignment.id,
            AcceleratorHomeworkTarget.membership_id == membership.id,
        ))).scalar_one_or_none()
        if targeted is None:
            raise HTTPException(status_code=404, detail="Домашнее задание недоступно")
    require_mutable_cohort(cohort)
    context, blocked_reason = await submission_context(db, assignment, membership, lock=True)
    if blocked_reason:
        raise HTTPException(409, blocked_reason)
    if payload.expected_context is not None and payload.expected_context != context:
        raise HTTPException(409, "Состав исполнителей или проект изменился. Обновите задание перед отправкой.")
    team_id = context['team_id']
    if assignment.assignment_type == "quiz":
        if payload.answer_text or payload.attachments:
            raise HTTPException(status_code=422, detail="Для теста отправьте ответы на вопросы")
        questions = assignment.quiz_config or []
        expected_ids = {str(question.get("id")) for question in questions}
        if set(payload.quiz_answers) != expected_ids:
            raise HTTPException(status_code=422, detail="Ответьте на все вопросы теста")
        correct = sum(
            1 for question in questions
            if payload.quiz_answers.get(str(question.get("id"))) == next(
                (str(option.get("id")) for option in question.get("options", []) if option.get("correct") is True),
                None,
            )
        )
        score = round(correct * 100 / len(questions))
        passed = score >= int(assignment.passing_score or 0)
    else:
        if payload.quiz_answers:
            raise HTTPException(status_code=422, detail="Для этого задания отправьте текст или файлы")
        score = None
        passed = None
    submission = await scoped_submission(db, assignment, membership, context, lock=True)
    if payload.expected_revision is not None and payload.expected_revision != (submission.attempt_count if submission else 0):
        raise HTTPException(409, "Работу уже изменил другой участник. Обновите задание; ваш текст сохранён в форме.")
    now = datetime.utcnow()
    if submission:
        if assignment.assignment_type == "quiz" and submission.attempt_count >= assignment.max_attempts:
            raise HTTPException(status_code=409, detail="Количество попыток теста исчерпано")
        if not assignment.allow_resubmit and submission.status in ("submitted", "accepted"):
            raise HTTPException(status_code=409, detail="Повторная отправка для этого задания отключена")
        submission.answer_text = (payload.answer_text or "").strip() or None
        submission.attachments = payload.attachments
        submission.quiz_answers = payload.quiz_answers or None
        submission.score = score
        submission.passed = passed
        submission.status = "accepted" if passed is True else "submitted"
        submission.attempt_count += 1
        submission.submitted_at = now
        submission.reviewed_by_user_id = None
        submission.review_comment = None
        submission.reviewed_at = None
    else:
        submission = AcceleratorHomeworkSubmission(
            assignment_id=assignment.id,
            membership_id=membership.id,
            team_id=team_id,
            answer_text=(payload.answer_text or "").strip() or None,
            attachments=payload.attachments,
            quiz_answers=payload.quiz_answers or None,
            score=score,
            passed=passed,
            status="accepted" if passed is True else "submitted",
            submitted_at=now,
        )
        db.add(submission)
    submission.context = context
    await db.flush()
    await claim_accelerator_files(
        db,
        cohort_id=cohort.id,
        tokens=accelerator_file_tokens(payload.attachments),
        purpose="homework",
        submission_id=submission.id,
        uploader_user_id=user.id,
    )
    attempt = AcceleratorHomeworkAttempt(
        context=context,
        submission_id=submission.id,
        attempt_number=submission.attempt_count,
        answer_text=submission.answer_text,
        attachments=submission.attachments or [],
        quiz_answers=submission.quiz_answers,
        score=submission.score,
        passed=submission.passed,
        review_status=(
            "accepted"
            if submission.passed is True
            else "needs_revision"
            if assignment.assignment_type == "quiz"
            else "submitted"
        ),
    )
    db.add(attempt)
    await db.flush()
    for person in context['members']:
        db.add(AcceleratorHomeworkParticipant(attempt_id=attempt.id, membership_id=person['membership_id']))
    reviewer = await db.get(User, assignment.created_by_user_id)
    effective_tracker_ids = await membership_tracker_user_ids(db, membership.id)
    tracker_reviewers = (await db.execute(
        select(User).where(User.id.in_(effective_tracker_ids))
    )).scalars().all() if effective_tracker_ids else []
    reviewers = {
        row.id: row for row in ([reviewer] if reviewer else []) + list(tracker_reviewers)
        if row.is_active and row.deleted_at is None
    }
    notification_ids = []
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    for recipient in reviewers.values():
        notification = await enqueue_notification(
            db,
            accelerator_id=accelerator.id,
            cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id,
            event_type="homework_submitted",
            subject=f"Получен ответ: {assignment.title}",
            body=f"Резидент {user.name} отправил ответ на задание «{assignment.title}».\n\nОткрыть проверку: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
            idempotency_key=f"homework-submitted:{submission.id}:{submission.attempt_count}:{recipient.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.submitted",
        target_type="homework_submission",
        target_id=submission.id,
        details={"assignment_id": assignment.id, "attempt": submission.attempt_count},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    data = homework_submission_dict(submission)
    data["is_late"] = bool(assignment.due_at and submission.submitted_at > assignment.due_at)
    return data


@router.get("/homework/{assignment_id}/submissions")
async def list_homework_submissions(
    assignment_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    assignment = await get_homework_assignment_or_404(db, assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    await require_homework_module(db, cohort)
    submission_query = (
        select(AcceleratorHomeworkSubmission, User)
        .join(AcceleratorMembership, AcceleratorMembership.id == AcceleratorHomeworkSubmission.membership_id)
        .join(User, User.id == AcceleratorMembership.user_id)
        .where(AcceleratorHomeworkSubmission.assignment_id == assignment.id)
    )
    if access_role == "tracker":
        submission_query = submission_query.where(
            AcceleratorHomeworkSubmission.membership_id.in_(
                await tracker_membership_ids(db, user.id, cohort.id)
            )
        )
    rows = (await db.execute(
        submission_query.order_by(AcceleratorHomeworkSubmission.submitted_at.desc())
    )).all()
    result = []
    for submission, resident in rows:
        if access_role == "tracker" and submission.team_id is not None:
            team_tracker_id = (await db.execute(
                select(AcceleratorTeamTrackerAssignment.tracker_user_id).where(
                    AcceleratorTeamTrackerAssignment.team_id == submission.team_id
                )
            )).scalar_one_or_none()
            if team_tracker_id != user.id:
                continue
        data = homework_submission_dict(submission, resident=resident)
        data["is_late"] = bool(assignment.due_at and submission.submitted_at > assignment.due_at)
        result.append(data)
    return result


@router.patch("/homework/submissions/{submission_id}/review")
async def review_homework_submission(
    submission_id: int,
    payload: HomeworkReview,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    submission = (await db.execute(select(AcceleratorHomeworkSubmission).where(
        AcceleratorHomeworkSubmission.id == submission_id
    ).with_for_update())).scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="Ответ не найден")
    assignment = await get_homework_assignment_or_404(db, submission.assignment_id)
    if assignment.assignment_type == "quiz":
        raise HTTPException(status_code=409, detail="Результат теста рассчитывается автоматически")
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    await require_homework_module(db, cohort)
    membership = await db.get(AcceleratorMembership, submission.membership_id)
    access_role = await homework_review_access(
        db, user=user, cohort=cohort, submission=submission
    )
    require_mutable_cohort(cohort)
    if access_role == "tracker" and submission.status not in (
        "submitted", "needs_revision"
    ):
        raise HTTPException(status_code=409, detail="Ответ уже проверен")
    if access_role == "manager" and submission.status not in (
        "submitted", "needs_revision", "accepted"
    ):
        raise HTTPException(status_code=409, detail="Ответ нельзя проверить")
    if submission.status == payload.status:
        raise HTTPException(status_code=409, detail="У ответа уже выбран этот статус")
    previous_status = submission.status
    previous_reviewer_user_id = submission.reviewed_by_user_id
    submission.status = payload.status
    submission.review_comment = (payload.comment or "").strip() or None
    submission.reviewed_by_user_id = user.id
    submission.reviewed_at = datetime.utcnow()
    current_attempt = (await db.execute(
        select(AcceleratorHomeworkAttempt).where(
            AcceleratorHomeworkAttempt.submission_id == submission.id,
            AcceleratorHomeworkAttempt.attempt_number
            == submission.attempt_count,
        )
    )).scalar_one_or_none()
    if current_attempt:
        current_attempt.review_status = payload.status
        current_attempt.review_comment = submission.review_comment
        current_attempt.reviewed_by_user_id = user.id
        current_attempt.reviewed_at = submission.reviewed_at
    resident = await db.get(User, membership.user_id) if membership else None
    notification = None
    if resident:
        accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
        decision = "принят" if payload.status == "accepted" else "возвращён на доработку"
        notification = await enqueue_notification(
            db,
            accelerator_id=accelerator.id,
            cohort_id=cohort.id,
            recipient_email=resident.email, recipient_user_id=resident.id,
            event_type=f"homework_{payload.status}",
            subject=f"Ответ {decision}: {assignment.title}",
            body=(
                f"Здравствуйте, {resident.name}!\n\nВаш ответ на задание «{assignment.title}» {decision}."
                + (f"\n\nКомментарий: {submission.review_comment}" if submission.review_comment else "")
                + f"\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator"
            ),
            idempotency_key=f"homework-review:{submission.id}:{submission.attempt_count}:{payload.status}",
        )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="homework.reviewed",
        target_type="homework_submission",
        target_id=submission.id,
        details={
            "status": payload.status,
            "previous_status": previous_status,
            "assignment_id": assignment.id,
            "previous_reviewer_user_id": previous_reviewer_user_id,
            "manager_override": access_role == "manager"
            and previous_status in {"accepted", "needs_revision"},
        },
    )
    if assignment.stage_id:
        await db.flush()
        affected_membership_ids = await attribution_ids(db, submission.id, submission.attempt_count)
        progress_service = ProgramProgressService(db)
        for affected_membership_id in affected_membership_ids:
            stage_state = await progress_service.complete_or_reconcile_stage(
                affected_membership_id, assignment.stage_id
            )
            if stage_state["became_completed"]:
                add_audit(
                    db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                    actor_user_id=user.id, action="program_stage.completed",
                    target_type="program_stage", target_id=assignment.stage_id,
                    details={"membership_id": affected_membership_id, "source": "auto"},
                )
    await db.commit()
    if notification:
        background_tasks.add_task(process_notification_event, notification.id)
    return homework_submission_dict(submission, resident=resident)


@router.get("/homework/submissions/{submission_id}/attempts")
async def list_homework_attempts(
    submission_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    submission = await db.get(AcceleratorHomeworkSubmission, submission_id)
    if not submission:
        raise HTTPException(status_code=404, detail="Ответ не найден")
    assignment = await get_homework_assignment_or_404(db, submission.assignment_id)
    cohort = await get_cohort_or_404(db, assignment.cohort_id)
    membership = await db.get(AcceleratorMembership, submission.membership_id)
    if not membership:
        raise HTTPException(status_code=404, detail="Участник не найден")
    rows = await readable_attempts(db, submission, user)
    try:
        await homework_review_access(db, user=user, cohort=cohort, submission=submission)
        rows = list((await db.execute(select(AcceleratorHomeworkAttempt).where(
            AcceleratorHomeworkAttempt.submission_id==submission.id).order_by(AcceleratorHomeworkAttempt.attempt_number.desc()))).scalars())
    except HTTPException:
        if not rows: raise HTTPException(403, "Нет доступа к истории этой работы")
    await require_homework_module(db, cohort)
    return [{
        "id": row.id,
        "attempt_number": row.attempt_number,
        "context": row.context or {},
        "answer_text": row.answer_text,
        "attachments": row.attachments or [],
        "quiz_answers": row.quiz_answers or {},
        "score": row.score,
        "passed": row.passed,
        "review_status": row.review_status,
        "review_comment": row.review_comment,
        "reviewed_by_user_id": row.reviewed_by_user_id,
        "reviewed_at": row.reviewed_at,
        "quiz_results": homework_quiz_results(assignment, row)
        if assignment.assignment_type == "quiz"
        else [],
        "created_at": row.created_at,
    } for row in rows]


async def event_homework_links(db: AsyncSession, event_id: int) -> list[dict]:
    rows = (await db.execute(
        select(AcceleratorEventHomeworkLink, AcceleratorHomeworkAssignment)
        .join(AcceleratorHomeworkAssignment, AcceleratorHomeworkAssignment.id == AcceleratorEventHomeworkLink.assignment_id)
        .where(AcceleratorEventHomeworkLink.event_id == event_id)
        .order_by(AcceleratorEventHomeworkLink.position, AcceleratorEventHomeworkLink.id)
    )).all()
    return [{
        "assignment_id": link.assignment_id,
        "relation": link.relation,
        "title": assignment.title,
        "status": assignment.status,
    } for link, assignment in rows]


async def replace_event_homework_links(
    db: AsyncSession, event: AcceleratorEvent, links: list[dict]
) -> None:
    assignment_ids = [row["assignment_id"] for row in links]
    if assignment_ids:
        valid_ids = set((await db.execute(select(AcceleratorHomeworkAssignment.id).where(
            AcceleratorHomeworkAssignment.id.in_(assignment_ids),
            AcceleratorHomeworkAssignment.cohort_id == event.cohort_id,
            AcceleratorHomeworkAssignment.status != "archived",
        ))).scalars().all())
        if valid_ids != set(assignment_ids):
            raise HTTPException(status_code=422, detail="Одно из домашних заданий не относится к этому потоку")
    await db.execute(delete(AcceleratorEventHomeworkLink).where(
        AcceleratorEventHomeworkLink.event_id == event.id
    ))
    for position, row in enumerate(links):
        db.add(AcceleratorEventHomeworkLink(
            event_id=event.id,
            assignment_id=row["assignment_id"],
            relation=row["relation"],
            position=position,
        ))


def event_schedule_snapshot(row: AcceleratorEvent) -> dict:
    return {
        "starts_at": row.starts_at.isoformat(),
        "ends_at": row.ends_at.isoformat(),
        "status": row.status,
        "event_format": row.event_format,
        "location": row.location,
        "meeting_url": row.meeting_url,
    }


def add_event_change(
    db: AsyncSession,
    event: AcceleratorEvent,
    *,
    action: str,
    actor_user_id: int | None,
    reason: str | None = None,
    before: dict | None = None,
) -> None:
    db.add(AcceleratorEventChange(
        event_id=event.id,
        actor_user_id=actor_user_id,
        action=action,
        reason=reason,
        before=before,
        after=event_schedule_snapshot(event),
    ))


async def complete_due_events(db: AsyncSession, cohort_id: int) -> int:
    rows = list((await db.execute(
        select(AcceleratorEvent)
        .where(
            AcceleratorEvent.cohort_id == cohort_id,
            AcceleratorEvent.status == "published",
            AcceleratorEvent.ends_at <= datetime.utcnow(),
        )
        .with_for_update()
    )).scalars().all())
    now = datetime.utcnow()
    for event in rows:
        before = event_schedule_snapshot(event)
        event.status = "completed"
        event.completed_at = now
        add_event_change(
            db, event, action="completed", actor_user_id=None, before=before
        )
    if rows:
        await db.commit()
    return len(rows)


async def enqueue_event_change_notifications(
    db: AsyncSession,
    *,
    cohort: AcceleratorCohort,
    event: AcceleratorEvent,
    event_type: str,
    subject: str,
    body: str,
) -> list[int]:
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    recipients = (await db.execute(
        select(User).join(
            AcceleratorMembership,
            AcceleratorMembership.user_id == User.id,
        ).where(
            AcceleratorMembership.cohort_id == cohort.id,
            AcceleratorMembership.role == "resident",
            AcceleratorMembership.status == "enrolled",
            User.is_active.is_(True),
            User.deleted_at.is_(None),
        )
    )).scalars().all()
    ids = []
    for recipient in recipients:
        notification = await enqueue_notification(
            db,
            accelerator_id=accelerator.id,
            cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id,
            event_type=event_type,
            subject=subject,
            body=body,
            idempotency_key=f"{event_type}:{event.id}:{event.updated_at.isoformat()}:{recipient.id}",
        )
        ids.append(notification.id)
    return ids


from accelerator_attendance_service import checkin_session, token_event_id, validate_checkin_token, utc_datetime
from accelerator_team_attendance import team_attendance_members, record_team_attendance


async def attendance_write_context(db, event_id, *, edit_event=False):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(404, "Мероприятие не найдено")
    # Shared lifecycle locks allow different students to check in concurrently,
    # while archive/cancel/reschedule wait for the attendance transaction.
    cohort = (await db.execute(select(AcceleratorCohort).where(
        AcceleratorCohort.id == event.cohort_id
    ).with_for_update(read=True).execution_options(populate_existing=True))).scalar_one()
    require_mutable_cohort(cohort)
    event = (await db.execute(select(AcceleratorEvent).where(
        AcceleratorEvent.id == event_id
    ).with_for_update(read=not edit_event and cohort.attendance_scope != "team").execution_options(populate_existing=True))).scalar_one()
    await require_attendance_module(db, cohort)
    return event, cohort


def event_dict(row: AcceleratorEvent, *, attendance_count: int = 0, attendance: AcceleratorAttendanceRecord | None = None, homework_links: list[dict] | None = None, timezone: str | None = None, include_checkin: bool = False) -> dict:
    return {
        "id": row.id,
        "cohort_id": row.cohort_id,
        "stage_id": row.stage_id,
        "title": row.title,
        "description": row.description,
        "preview_url": row.preview_url,
        "event_type": row.event_type,
        "host_name": row.host_name,
        "starts_at": utc_datetime(row.starts_at),
        "ends_at": utc_datetime(row.ends_at),
        "event_format": row.event_format,
        "location": row.location,
        "meeting_url": row.meeting_url,
        "online_platform": row.online_platform,
        "recording_url": row.recording_url,
        "venue_details": row.venue_details,
        "map_url": row.map_url,
        "outcome": row.outcome,
        "next_step": row.next_step,
        "post_materials": row.post_materials or [],
        "cancellation_reason": row.cancellation_reason,
        "cancelled_at": utc_datetime(row.cancelled_at),
        "completed_at": utc_datetime(row.completed_at),
        "homework_links": homework_links or [],
        "status": row.status,
        "timezone": timezone,
        "checkin_opens_minutes": row.checkin_opens_minutes,
        "checkin_closes_minutes": row.checkin_closes_minutes,
        **({"checkin_url": checkin_session(row)["checkin_url"]} if include_checkin else {}),
        "attendance_count": attendance_count,
        "attendance": ({
            "status": attendance.status,
            "checked_in_at": utc_datetime(attendance.checked_in_at),
            "checkin_method": attendance.checkin_method,
            "comment": attendance.comment,
        } if attendance else None),
    }


@router.get("/cohorts/{cohort_id}/events")
async def list_events(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    await require_attendance_module(db, cohort)
    await complete_due_events(db, cohort.id)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        event_query = select(AcceleratorEvent).where(
            AcceleratorEvent.cohort_id == cohort.id,
            AcceleratorEvent.status != "archived",
        )
        if access_role == "tracker":
            event_query = event_query.where(
                AcceleratorEvent.status.in_(("published", "completed", "cancelled"))
            )
        rows = (await db.execute(event_query.order_by(AcceleratorEvent.starts_at))).scalars().all()
        count_query = (
            select(AcceleratorAttendanceRecord.event_id, func.count(AcceleratorAttendanceRecord.id))
            .where(AcceleratorAttendanceRecord.status == "present")
        )
        if access_role == "tracker":
            count_query = count_query.where(AcceleratorAttendanceRecord.membership_id.in_(
                await tracker_membership_ids(db, user.id, cohort.id)
            ))
        counts = dict((await db.execute(
            count_query.group_by(AcceleratorAttendanceRecord.event_id)
        )).all())
        if cohort.attendance_scope == "team":
            members_query = select(AcceleratorMembership).where(
                AcceleratorMembership.cohort_id == cohort.id,
                AcceleratorMembership.role == "resident", AcceleratorMembership.status == "enrolled",
            )
            if access_role == "tracker":
                members_query = members_query.where(AcceleratorMembership.id.in_(
                    await tracker_membership_ids(db,user.id,cohort.id)
                ))
            members = (await db.execute(members_query)).scalars().all()
            shared = await effective_attendance_records(db,members,[row.id for row in rows],cohorts={cohort.id:cohort})
            counts = {}
            for records in shared.values():
                for event_id, record in records.items():
                    if record.status == "present":
                        counts[event_id] = counts.get(event_id,0) + 1
        return [event_dict(
            row,
            attendance_count=counts.get(row.id, 0),
            include_checkin=access_role in ("global_admin", "organizer"),
            homework_links=await event_homework_links(db, row.id),
            timezone=cohort.timezone,
        ) for row in rows]
    return await cached_json(cohort.id, f"list_events:user:{user.id}", snapshot)


@router.post("/cohorts/{cohort_id}/events")
async def create_event(
    cohort_id: int,
    payload: EventCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    await ensure_stage_for_cohort(db, payload.stage_id, cohort.id)
    event = AcceleratorEvent(
        cohort_id=cohort.id, stage_id=payload.stage_id, title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        preview_url=(payload.preview_url or "").strip() or None,
        event_type=payload.event_type, host_name=(payload.host_name or "").strip() or None,
        starts_at=payload.starts_at, ends_at=payload.ends_at,
        event_format=payload.event_format, location=(payload.location or "").strip() or None,
        meeting_url=(payload.meeting_url or "").strip() or None,
        online_platform=(payload.online_platform or "").strip() or None,
        recording_url=(payload.recording_url or "").strip() or None,
        venue_details=(payload.venue_details or "").strip() or None,
        map_url=(payload.map_url or "").strip() or None,
        outcome=(payload.outcome or "").strip() or None,
        next_step=(payload.next_step or "").strip() or None,
        post_materials=payload.post_materials,
        checkin_code=secrets.token_urlsafe(24),
        checkin_opens_minutes=payload.checkin_opens_minutes,
        checkin_closes_minutes=payload.checkin_closes_minutes,
        created_by_user_id=user.id, updated_by_user_id=user.id,
    )
    db.add(event)
    await db.flush()
    await replace_event_homework_links(db, event, payload.homework_links)
    add_event_change(db, event, action="created", actor_user_id=user.id)
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="event.created", target_type="event", target_id=event.id)
    await db.commit()
    return event_dict(event, homework_links=await event_homework_links(db, event.id), timezone=cohort.timezone, include_checkin=True)


@router.put("/events/{event_id}")
async def update_event(
    event_id: int,
    payload: EventCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_attendance_module(db, cohort)
    require_mutable_cohort(cohort)
    if event.status != "draft":
        raise HTTPException(status_code=409, detail="Опубликованное мероприятие нельзя менять")
    await ensure_stage_for_cohort(db, payload.stage_id, cohort.id)
    before = event_schedule_snapshot(event)
    event.stage_id = payload.stage_id
    event.title = payload.title.strip()
    event.description = (payload.description or "").strip() or None
    event.preview_url = (payload.preview_url or "").strip() or None
    event.event_type = payload.event_type
    event.host_name = (payload.host_name or "").strip() or None
    event.starts_at = payload.starts_at
    event.ends_at = payload.ends_at
    event.event_format = payload.event_format
    event.location = (payload.location or "").strip() or None
    event.meeting_url = (payload.meeting_url or "").strip() or None
    event.online_platform = (payload.online_platform or "").strip() or None
    event.recording_url = (payload.recording_url or "").strip() or None
    event.venue_details = (payload.venue_details or "").strip() or None
    event.map_url = (payload.map_url or "").strip() or None
    event.outcome = (payload.outcome or "").strip() or None
    event.next_step = (payload.next_step or "").strip() or None
    event.post_materials = payload.post_materials
    event.checkin_opens_minutes = payload.checkin_opens_minutes
    event.checkin_closes_minutes = payload.checkin_closes_minutes
    event.updated_by_user_id = user.id
    await replace_event_homework_links(db, event, payload.homework_links)
    add_event_change(
        db, event, action="updated", actor_user_id=user.id, before=before
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="event.updated",
        target_type="event",
        target_id=event.id,
    )
    await db.commit()
    return event_dict(event, homework_links=await event_homework_links(db, event.id), timezone=cohort.timezone, include_checkin=True)


@router.patch("/events/{event_id}/details")
async def update_event_details(
    event_id: int,
    payload: EventDetailsUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event, cohort = await attendance_write_context(db, event_id, edit_event=True)
    await require_cohort_manager(db, user, cohort)
    if event.status not in ("published", "completed"):
        raise HTTPException(409, "Уточнить данные можно у опубликованного или завершённого мероприятия")
    fields = payload.model_dump(exclude_unset=True)
    before = {key: getattr(event, key) for key in fields}
    for key, value in fields.items():
        setattr(event, key, (value or "").strip() or None)
    event.updated_by_user_id = user.id
    db.add(AcceleratorEventChange(
        event_id=event.id, actor_user_id=user.id, action="details_updated",
        before=before, after={key: getattr(event, key) for key in fields},
    ))
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="event.details_updated",
              target_type="event", target_id=event.id)
    await db.commit()
    return event_dict(event, homework_links=await event_homework_links(db, event.id),
                      timezone=cohort.timezone, include_checkin=True)


@router.post("/events/{event_id}/publish")
async def publish_event(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_attendance_module(db, cohort)
    require_mutable_cohort(cohort)
    if event.status != "draft":
        raise HTTPException(status_code=409, detail="Мероприятие уже опубликовано")
    event.status = "published"
    event.published_at = datetime.utcnow()
    event.updated_by_user_id = user.id
    add_event_change(db, event, action="published", actor_user_id=user.id)
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="event.published", target_type="event", target_id=event.id)
    await db.commit()
    return event_dict(event, homework_links=await event_homework_links(db, event.id), timezone=cohort.timezone, include_checkin=True)


@router.post("/events/{event_id}/reschedule")
async def reschedule_event(
    event_id: int,
    payload: EventReschedule,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = (await db.execute(
        select(AcceleratorEvent)
        .where(AcceleratorEvent.id == event_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    if event.status != "published":
        raise HTTPException(status_code=409, detail="Перенести можно опубликованное мероприятие")
    before = event_schedule_snapshot(event)
    event.starts_at = payload.starts_at
    event.ends_at = payload.ends_at
    event.updated_by_user_id = user.id
    event.updated_at = datetime.utcnow()
    add_event_change(
        db,
        event,
        action="rescheduled",
        actor_user_id=user.id,
        reason=payload.reason.strip(),
        before=before,
    )
    notification_ids = await enqueue_event_change_notifications(
        db,
        cohort=cohort,
        event=event,
        event_type="event_rescheduled",
        subject=f"Мероприятие перенесено: {event.title}",
        body=(
            f"Новая дата: {event.starts_at.isoformat()} — {event.ends_at.isoformat()} "
            f"({cohort.timezone}).\n\nПричина: {payload.reason.strip()}"
        ),
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="event.rescheduled",
        target_type="event",
        target_id=event.id,
        details={"reason": payload.reason.strip(), "before": before},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return event_dict(
        event, include_checkin=True,
        homework_links=await event_homework_links(db, event.id),
        timezone=cohort.timezone,
    )


@router.post("/events/{event_id}/cancel")
async def cancel_event(
    event_id: int,
    payload: EventCancel,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = (await db.execute(
        select(AcceleratorEvent)
        .where(AcceleratorEvent.id == event_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    if event.status != "published":
        raise HTTPException(status_code=409, detail="Отменить можно опубликованное мероприятие")
    before = event_schedule_snapshot(event)
    event.status = "cancelled"
    event.cancellation_reason = payload.reason.strip()
    event.cancelled_at = datetime.utcnow()
    event.updated_by_user_id = user.id
    event.updated_at = event.cancelled_at
    add_event_change(
        db,
        event,
        action="cancelled",
        actor_user_id=user.id,
        reason=event.cancellation_reason,
        before=before,
    )
    notification_ids = await enqueue_event_change_notifications(
        db,
        cohort=cohort,
        event=event,
        event_type="event_cancelled",
        subject=f"Мероприятие отменено: {event.title}",
        body=f"Причина отмены: {event.cancellation_reason}",
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="event.cancelled",
        target_type="event",
        target_id=event.id,
        details={"reason": event.cancellation_reason, "before": before},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return event_dict(
        event, include_checkin=True,
        homework_links=await event_homework_links(db, event.id),
        timezone=cohort.timezone,
    )


@router.put("/events/{event_id}/followup")
async def update_event_followup(
    event_id: int,
    payload: EventFollowupUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = (await db.execute(
        select(AcceleratorEvent)
        .where(AcceleratorEvent.id == event_id)
        .with_for_update()
    )).scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    if event.status not in {"published", "completed"}:
        raise HTTPException(status_code=409, detail="Итоги доступны после публикации мероприятия")
    event.recording_url = (payload.recording_url or "").strip() or None
    event.outcome = (payload.outcome or "").strip() or None
    event.next_step = (payload.next_step or "").strip() or None
    event.post_materials = payload.post_materials
    event.updated_by_user_id = user.id
    add_event_change(db, event, action="followup_updated", actor_user_id=user.id)
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="event.followup_updated",
        target_type="event",
        target_id=event.id,
    )
    await db.commit()
    return event_dict(
        event, include_checkin=True,
        homework_links=await event_homework_links(db, event.id),
        timezone=cohort.timezone,
    )


@router.get("/events/{event_id}/history")
async def list_event_history(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    rows = (await db.execute(
        select(AcceleratorEventChange, User)
        .outerjoin(User, User.id == AcceleratorEventChange.actor_user_id)
        .where(AcceleratorEventChange.event_id == event.id)
        .order_by(AcceleratorEventChange.created_at.desc(), AcceleratorEventChange.id.desc())
    )).all()
    return [{
        "id": change.id,
        "action": change.action,
        "reason": change.reason,
        "before": change.before,
        "after": change.after,
        "created_at": utc_datetime(change.created_at),
        "actor": {"id": actor.id, "name": actor.name} if actor else None,
    } for change, actor in rows]


@router.get("/events/{event_id}/qr")
async def event_checkin_qr(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    import qrcode
    import qrcode.image.svg
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    url = checkin_session(event)["checkin_url"]
    image = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage)
    return Response(content=image.to_string(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


@router.get("/events/{event_id}/check-in-session")
async def event_checkin_session(
    event_id: int, user: User = Depends(get_async_current_user), db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(404, "Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    if event.status not in ("published", "completed"):
        raise HTTPException(409, "Сначала опубликуйте мероприятие")
    import qrcode
    import qrcode.image.svg
    from fastapi.encoders import jsonable_encoder
    session = checkin_session(event)
    image = qrcode.make(session["checkin_url"], image_factory=qrcode.image.svg.SvgPathImage)
    return JSONResponse(content=jsonable_encoder({
        "checkin_url": session["checkin_url"], "expires_at": session["expires_at"],
        "qr_svg": image.to_string().decode(),
    }), headers={"Cache-Control": "no-store"})


@router.post("/events/{event_id}/duplicate")
async def duplicate_event(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    source = await db.get(AcceleratorEvent, event_id)
    if not source:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, source.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    duplicate = AcceleratorEvent(
        cohort_id=source.cohort_id, stage_id=source.stage_id,
        title=f"{source.title} — копия", description=source.description,
        preview_url=source.preview_url,
        event_type=source.event_type, host_name=source.host_name,
        starts_at=source.starts_at, ends_at=source.ends_at,
        event_format=source.event_format, location=source.location, meeting_url=source.meeting_url,
        online_platform=source.online_platform, recording_url=source.recording_url,
        venue_details=source.venue_details, map_url=source.map_url,
        outcome=source.outcome, next_step=source.next_step,
        post_materials=source.post_materials or [],
        checkin_code=secrets.token_urlsafe(24),
        checkin_opens_minutes=source.checkin_opens_minutes,
        checkin_closes_minutes=source.checkin_closes_minutes,
        created_by_user_id=user.id, updated_by_user_id=user.id,
    )
    db.add(duplicate)
    await db.flush()
    source_links = await event_homework_links(db, source.id)
    await replace_event_homework_links(db, duplicate, source_links)
    add_event_change(db, duplicate, action="created", actor_user_id=user.id)
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="event.duplicated", target_type="event",
              target_id=duplicate.id, details={"source_id": source.id})
    await db.commit()
    return event_dict(duplicate, homework_links=await event_homework_links(db, duplicate.id), timezone=cohort.timezone, include_checkin=True)


@router.post("/events/{event_id}/archive")
async def archive_event(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_attendance_module(db, cohort)
    if event.status == "archived":
        raise HTTPException(status_code=409, detail="Мероприятие уже в архиве")
    event.status = "archived"
    event.updated_by_user_id = user.id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
              actor_user_id=user.id, action="event.archived", target_type="event", target_id=event.id)
    await db.commit()
    return event_dict(event, timezone=cohort.timezone, include_checkin=True)


@router.get("/events/{event_id}/attendance")
async def list_event_attendance(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    await require_attendance_module(db, cohort)
    attendance_query = (
        select(AcceleratorMembership, User)
        .join(User, User.id == AcceleratorMembership.user_id)
        .where(AcceleratorMembership.cohort_id == cohort.id,
               AcceleratorMembership.role == "resident",
               AcceleratorMembership.status == "enrolled")
    )
    if access_role == "tracker":
        attendance_query = attendance_query.where(AcceleratorMembership.id.in_(
            await tracker_membership_ids(db, user.id, cohort.id)
        ))
    rows = (await db.execute(attendance_query.order_by(User.name))).all()
    records = await effective_attendance_records(db, [member for member, _ in rows], [event.id], cohorts={cohort.id:cohort})
    result = []
    for membership, resident in rows:
        attendance = records.get(membership.id,{}).get(event.id)
        result.append({
            "membership_id": membership.id, "name": resident.name, "email": resident.email,
            "status": attendance.status if attendance else "not_marked",
            "checked_in_at": utc_datetime(attendance.checked_in_at) if attendance else None,
            "comment": attendance.comment if attendance else None,
        })
    return result


@router.get("/events/{event_id}/attendance/export.csv")
async def export_event_attendance(
    event_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event = await db.get(AcceleratorEvent, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Мероприятие не найдено")
    cohort = await get_cohort_or_404(db, event.cohort_id)
    rows = await list_event_attendance(event_id, user, db)
    status_labels = {
        "not_marked": "Не отмечен",
        "present": "Присутствовал",
        "absent": "Отсутствовал",
        "excused": "Уважительная причина",
    }
    csv_rows = [["Участник", "Email", "Статус", "Время отметки", "Комментарий"]]
    for row in rows:
        csv_rows.append([
            row["name"],
            row["email"],
            status_labels.get(row["status"], row["status"]),
            csv_datetime(row["checked_in_at"], cohort.timezone),
            row["comment"] or "",
        ])
    return Response(
        content=csv_content(csv_rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{csv_filename(f"event-{event.id}-attendance")}"'},
    )


@router.patch("/events/{event_id}/attendance")
async def mark_event_attendance(
    event_id: int,
    payload: AttendanceMark,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event, cohort = await attendance_write_context(db, event_id)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == payload.membership_id,
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=422, detail="Резидент не зачислен в этот поток")
    await require_tracker_membership_access(db, user, membership)
    if cohort.attendance_scope == "team":
        members = await team_attendance_members(db, cohort, membership, event_id=event.id)
        for member in members:
            await require_tracker_membership_access(db, user, member)
        await record_team_attendance(
            db, cohort=cohort, event=event, members=members, actor=user,
            status=payload.status, method="manual", comment=payload.comment,
        )
        await db.commit()
        return {"event_id": event.id, "membership_id": membership.id, "status": payload.status}
    record = (await db.execute(select(AcceleratorAttendanceRecord).where(
        AcceleratorAttendanceRecord.event_id == event.id,
        AcceleratorAttendanceRecord.membership_id == membership.id,
    ))).scalar_one_or_none()
    if payload.status == "not_marked":
        previous_status = record.status if record else "not_marked"
        if record:
            await db.delete(record)
        add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                  actor_user_id=user.id, action="attendance.cleared", target_type="event", target_id=event.id,
                  details={"membership_id": membership.id, "previous_status": previous_status})
    else:
        now = datetime.utcnow()
        if not record:
            record = AcceleratorAttendanceRecord(event_id=event.id, membership_id=membership.id)
            db.add(record)
        record.status = payload.status
        record.checkin_method = "manual"
        record.checked_in_at = now if payload.status == "present" else None
        record.marked_by_user_id = user.id
        record.comment = (payload.comment or "").strip() or None
        add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                  actor_user_id=user.id, action="attendance.marked", target_type="event", target_id=event.id,
                  details={"membership_id": membership.id, "status": payload.status})
    if event.stage_id:
        await db.flush()
        stage_state = await ProgramProgressService(db).complete_or_reconcile_stage(
            membership.id, event.stage_id
        )
        if stage_state["became_completed"]:
            add_audit(
                db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                actor_user_id=user.id, action="program_stage.completed",
                target_type="program_stage", target_id=event.stage_id,
                details={"membership_id": membership.id, "source": "auto"},
            )
    await db.commit()
    return {"event_id": event.id, "membership_id": membership.id, "status": payload.status}


@router.get("/memberships/{membership_id}/events")
async def list_resident_events(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await get_resident_membership(db, membership_id, user)
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_attendance_module(db, cohort)
    await complete_due_events(db, cohort.id)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        events = (await db.execute(select(AcceleratorEvent).where(
            AcceleratorEvent.cohort_id == cohort.id,
            AcceleratorEvent.status.in_(("published", "completed", "cancelled")),
        ).order_by(AcceleratorEvent.starts_at))).scalars().all()
        records = await effective_attendance_records(db, [membership], [event.id for event in events], cohorts={cohort.id:cohort})
        by_event = records.get(membership.id,{})
        return [event_dict(
            event,
            attendance=by_event.get(event.id),
            homework_links=await event_homework_links(db, event.id),
            timezone=cohort.timezone,
        ) for event in events]
    return await cached_snapshot(cohort.id, f"resident:list_resident_events:membership:{membership_id}:user:{user.id}", snapshot)


@router.post("/attendance/check-in/{code}")
async def check_in_to_event(
    code: str,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    event_id = token_event_id(code)
    candidate = await db.get(AcceleratorEvent, event_id)
    if not candidate:
        raise HTTPException(404, "Ссылка отметки недействительна")
    validate_checkin_token(code, candidate)
    event, cohort = await attendance_write_context(db, event_id)
    if event.status not in ("published", "completed"):
        raise HTTPException(404, "Ссылка отметки недействительна")
    validate_checkin_token(code, event)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=403, detail="Вы не зачислены в этот поток")
    now = datetime.utcnow()
    opens_at = event.starts_at - timedelta(minutes=event.checkin_opens_minutes)
    closes_at = event.ends_at + timedelta(minutes=event.checkin_closes_minutes)
    if now < opens_at:
        raise HTTPException(status_code=409, detail="Отметка посещения ещё не открыта")
    if now > closes_at:
        raise HTTPException(status_code=409, detail="Время отметки посещения завершилось")
    if cohort.attendance_scope == "team":
        members = await team_attendance_members(db, cohort, membership, event_id=event.id)
        records = await record_team_attendance(
            db, cohort=cohort, event=event, members=members, actor=user,
            status="present", method="qr",
        )
        await db.commit()
        return {"event": event_dict(event, attendance=records[membership.id], timezone=cohort.timezone), "checked_in": True}
    record = (await db.execute(select(AcceleratorAttendanceRecord).where(
        AcceleratorAttendanceRecord.event_id == event.id,
        AcceleratorAttendanceRecord.membership_id == membership.id,
    ))).scalar_one_or_none()
    if record and record.checkin_method == "manual":
        if record.status != "present":
            raise HTTPException(409, "Посещаемость уже отмечена преподавателем. Для изменения обратитесь к преподавателю.")
        return {"event": event_dict(event, attendance=record, timezone=cohort.timezone), "checked_in": True}
    changed = record is None
    if not record:
        record = AcceleratorAttendanceRecord(
            event_id=event.id, membership_id=membership.id, status="present",
            checkin_method="qr", checked_in_at=now,
        )
        db.add(record)
    if changed:
        add_audit(
            db,
            accelerator_id=cohort.accelerator_id,
            cohort_id=cohort.id,
            actor_user_id=user.id,
            action="attendance.checked_in",
            target_type="event",
            target_id=event.id,
            details={"membership_id": membership.id, "method": "qr"},
        )
        if event.stage_id:
            await db.flush()
            stage_state = await ProgramProgressService(db).complete_or_reconcile_stage(
                membership.id, event.stage_id
            )
            if stage_state["became_completed"]:
                add_audit(
                    db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                    actor_user_id=user.id, action="program_stage.completed",
                    target_type="program_stage", target_id=event.stage_id,
                    details={"membership_id": membership.id, "source": "auto"},
                )
        await db.commit()
    return {"event": event_dict(event, attendance=record, timezone=cohort.timezone), "checked_in": True}


@router.post("/cohorts/{cohort_id}/applications")
async def submit_application(
    cohort_id: int,
    payload: ApplicationCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    if cohort.status != "accepting":
        raise HTTPException(status_code=409, detail="Приём заявок в этот поток закрыт")
    validate_application_form(
        cohort.application_form_schema or {}, payload.form_payload, payload.application_type
    )
    if payload.project_id:
        from models import Project
        project = (await db.execute(select(Project.id).where(
            Project.id == payload.project_id, Project.user_id == user.id
        ))).scalar_one_or_none()
        if project is None:
            raise HTTPException(status_code=404, detail="Проект не найден")
    if not user.email:
        raise HTTPException(status_code=422, detail="Для подачи новой заявки добавьте почту в профиле")
    existing = (await db.execute(select(AcceleratorApplication).where(
        AcceleratorApplication.cohort_id == cohort.id,
        or_(
            AcceleratorApplication.user_id == user.id,
            func.lower(AcceleratorApplication.applicant_email) == user.email.lower(),
        ),
    ))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Вы уже подали заявку в этот поток")
    application = AcceleratorApplication(
        cohort_id=cohort.id,
        user_id=user.id,
        project_id=payload.project_id,
        applicant_name=user.name,
        applicant_email=user.email.lower(),
        application_type=payload.application_type,
        status="draft",
        form_payload=payload.form_payload,
        form_version=cohort.application_form_version,
        form_schema_snapshot=cohort.application_form_schema or {},
        privacy_consent_at=datetime.utcnow(),
        program_rules_consent_at=datetime.utcnow(),
    )
    db.add(application)
    await db.flush()
    record_application_event(
        db,
        application=application,
        to_status="submitted",
        actor_user_id=user.id,
        comment="Заявка отправлена кандидатом",
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="application.submitted",
        target_type="application",
        target_id=application.id,
    )
    await db.commit()
    await db.refresh(application)
    return application_dict(application)


@router.get("/public/cohorts/{cohort_id}/application-form")
async def get_public_application_form(
    cohort_id: int,
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    if cohort.status != "accepting":
        raise HTTPException(status_code=404, detail="Приём заявок закрыт")
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    return {
        "accelerator": accelerator_dict(accelerator),
        "cohort": cohort_dict(cohort),
        "form_schema": cohort.application_form_schema or {},
        "published_version": cohort.application_form_version,
    }


@router.post("/public/cohorts/{cohort_id}/application-files")
async def upload_public_application_file(
    cohort_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    if cohort.status != "accepting":
        raise HTTPException(status_code=409, detail="Приём заявок в этот поток закрыт")
    row = await save_accelerator_file(
        db, cohort=cohort, upload=file, purpose="application", uploader_user_id=None
    )
    return accelerator_file_dict(row)


@router.post("/cohorts/{cohort_id}/homework-files")
async def upload_homework_file(
    cohort_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=403, detail="Файлы заданий доступны зачисленным резидентам")
    await require_homework_module(db, cohort)
    row = await save_accelerator_file(
        db, cohort=cohort, upload=file, purpose="homework", uploader_user_id=user.id
    )
    return accelerator_file_dict(row)


@router.post("/cohorts/{cohort_id}/event-files")
async def upload_event_file(
    cohort_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_attendance_module(db, cohort)
    row = await save_accelerator_file(
        db, cohort=cohort, upload=file, purpose="event", uploader_user_id=user.id
    )
    return accelerator_file_dict(row)


@router.post("/cohorts/{cohort_id}/program-files")
async def upload_program_file(
    cohort_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    row = await save_accelerator_file(
        db,
        cohort=cohort,
        upload=file,
        purpose="program_draft",
        uploader_user_id=user.id,
    )
    return accelerator_file_dict(row)


@router.get("/files/{token}")
async def download_accelerator_file(
    token: str,
    inline: bool = Query(default=False),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = (await db.execute(select(AcceleratorFile).where(
        AcceleratorFile.token == token
    ))).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Файл не найден")
    cohort = await get_cohort_or_404(db, row.cohort_id)
    allowed = bool(
        user.is_admin
        or await is_accelerator_organizer(db, user.id, cohort.accelerator_id)
    )
    if not allowed and row.purpose in {"attendance_correction", "attendance_correction_draft"}:
        allowed = row.uploader_user_id == user.id
    if not allowed and row.purpose == "application" and row.application_id:
        application = await db.get(AcceleratorApplication, row.application_id)
        allowed = bool(application and application.user_id == user.id)
    if not allowed and row.purpose == "homework":
        if row.submission_id:
            submission = await db.get(
                AcceleratorHomeworkSubmission, row.submission_id
            )
            if submission:
                versions = await readable_attempts(db, submission, user)
                allowed = any(f"/api/accelerators/files/{token}" in (a.attachments or []) for a in versions)
                if not allowed:
                    try:
                        await homework_review_access(
                            db,
                            user=user,
                            cohort=cohort,
                            submission=submission,
                        )
                        allowed = True
                    except HTTPException:
                        allowed = False
        else:
            allowed = row.uploader_user_id == user.id
    if not allowed and row.purpose in {"event", "program"}:
        allowed = (await db.execute(select(AcceleratorMembership.id).where(
            AcceleratorMembership.cohort_id == cohort.id,
            AcceleratorMembership.user_id == user.id,
            AcceleratorMembership.status.in_(("enrolled", "completed")),
        ).limit(1))).scalar_one_or_none() is not None
    if not allowed:
        raise HTTPException(status_code=404, detail="Файл не найден")
    path = ACCELERATOR_UPLOAD_DIR / row.stored_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден в хранилище")
    response_headers = {"Content-Disposition": "inline"} if inline and row.mime_type.startswith("image/") else None
    return FileResponse(
        path,
        media_type=row.mime_type,
        filename=row.original_name,
        headers=response_headers,
    )


@router.post("/public/cohorts/{cohort_id}/applications")
async def submit_public_application(
    cohort_id: int,
    payload: PublicApplicationCreate,
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    if cohort.status != "accepting":
        raise HTTPException(status_code=409, detail="Приём заявок в этот поток закрыт")
    validate_application_form(
        cohort.application_form_schema or {}, payload.form_payload, payload.application_type
    )
    email = str(payload.applicant_email).strip().lower()
    existing = (await db.execute(select(AcceleratorApplication.id).where(
        AcceleratorApplication.cohort_id == cohort.id,
        func.lower(AcceleratorApplication.applicant_email) == email,
    ))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Заявка с этим email уже подана")
    user = (await db.execute(select(User).where(
        func.lower(User.email) == email, User.deleted_at.is_(None)
    ))).scalar_one_or_none()
    now = datetime.utcnow()
    application = AcceleratorApplication(
        cohort_id=cohort.id,
        user_id=user.id if user else None,
        applicant_name=payload.applicant_name.strip(),
        applicant_email=email,
        application_type=payload.application_type,
        status="draft",
        form_payload={
            **payload.form_payload,
            "telegram": payload.telegram,
            "competencies": payload.competencies,
        },
        form_version=cohort.application_form_version,
        form_schema_snapshot=cohort.application_form_schema or {},
        privacy_consent_at=now,
        program_rules_consent_at=now,
    )
    db.add(application)
    await db.flush()
    await claim_accelerator_files(
        db,
        cohort_id=cohort.id,
        tokens=accelerator_file_tokens(payload.form_payload),
        purpose="application",
        application_id=application.id,
    )
    record_application_event(
        db,
        application=application,
        to_status="submitted",
        actor_user_id=user.id if user else None,
        comment="Публичная заявка отправлена",
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id if user else None,
        action="application.submitted_public",
        target_type="application",
        target_id=application.id,
        details={"applicant_email": email},
    )
    await db.commit()
    await db.refresh(application)
    return {"id": application.id, "status": application.status, "submitted_at": application.submitted_at}


@router.get("/cohorts/{cohort_id}/applications")
async def list_applications(
    cohort_id: int,
    status: str | None = Query(default=None),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        query = (
            select(
                AcceleratorApplication,
                AcceleratorMembership.id,
                AcceleratorMembership.status,
                Project.name,
            )
            .outerjoin(
                AcceleratorMembership,
                AcceleratorMembership.application_id == AcceleratorApplication.id,
            )
            .outerjoin(Project, Project.id == AcceleratorApplication.project_id)
            .where(AcceleratorApplication.cohort_id == cohort.id)
        )
        if status:
            query = query.where(AcceleratorApplication.status == status)
        rows = (await db.execute(query.order_by(AcceleratorApplication.submitted_at.desc()))).all()
        membership_ids = [membership_id for _, membership_id, _, _ in rows if membership_id]
        tracker_rows = (await db.execute(
            select(AcceleratorTrackerAssignment.membership_id, User.name)
            .join(User, User.id == AcceleratorTrackerAssignment.tracker_user_id)
            .where(AcceleratorTrackerAssignment.membership_id.in_(membership_ids))
            .order_by(User.name)
        )).all() if membership_ids else []
        team_tracker_rows = (await db.execute(
            select(AcceleratorTeamMember.membership_id, User.name)
            .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamMember.team_id)
            .join(
                AcceleratorTeamTrackerAssignment,
                AcceleratorTeamTrackerAssignment.team_id == AcceleratorTeam.id,
            )
            .join(User, User.id == AcceleratorTeamTrackerAssignment.tracker_user_id)
            .where(
                AcceleratorTeamMember.membership_id.in_(membership_ids),
                AcceleratorTeamMember.status == "active",
                AcceleratorTeam.status == "active",
            )
            .order_by(User.name)
        )).all() if membership_ids else []
        tracker_rows = list(tracker_rows) + list(team_tracker_rows)
        tracker_names: dict[int, list[str]] = {}
        for membership_id, tracker_name in tracker_rows:
            tracker_names.setdefault(membership_id, []).append(tracker_name)
        return [{
            **application_dict(application),
            "membership_id": membership_id,
            "membership_status": membership_status,
            "project_name": project_name or (application.form_payload or {}).get("project_name"),
            "tracker_names": tracker_names.get(membership_id, []),
        } for application, membership_id, membership_status, project_name in rows]
    return await cached_json(cohort.id, f"applications:{status}:user:{user.id}", snapshot)


@router.post("/applications/{application_id}/accept")
async def accept_application(
    application_id: int,
    payload: ApplicationReview,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    application = (await db.execute(
        select(AcceleratorApplication).where(AcceleratorApplication.id == application_id).with_for_update()
    )).scalar_one_or_none()
    if not application:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    cohort = await get_cohort_or_404(db, application.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    try:
        result = await approve_application(
            db,
            application=application,
            cohort=cohort,
            accelerator=accelerator,
            actor_user_id=user.id,
            comment=payload.comment,
        )
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Пользователь уже состоит в потоке") from exc
    membership = result["membership"]
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="application.accepted",
        target_type="application",
        target_id=application.id,
        details={
            "membership_id": membership.id,
            "project_id": result["project"].id if result["project"] else None,
            "created_user": result["created_user"],
        },
    )
    await db.commit()
    if result["notification"]:
        background_tasks.add_task(process_notification_event, result["notification"].id)
    return {
        "application": application_dict(application),
        "membership_id": membership.id,
        "membership_status": membership.status,
        "project_id": result["project"].id if result["project"] else None,
        "user_id": result["user"].id,
        "created_user": result["created_user"],
    }


@router.post("/applications/{application_id}/resend-invitation")
async def resend_application_invitation(
    application_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    application = await db.get(AcceleratorApplication, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    cohort = await get_cohort_or_404(db, application.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.application_id == application.id
    ))).scalar_one_or_none()
    if application.status != "approved" or not membership or membership.status != "accepted":
        raise HTTPException(status_code=409, detail="Повторное приглашение доступно только до подтверждения участия")
    resident = await db.get(User, membership.user_id)
    if not resident or not resident.email:
        raise HTTPException(status_code=409, detail="У участника нет доступного email")
    recent_reminder = (await db.execute(select(AcceleratorNotificationOutbox.id).where(
        AcceleratorNotificationOutbox.event_type == "application_invitation_resent",
        AcceleratorNotificationOutbox.idempotency_key.like(
            f"application-invitation-resent:{application.id}:%"
        ),
        AcceleratorNotificationOutbox.created_at >= datetime.utcnow() - timedelta(minutes=1),
    ).limit(1))).scalar_one_or_none()
    if recent_reminder is not None:
        raise HTTPException(status_code=429, detail="Приглашение уже отправлено. Повторите через минуту")
    frontend_url = os.getenv("FRONTEND_URL", "https://pitchy.pro").rstrip("/")
    if resident.password_hash:
        action_url = f"{frontend_url}/login?next=/accelerator"
        instruction = "Войдите в аккаунт и подтвердите начало участия"
        invitation_version = datetime.utcnow().isoformat()
    else:
        invitation, raw_token = await create_application_invitation(db, application, resident)
        action_url = f"{frontend_url}/accelerator-invite?token={raw_token}"
        instruction = "Установите пароль, затем подтвердите начало участия"
        invitation_version = invitation.expires_at.isoformat()
    subject, body = accelerator_invitation_reminder(
        resident.name,
        accelerator.name,
        cohort.name,
        instruction,
        action_url,
    )
    notification = await enqueue_notification(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        recipient_email=resident.email, recipient_user_id=resident.id,
        event_type="application_invitation_resent",
        subject=subject,
        body=body,
        idempotency_key=f"application-invitation-resent:{application.id}:{invitation_version}",
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="application.invitation_resent",
        target_type="application",
        target_id=application.id,
        details={"membership_id": membership.id},
    )
    await db.commit()
    background_tasks.add_task(process_notification_event, notification.id)
    return {"application_id": application.id, "membership_id": membership.id, "sent": True}


@router.patch("/applications/{application_id}/status")
async def update_application_status(
    application_id: int,
    payload: ApplicationStatusUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    application = (await db.execute(
        select(AcceleratorApplication).where(AcceleratorApplication.id == application_id).with_for_update()
    )).scalar_one_or_none()
    if not application:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    cohort = await get_cohort_or_404(db, application.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    previous = application.status
    transition_application(
        db,
        application=application,
        to_status=payload.status,
        actor_user_id=user.id,
        comment=payload.comment,
    )
    application.reviewed_by_user_id = user.id
    application.review_comment = payload.comment
    application.reviewed_at = datetime.utcnow()
    notification = None
    revision_token = None
    if payload.status == "needs_info":
        revision_token = secrets.token_urlsafe(32)
        application.revision_token_hash = hashlib.sha256(revision_token.encode("utf-8")).hexdigest()
        application.revision_requested_at = datetime.utcnow()
        application.revision_expires_at = datetime.utcnow() + timedelta(days=14)
    elif previous == "needs_info":
        application.revision_token_hash = None
        application.revision_requested_at = None
        application.revision_expires_at = None
    if payload.status in ("needs_info", "rejected") and application.applicant_email:
        accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
        subject = (
            f"Нужны уточнения по заявке в «{accelerator.name}»"
            if payload.status == "needs_info"
            else f"Решение по заявке в «{accelerator.name}»"
        )
        revision_link = (
            f"\n\nИсправить заявку: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerators/application-revision/{revision_token}"
            if revision_token else ""
        )
        body = (
            f"Здравствуйте, {application.applicant_name or ''}!\n\n"
            + ("Организатору нужны дополнительные сведения по вашей заявке.\n" if payload.status == "needs_info" else "К сожалению, заявка не прошла отбор.\n")
            + (f"\nКомментарий: {payload.comment}" if payload.comment else "")
            + revision_link
        )
        notification = await enqueue_notification(
            db,
            accelerator_id=accelerator.id,
            cohort_id=cohort.id,
            recipient_email=application.applicant_email,
            event_type=f"application_{payload.status}",
            subject=subject,
            body=body,
            idempotency_key=f"application-{payload.status}:{application.id}:{application.updated_at.isoformat()}",
        )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="application.status_changed",
        target_type="application",
        target_id=application.id,
        details={"from": previous, "to": payload.status, "comment": payload.comment},
    )
    await db.commit()
    if notification:
        background_tasks.add_task(process_notification_event, notification.id)
    return application_dict(application)


@router.post("/applications/{application_id}/enroll")
async def enroll_application(
    application_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    application = await db.get(AcceleratorApplication, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    cohort = await get_cohort_or_404(db, application.cohort_id)
    if cohort.status in {"completed", "archived"}:
        raise HTTPException(status_code=409, detail="Поток уже завершён")
    membership = (await db.execute(
        select(AcceleratorMembership)
        .where(AcceleratorMembership.application_id == application.id)
        .with_for_update()
    )).scalar_one_or_none()
    if not membership or membership.user_id != user.id or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Принятое участие не найдено")
    if application.status != "approved" or membership.status != "accepted":
        raise HTTPException(status_code=409, detail="Участие уже подтверждено или больше недоступно")
    membership.status = "enrolled"
    membership.enrolled_at = datetime.utcnow()
    membership.status_reason = "Участник подтвердил участие"
    membership.status_changed_by_user_id = user.id
    if cohort.default_quota_config:
        await assign_quota_override(
            db,
            membership=membership,
            source="cohort",
            limits=cohort.default_quota_config,
            created_by_user_id=cohort.default_quota_updated_by_user_id or cohort.created_by_user_id,
            starts_at=membership.enrolled_at,
            ends_at=cohort.ends_at,
            reason="Шаблон лимитов потока после подтверждения участия",
        )
    db.add(AcceleratorMembershipEvent(
        membership_id=membership.id,
        from_status="accepted",
        to_status="enrolled",
        actor_user_id=user.id,
        reason=membership.status_reason,
    ))
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=user.id,
        action="resident.enrolled",
        target_type="membership",
        target_id=membership.id,
        details={"source": "resident_confirmation"},
    )
    await db.commit()
    return {"membership_id": membership.id, "status": membership.status, "enrolled_at": membership.enrolled_at}


@router.post("/applications/{application_id}/reject")
async def reject_application(
    application_id: int,
    payload: ApplicationReview,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    return await update_application_status(
        application_id,
        ApplicationStatusUpdate(status="rejected", comment=payload.comment),
        background_tasks,
        user,
        db,
    )


@router.get("/applications/{application_id}/events")
async def list_application_events(
    application_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    application = await db.get(AcceleratorApplication, application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    cohort = await get_cohort_or_404(db, application.cohort_id)
    await require_cohort_manager(db, user, cohort)
    rows = (await db.execute(
        select(AcceleratorApplicationEvent)
        .where(AcceleratorApplicationEvent.application_id == application.id)
        .order_by(AcceleratorApplicationEvent.created_at)
    )).scalars().all()
    return [{
        "id": row.id,
        "from_status": row.from_status,
        "to_status": row.to_status,
        "actor_user_id": row.actor_user_id,
        "comment": row.comment,
        "created_at": row.created_at,
    } for row in rows]


async def application_by_revision_token(db: AsyncSession, token: str) -> AcceleratorApplication:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    application = (await db.execute(select(AcceleratorApplication).where(
        AcceleratorApplication.revision_token_hash == token_hash
    ))).scalar_one_or_none()
    if (
        not application
        or application.status != "needs_info"
        or not application.revision_expires_at
        or application.revision_expires_at < datetime.utcnow()
    ):
        raise HTTPException(status_code=404, detail="Ссылка на доработку недействительна или устарела")
    return application


@router.get("/public/application-revisions/{token}")
async def get_application_revision(
    token: str,
    db: AsyncSession = Depends(get_async_db),
):
    application = await application_by_revision_token(db, token)
    cohort = await get_cohort_or_404(db, application.cohort_id)
    accelerator = await get_accelerator_or_404(db, cohort.accelerator_id)
    return {
        "application_id": application.id,
        "applicant_name": application.applicant_name,
        "applicant_email": application.applicant_email,
        "application_type": application.application_type,
        "form_payload": application.form_payload or {},
        "review_comment": application.review_comment,
        "revision_expires_at": application.revision_expires_at,
        "form_schema": application.form_schema_snapshot or cohort.application_form_schema or {},
        "form_version": application.form_version,
        "cohort": {"id": cohort.id, "name": cohort.name},
        "accelerator": {"id": accelerator.id, "name": accelerator.name},
    }


@router.post("/public/application-revisions/{token}")
async def submit_application_revision(
    token: str,
    payload: ApplicationRevisionUpdate,
    db: AsyncSession = Depends(get_async_db),
):
    application = await application_by_revision_token(db, token)
    cohort = await get_cohort_or_404(db, application.cohort_id)
    require_mutable_cohort(cohort)
    validate_application_form(
        application.form_schema_snapshot or cohort.application_form_schema or {},
        payload.form_payload,
        application.application_type,
    )
    previous = application.status
    application.form_payload = payload.form_payload
    await claim_accelerator_files(
        db,
        cohort_id=cohort.id,
        tokens=accelerator_file_tokens(payload.form_payload),
        purpose="application",
        application_id=application.id,
    )
    application.revision_token_hash = None
    application.revision_requested_at = None
    application.revision_expires_at = None
    application.reviewed_by_user_id = None
    application.reviewed_at = None
    record_application_event(
        db, application=application, to_status="under_review",
        actor_user_id=application.user_id, comment="Кандидат отправил исправленную заявку",
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=application.user_id, action="application.revised",
        target_type="application", target_id=application.id,
        details={"from": previous, "to": "under_review"},
    )
    await db.commit()
    return {"id": application.id, "status": application.status, "updated_at": application.updated_at}


@router.post("/public/invitations/{token}/accept")
async def accept_accelerator_invitation(
    token: str,
    payload: InvitationAccept,
    db: AsyncSession = Depends(get_async_db),
):
    user = await accept_invitation(db, token, payload.password)
    await db.commit()
    return {"status": "accepted", "email": user.email}


@router.get("/cohorts/{cohort_id}/residents")
async def list_residents(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        query = (
            select(AcceleratorMembership, User)
            .join(User, User.id == AcceleratorMembership.user_id)
            .where(AcceleratorMembership.cohort_id == cohort.id, AcceleratorMembership.role == "resident")
            .order_by(AcceleratorMembership.created_at.desc())
        )
        if access_role == "tracker":
            assigned_ids = await tracker_membership_ids(db, user.id, cohort.id)
            query = query.where(AcceleratorMembership.id.in_(assigned_ids))
        rows = (await db.execute(query)).all()
        trackers_by_membership = await membership_trackers_batch(db, [membership.id for membership, _ in rows])
        result = []
        for membership, resident in rows:
            result.append({
                "membership_id": membership.id,
                "user_id": resident.id,
                "name": resident.name,
                "email": resident.email,
                "status": membership.status,
                "status_reason": membership.status_reason,
                "accepted_at": membership.accepted_at,
                "enrolled_at": membership.enrolled_at,
                "suspended_at": membership.suspended_at,
                "ended_at": membership.ended_at,
                "trackers": trackers_by_membership.get(membership.id, []),
            })
        return result
    return await cached_json(cohort.id, f"list_residents:user:{user.id}", snapshot)


@router.patch("/memberships/{membership_id}/status")
async def update_membership_status(
    membership_id: int,
    payload: MembershipStatusUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = (await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id == membership_id
    ).with_for_update())).scalar_one_or_none()
    if not membership:
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    previous = membership.status
    if payload.status == previous:
        return {"membership_id": membership.id, "status": membership.status}
    if payload.status not in MEMBERSHIP_STATUS_TRANSITIONS.get(previous, set()):
        raise HTTPException(
            status_code=409,
            detail=f"Нельзя перевести резидента из статуса «{previous}» в «{payload.status}»",
        )
    now = datetime.utcnow()
    membership.status = payload.status
    membership.status_reason = payload.reason.strip()
    membership.status_changed_by_user_id = user.id
    if payload.status == "enrolled":
        membership.enrolled_at = membership.enrolled_at or now
        membership.suspended_at = None
        membership.ended_at = None
        if previous == "accepted" and cohort.default_quota_config:
            await assign_quota_override(
                db,
                membership=membership,
                source="cohort",
                limits=cohort.default_quota_config,
                created_by_user_id=(
                    cohort.default_quota_updated_by_user_id or cohort.created_by_user_id
                ),
                starts_at=membership.enrolled_at,
                ends_at=cohort.ends_at,
                reason="Шаблон лимитов потока при зачислении",
            )
    elif payload.status == "suspended":
        membership.suspended_at = now
        membership.ended_at = None
    elif payload.status in ("completed", "withdrawn"):
        membership.ended_at = now
        membership.suspended_at = None
    await handle_membership_lifecycle_transition(
        db,
        membership=membership,
        to_status=payload.status,
        actor_user_id=user.id,
        reason=membership.status_reason,
    )
    db.add(AcceleratorMembershipEvent(
        membership_id=membership.id,
        from_status=previous,
        to_status=payload.status,
        actor_user_id=user.id,
        reason=membership.status_reason,
    ))
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="resident.status_changed", target_type="membership",
        target_id=membership.id,
        details={"from": previous, "to": payload.status, "reason": membership.status_reason},
    )
    await db.commit()
    return {
        "membership_id": membership.id,
        "status": membership.status,
        "status_reason": membership.status_reason,
        "suspended_at": membership.suspended_at,
        "ended_at": membership.ended_at,
    }


@router.get("/memberships/{membership_id}/lifecycle-events")
async def list_membership_events(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership:
        raise HTTPException(status_code=404, detail="Резидент не найден")
    if user.id != membership.user_id:
        await require_tracker_membership_access(db, user, membership)
    rows = (await db.execute(select(AcceleratorMembershipEvent).where(
        AcceleratorMembershipEvent.membership_id == membership.id
    ).order_by(AcceleratorMembershipEvent.created_at))).scalars().all()
    return [{
        "id": row.id,
        "from_status": row.from_status,
        "to_status": row.to_status,
        "actor_user_id": row.actor_user_id,
        "reason": row.reason,
        "created_at": row.created_at,
    } for row in rows]


@router.get("/cohorts/{cohort_id}/report")
async def cohort_resident_report(
    cohort_id: int,
    format: str = Query(default="json", pattern="^(json|csv)$"),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_reader(db, user, cohort)
    if format != "json":
        return await _cohort_resident_report(cohort_id, format, user, db)
    from accelerator_dashboard_cache import cached_json
    return await cached_json(cohort.id, f"report:user:{user.id}",
                             lambda: _cohort_resident_report(cohort_id, format, user, db))


async def _cohort_resident_report(
    cohort_id: int, format: str, user: User, db: AsyncSession, *, progress_context: dict | None = None,
):
    cohort = await get_cohort_or_404(db, cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    membership_query = (
        select(AcceleratorMembership, User)
        .join(User, User.id == AcceleratorMembership.user_id)
        .where(
            AcceleratorMembership.cohort_id == cohort.id,
            AcceleratorMembership.role == "resident",
        )
        .order_by(User.name, User.email)
    )
    if access_role == "tracker":
        membership_query = membership_query.where(
            AcceleratorMembership.id.in_(await tracker_membership_ids(db, user.id, cohort.id))
        )
    membership_rows = (await db.execute(membership_query)).all()
    membership_ids = [membership.id for membership, _ in membership_rows]
    from accelerator_participant_service import PRIVATE_FIELDS
    can_read_profile = access_role in ("global_admin", "organizer")
    profile_map = {}
    if can_read_profile and membership_ids:
        profiles = dict((await db.execute(select(
            AcceleratorParticipantProfile.membership_id, AcceleratorParticipantProfile.profile
        ).where(AcceleratorParticipantProfile.membership_id.in_(membership_ids)))).all())
        application_ids = {membership.application_id for membership, _ in membership_rows if membership.application_id}
        applications = dict((await db.execute(select(
            AcceleratorApplication.id, AcceleratorApplication.form_payload
        ).where(AcceleratorApplication.id.in_(application_ids)))).all()) if application_ids else {}
        for membership, _ in membership_rows:
            profile = participant_profile_with_institute(
                profiles.get(membership.id) or {}, applications.get(membership.application_id)
            )
            profile_map[membership.id] = {key: value for key, value in profile.items() if key in PRIVATE_FIELDS or key == "tags"}

    stages = list((await db.execute(select(AcceleratorProgramStage).where(
        AcceleratorProgramStage.cohort_id == cohort.id,
        AcceleratorProgramStage.status == "published",
    ))).scalars().all())
    stage_ids = [stage.id for stage in stages]
    stage_progress = set((await db.execute(select(
        AcceleratorProgramStageProgress.membership_id,
        AcceleratorProgramStageProgress.stage_id,
    ).where(
        AcceleratorProgramStageProgress.membership_id.in_(membership_ids),
        AcceleratorProgramStageProgress.stage_id.in_(stage_ids),
    ))).all()) if membership_ids and stage_ids else set()

    required_material_rows = (await db.execute(select(
        AcceleratorProgramMaterial.id,
        AcceleratorProgramMaterial.stage_id,
    ).where(
        AcceleratorProgramMaterial.stage_id.in_(stage_ids),
        AcceleratorProgramMaterial.required.is_(True),
    ))).all() if stage_ids else []
    required_materials_by_stage: dict[int, set[int]] = {}
    for material_id, stage_id in required_material_rows:
        required_materials_by_stage.setdefault(stage_id, set()).add(material_id)
    required_material_ids = [material_id for material_id, _ in required_material_rows]
    completed_materials = set((await db.execute(select(
        AcceleratorProgramMaterialProgress.membership_id,
        AcceleratorProgramMaterialProgress.material_id,
    ).where(
        AcceleratorProgramMaterialProgress.membership_id.in_(membership_ids),
        AcceleratorProgramMaterialProgress.material_id.in_(required_material_ids),
    ))).all()) if membership_ids and required_material_ids else set()

    program_config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    artifacts_enabled = bool(
        program_config and (program_config.modules or {}).get("pitchy_artifacts")
    )
    required_actions_by_stage: dict[int, set[int]] = {}
    completed_actions: set[tuple[int, int]] = set()
    if artifacts_enabled and stage_ids:
        required_action_rows = (await db.execute(select(
            AcceleratorProgramAction.id,
            AcceleratorProgramAction.stage_id,
        ).where(
            AcceleratorProgramAction.stage_id.in_(stage_ids),
            AcceleratorProgramAction.required.is_(True),
        ))).all()
        for action_id, stage_id in required_action_rows:
            required_actions_by_stage.setdefault(stage_id, set()).add(action_id)
        required_action_ids = [action_id for action_id, _ in required_action_rows]
        completed_actions = set((await db.execute(select(
            AcceleratorArtifact.membership_id,
            AcceleratorArtifact.action_id,
        ).where(
            AcceleratorArtifact.membership_id.in_(membership_ids),
            AcceleratorArtifact.action_id.in_(required_action_ids),
            AcceleratorArtifact.status == "ready",
        ))).all()) if membership_ids and required_action_ids else set()

    assignments = list((await db.execute(select(AcceleratorHomeworkAssignment).where(
        AcceleratorHomeworkAssignment.cohort_id == cohort.id,
        AcceleratorHomeworkAssignment.status == "published",
    ))).scalars().all())
    assignment_ids = [row.id for row in assignments]
    targets = set((await db.execute(select(
        AcceleratorHomeworkTarget.assignment_id,
        AcceleratorHomeworkTarget.membership_id,
    ).where(AcceleratorHomeworkTarget.assignment_id.in_(assignment_ids)))).all()) if assignment_ids else set()
    submissions = await participant_results(db, membership_ids, assignment_ids)


    event_ids = list((await db.execute(select(AcceleratorEvent.id).where(
        AcceleratorEvent.cohort_id == cohort.id,
        AcceleratorEvent.status.in_(("published", "completed")),
    ))).scalars().all())
    attendance_stats = await attendance_summaries(db, [membership for membership, _ in membership_rows])
    attendance = {
        (row.event_id, row.membership_id): row
        for row in (await db.execute(select(AcceleratorAttendanceRecord).where(
            AcceleratorAttendanceRecord.event_id.in_(event_ids),
            AcceleratorAttendanceRecord.membership_id.in_(membership_ids),
        ))).scalars().all()
    } if event_ids and membership_ids else {}

    tracker_rows = (await db.execute(
        select(AcceleratorTrackerAssignment.membership_id, User.id, User.name)
        .join(User, User.id == AcceleratorTrackerAssignment.tracker_user_id)
        .where(AcceleratorTrackerAssignment.membership_id.in_(membership_ids))
    )).all() if membership_ids else []
    roster = active_team_roster()
    team_rows = (await db.execute(
        select(roster.c.membership_id, AcceleratorTeam.id, AcceleratorTeam.name, User.id, User.name)
        .join(AcceleratorTeam, AcceleratorTeam.id == roster.c.team_id)
        .outerjoin(AcceleratorTeamTrackerAssignment, AcceleratorTeamTrackerAssignment.team_id == AcceleratorTeam.id)
        .outerjoin(User, User.id == AcceleratorTeamTrackerAssignment.tracker_user_id)
        .where(
            roster.c.membership_id.in_(membership_ids),
            AcceleratorTeam.cohort_id == cohort.id,
            AcceleratorTeam.status == "active",
        )
        .order_by(AcceleratorTeam.name, AcceleratorTeam.id)
    )).all() if membership_ids else []
    teams_by_membership: dict[int, list[dict]] = {}
    tracker_rows = list(tracker_rows)
    for member_id, team_id, team_name, tracker_id, tracker_name in team_rows:
        teams_by_membership.setdefault(member_id, []).append({"id": team_id, "name": team_name})
        if tracker_id is not None:
            tracker_rows.append((member_id, tracker_id, tracker_name))
    trackers_by_membership: dict[int, list[dict]] = {}
    for assigned_membership_id, tracker_id, tracker_name in dict.fromkeys(tracker_rows):
        trackers_by_membership.setdefault(assigned_membership_id, []).append({
            "user_id": tracker_id, "name": tracker_name,
        })

    now = datetime.utcnow()
    members = [member for member, _ in membership_rows]
    program_by_member = await ProgramProgressService(db).get_memberships_progress(members)
    if progress_context is not None:
        progress_context.update(program_by_member)
    quota_by_member = await accelerator_membership_quotas_batch(db, membership_ids)
    risk_facts = await load_tracking_facts(db, members, now=now)
    open_tasks_by_member = dict((await db.execute(select(
        AcceleratorTrackingTask.membership_id, func.count(),
    ).where(AcceleratorTrackingTask.membership_id.in_(membership_ids), AcceleratorTrackingTask.status == "open")
        .group_by(AcceleratorTrackingTask.membership_id))).all()) if membership_ids else {}
    from models import AcceleratorHomeworkException
    deadline_rows = (await db.execute(select(AcceleratorHomeworkException).where(
        AcceleratorHomeworkException.membership_id.in_(membership_ids),
        AcceleratorHomeworkException.assignment_id.in_(assignment_ids),
    ))).scalars().all() if membership_ids and assignment_ids else []
    deadlines = {(row.assignment_id, row.membership_id): row.due_at for row in deadline_rows}
    rows = []
    for membership, resident in membership_rows:
        applicable = [
            assignment for assignment in assignments
            if assignment.audience == "cohort" or (assignment.id, membership.id) in targets
        ]
        accepted_homework = 0
        waiting_homework = 0
        overdue_homework = 0
        activity_dates = [membership.updated_at, membership.enrolled_at, membership.accepted_at]
        for assignment in applicable:
            submission = submissions.get((assignment.id, membership.id))
            if submission:
                activity_dates.append(submission.submitted_at)
                if submission.status == "accepted":
                    accepted_homework += 1
                elif submission.status == "submitted":
                    waiting_homework += 1
            due_at = deadlines.get((assignment.id, membership.id)) or assignment.due_at
            if due_at and due_at < now and (
                not submission or submission.status == "needs_revision"
            ):
                overdue_homework += 1
        for event_id in event_ids:
            record = attendance.get((event_id, membership.id))
            if record:
                activity_dates.append(record.checked_in_at or record.updated_at)
        attendance_summary = attendance_stats[membership.id]
        program_progress = program_by_member[membership.id]
        quota = quota_by_member.get(membership.id, {})
        activity_dates = [value for value in activity_dates if value is not None]
        risk = tracking_risk_from_facts(membership, risk_facts[membership.id], now=now)
        open_tasks = open_tasks_by_member.get(membership.id, 0)
        rows.append({
            "membership_id": membership.id,
            "user_id": resident.id,
            "name": resident.name,
            "email": resident.email,
            "status": membership.status,
            **({"participant_profile": profile_map.get(membership.id, {})} if can_read_profile else {}),
            "status_reason": membership.status_reason,
            "trackers": trackers_by_membership.get(membership.id, []),
            "teams": teams_by_membership.get(membership.id, []),
            "program": {
                "enabled": (program_config.modules or {}).get("program_progress", True) if program_config else True,
                "completed": program_progress["completed"],
                "total": program_progress["total"],
                "percent": program_progress["percent"],
            },
            "homework": {
                "accepted": accepted_homework,
                "waiting_review": waiting_homework,
                "overdue": overdue_homework,
                "total": len(applicable),
            },
            "attendance": {key: attendance_summary[key] for key in ("present", "marked", "total", "percent")},
            "quota": quota,
            "last_activity_at": max(activity_dates) if activity_dates else None,
            "last_checkin_at": risk["last_checkin_at"],
            "risk": risk,
            "open_tasks": int(open_tasks or 0),
        })

    if format == "csv":
        status_labels = {
            "accepted": "Ждёт подтверждения",
            "enrolled": "Зачислен",
            "suspended": "Приостановлен",
            "completed": "Завершил программу",
            "withdrawn": "Выбыл",
        }
        csv_rows = [[
            "Резидент", "Email", "Статус", "Трекеры", "Программа выполнено",
            "Программа всего", "Программа, %", "Домашние задания зачтено",
            "На проверке", "Просрочено", "Посещено", "Всего событий",
            "Уровень риска", "Причины внимания", "Открытые задачи",
            "Последний чек-ин", "Последняя активность",
            "Команды",
            "Посещаемость, %",
        ]]
        for row in rows:
            csv_rows.append([
                row["name"], row["email"], status_labels.get(row["status"], row["status"]),
                ", ".join(tracker["name"] for tracker in row["trackers"]),
                row["program"]["completed"], row["program"]["total"],
                row["program"]["percent"], row["homework"]["accepted"],
                row["homework"]["waiting_review"],
                row["homework"]["overdue"], row["attendance"]["present"],
                row["attendance"]["total"],
                {"green": "В норме", "yellow": "Нужно внимание", "red": "Высокий риск"}.get(
                    row["risk"]["level"], row["risk"]["level"]
                ),
                "; ".join(row["risk"]["reasons"]),
                row["open_tasks"],
                csv_datetime(row["last_checkin_at"], cohort.timezone),
                csv_datetime(row["last_activity_at"], cohort.timezone),
                ", ".join(team["name"] for team in row["teams"]),
                row["attendance"]["percent"],
            ])
        hidden_columns = set()
        if program_config and not (program_config.modules or {}).get("program_progress", True):
            hidden_columns.update((4, 5, 6))
            if not (program_config.modules or {}).get("homework"):
                hidden_columns.update((7, 8, 9))
        csv_rows = [[value for index, value in enumerate(row) if index not in hidden_columns] for row in csv_rows]
        return Response(
            content=csv_content(csv_rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{csv_filename(f"cohort-{cohort.id}-report")}"'},
        )
    return {
        "cohort_id": cohort.id,
        "access_role": access_role,
        "modules": {**DEFAULT_MODULES, **((program_config.modules or {}) if program_config else {})},
        "summary": {
            "residents": len(rows),
            "enrolled": sum(row["status"] == "enrolled" for row in rows),
            "suspended": sum(row["status"] == "suspended" for row in rows),
            "completed": sum(row["status"] == "completed" for row in rows),
            "overdue_homework": sum(row["homework"]["overdue"] for row in rows),
        },
        "rows": rows,
    }


async def tracking_membership_context(
    db: AsyncSession, membership_id: int, user: User
) -> tuple[AcceleratorMembership, AcceleratorCohort, str]:
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_progress_tracking_module(db, cohort)
    if membership.user_id == user.id:
        return membership, cohort, "resident"
    return membership, cohort, await require_tracker_membership_access(db, user, membership)


def tracking_task_dict(task: AcceleratorTrackingTask) -> dict:
    return {
        "id": task.id,
        "membership_id": task.membership_id,
        "created_by_user_id": task.created_by_user_id,
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "due_at": task.due_at,
        "completed_at": task.completed_at,
        "completed_by_user_id": task.completed_by_user_id,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def tracking_risk_reason(
    code: str,
    severity: str,
    audience: str,
    *,
    actor: str = "system",
    value: int | None = None,
) -> dict:
    resident_texts = {
        "no_activity": f"У вас нет активности {value} дней",
        "tasks_overdue": f"У вас просрочено задач: {value}",
        "homework_overdue_many": f"У вас просрочено домашних заданий: {value}",
        "homework_overdue": "У вас просрочено домашнее задание",
        "low_attendance": f"Ваша посещаемость {value}%",
        "checkin_health_red": "Вы отметили критические сложности",
        "checkin_health_yellow": "Вы отметили сложности",
        "checkin_missing": "Вы ещё не заполнили чек-ин за текущую неделю",
        "first_checkin_missing": "Вы ещё не заполнили первый чек-ин",
        "tracker_not_assigned": "Трекер ещё не назначен; организатор уже видит это",
    }
    staff_texts = {
        "no_activity": f"Нет активности {value} дней",
        "tasks_overdue": f"Просрочено задач: {value}",
        "homework_overdue_many": f"Просрочено домашних заданий: {value}",
        "homework_overdue": "Просрочено домашнее задание",
        "low_attendance": f"Посещаемость {value}%",
        "checkin_health_red": "Резидент отметил критические сложности",
        "checkin_health_yellow": "Резидент отметил сложности",
        "checkin_missing": "Резидент ещё не заполнил чек-ин за текущую неделю",
        "first_checkin_missing": "Резидент ещё не заполнил первый чек-ин",
        "tracker_not_assigned": "Трекер ещё не назначен",
    }
    if code not in resident_texts:
        logger.warning("Missing accelerator risk translation for code=%s", code)
    available_texts = {
        "resident": resident_texts.get(code, "Требуется внимание"),
        "staff": staff_texts.get(code, "Требуется внимание"),
    }
    return {
        "code": code,
        "severity": severity,
        "actor": actor,
        "text": available_texts["resident" if audience == "resident" else "staff"],
        "available_texts": available_texts,
    }


async def membership_tracking_risk(
    db: AsyncSession,
    membership: AcceleratorMembership,
    *,
    audience: str = "staff",
) -> dict:
    now = datetime.utcnow()
    facts = (await load_tracking_facts(db, [membership], now=now))[membership.id]
    return tracking_risk_from_facts(membership, facts, now=now, audience=audience)


def tracking_risk_from_facts(
    membership: AcceleratorMembership, facts: dict, *, now: datetime, audience: str = "staff",
) -> dict:
    latest_checkin = facts["latest_checkin"]
    overdue_homework = facts["overdue_homework"]
    overdue_tasks = facts["overdue_tasks"]
    attendance_total = facts["attendance_total"]
    present_count = facts["present_count"]
    last_activity_at = facts["last_activity_at"]
    inactive_days = (now - last_activity_at).days if last_activity_at else 999
    attendance_percent = round(present_count * 100 / attendance_total, 1) if attendance_total else 100

    red_reasons: list[dict] = []
    yellow_reasons: list[dict] = []
    if overdue_homework >= 2:
        red_reasons.append(tracking_risk_reason("homework_overdue_many", "high", audience, value=overdue_homework))
    elif overdue_homework == 1:
        yellow_reasons.append(tracking_risk_reason("homework_overdue", "medium", audience))
    # The threshold uses exact counts, so 50% is healthy and rounding never hides a risk.
    if attendance_total and present_count * 2 < attendance_total and facts.get("attendance_past_events", attendance_total):
        red_reasons.append(tracking_risk_reason("low_attendance", "high", audience, value=attendance_percent))
    level = "red" if red_reasons else "yellow" if yellow_reasons else "green"
    reason_items = red_reasons + yellow_reasons
    return {
        "level": level,
        "reasons": [row["text"] for row in reason_items],
        "reason_items": reason_items,
        "last_activity_at": last_activity_at,
        "inactive_days": inactive_days,
        "overdue_homework": overdue_homework,
        "overdue_tasks": int(overdue_tasks or 0),
        "attendance_percent": attendance_percent,
        "attendance_past_events": facts.get("attendance_past_events", attendance_total),
        "last_checkin_at": latest_checkin.created_at if latest_checkin else None,
        "last_checkin_health": latest_checkin.health if latest_checkin else None,
    }


@router.get("/cohorts/{cohort_id}/overview-summary")
async def cohort_overview_summary(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    """Small organizer projection; never builds resident reports or quota snapshots."""
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    from accelerator_dashboard_cache import cached_json
    return await cached_json(cohort.id, "summary", lambda: _cohort_overview_summary(db, cohort))


async def _cohort_overview_summary(db, cohort):
    from models import AcceleratorAttendanceCorrection
    pending_corrections = await db.scalar(select(func.count()).select_from(AcceleratorAttendanceCorrection).where(
        AcceleratorAttendanceCorrection.cohort_id == cohort.id, AcceleratorAttendanceCorrection.status == "pending"))
    members = list((await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status.in_(("enrolled", "completed")),
    ))).scalars().all())
    applications = dict((await db.execute(select(
        AcceleratorApplication.status, func.count(),
    ).where(AcceleratorApplication.cohort_id == cohort.id)
        .group_by(AcceleratorApplication.status))).all())
    enrolled = [row for row in members if row.status == "enrolled"]
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id,
    ))).scalar_one_or_none()
    from accelerator_operations_service import runtime_disabled_modules
    disabled = await runtime_disabled_modules(db, cohort=cohort)
    tracking_enabled = bool(config and (config.modules or {}).get("progress_tracking") and "progress_tracking" not in disabled)
    now = datetime.utcnow()
    facts = await load_tracking_facts(db, enrolled, now=now) if tracking_enabled else {}
    unassigned = [row.id for row in enrolled if row.id in facts and not facts[row.id]["has_tracker"]]
    return {
        "attendance_corrections_pending": pending_corrections,
        "participants": len(members),
        "applications_to_review": sum(applications.get(key, 0) for key in ("submitted", "under_review")),
        "applications_to_enroll": applications.get("approved", 0),
        "applications_in_progress": sum(applications.get(key, 0) for key in ("submitted", "under_review", "needs_info", "waitlisted")),
        "without_tracker": len(unassigned),
        "first_without_tracker": unassigned[0] if unassigned else None,
        "at_risk": sum(tracking_risk_from_facts(row, facts[row.id], now=now)["level"] in ("yellow", "red") for row in enrolled) if tracking_enabled else None,
    }


@router.get("/cohorts/{cohort_id}/attendance-insights")
async def cohort_attendance_insights(cohort_id: int, user: User = Depends(get_async_current_user), db: AsyncSession = Depends(get_async_db)):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_attendance_module(db, cohort)
    from accelerator_attendance_insights import attendance_insights
    from accelerator_dashboard_cache import cached_json
    return await cached_json(cohort.id, "attendance", lambda: attendance_insights(db, cohort))


@router.get("/cohorts/{cohort_id}/notification-health")
async def cohort_notification_health(cohort_id: int, user: User = Depends(get_async_current_user), db: AsyncSession = Depends(get_async_db)):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    from models import AcceleratorNotificationOutbox
    rows = (await db.execute(select(AcceleratorNotificationOutbox.status, AcceleratorNotificationOutbox.created_at).where(
        AcceleratorNotificationOutbox.cohort_id == cohort_id,
        AcceleratorNotificationOutbox.status.in_(("failed", "pending", "processing")),
    ))).all()
    cutoff = datetime.utcnow() - timedelta(minutes=15)
    return {"failed":sum(status == "failed" for status, _ in rows),
            "stuck":sum(status != "failed" and at < cutoff for status, at in rows),
            "action_url":f"/accelerator?context=staff&accelerator={cohort.accelerator_id}&cohort={cohort.id}&section=operations"}


@router.get("/cohorts/{cohort_id}/tracking-dashboard")
async def tracking_dashboard(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_progress_tracking_module(db, cohort)
    await require_cohort_reader(db, user, cohort)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        progresses = {}
        report = await _cohort_resident_report(cohort_id, "json", user, db, progress_context=progresses)
        ids = [row["membership_id"] for row in report["rows"]]
        members_by_id = {row.id: row for row in (await db.execute(select(AcceleratorMembership).where(
            AcceleratorMembership.id.in_(ids),
        ))).scalars().all()} if ids else {}
        members = [members_by_id[mid] for mid in ids]
        risks = {row["membership_id"]: row["risk"] for row in report["rows"]}
        all_signals = await TrackingSignalsService(db).get_cohort_signals(members, risks, progresses=progresses)
        by_member = {}
        for signal in all_signals:
            by_member.setdefault(signal["membership_id"], []).append(signal)
        rows = [{**row, "signals": by_member.get(row["membership_id"], [])} for row in report["rows"]]
        actionable_signals = [
            row for row in all_signals if row["state"] in ("open", "acknowledged")
        ]
        return {
            "cohort_id": cohort.id,
            "access_role": report["access_role"],
            "summary": {
                "residents": len(rows),
                "at_risk": sum(row["risk"]["level"] != "green" for row in rows),
                "green": sum(row["risk"]["level"] == "green" for row in rows),
                "yellow": sum(row["risk"]["level"] == "yellow" for row in rows),
                "red": sum(row["risk"]["level"] == "red" for row in rows),
                "overdue_tasks": sum(row["risk"]["overdue_tasks"] for row in rows),
                "open_signals": len(actionable_signals),
                "high_signals": sum(row["severity"] == "high" for row in actionable_signals),
                "overdue_signals": sum(
                    bool(row["due_at"] and row["due_at"] < datetime.utcnow())
                    for row in actionable_signals
                ),
                "no_checkin": sum(row["kind"] == "no_checkin" for row in actionable_signals),
            },
            "rows": rows,
            "signals": all_signals,
        }
    return await cached_json(cohort.id, f"tracking_dashboard:user:{user.id}", snapshot)


@router.get("/cohorts/{cohort_id}/tracking-signals")
async def list_tracking_signals(
    cohort_id: int,
    state: str | None = Query(default=None, pattern="^(open|acknowledged|snoozed|resolved)$"),
    kind: str | None = None,
    severity: str | None = Query(default=None, pattern="^(low|medium|high)$"),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    access_role = await require_cohort_reader(db, user, cohort)
    await require_progress_tracking_module(db, cohort)
    membership_query = select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status.in_(("enrolled", "suspended")),
    )
    if access_role == "tracker":
        membership_query = membership_query.where(
            AcceleratorMembership.id.in_(await tracker_membership_ids(db, user.id, cohort.id))
        )
    memberships = list((await db.execute(membership_query)).scalars().all())
    people = {row.id: row for row in (await db.execute(select(User).where(
        User.id.in_([membership.user_id for membership in memberships])
    ))).scalars().all()} if memberships else {}
    risk_now = datetime.utcnow()
    facts = await load_tracking_facts(db, memberships, now=risk_now)
    risks = {member.id: tracking_risk_from_facts(member, facts[member.id], now=risk_now) for member in memberships}
    rows = await TrackingSignalsService(db).get_cohort_signals(memberships, risks)
    if state:
        rows = [row for row in rows if row["state"] == state]
    if kind:
        rows = [row for row in rows if row["kind"] == kind]
    if severity:
        rows = [row for row in rows if row["severity"] == severity]
    for row in rows:
        membership = next(item for item in memberships if item.id == row["membership_id"])
        person = people.get(membership.user_id)
        row["resident"] = {
            "name": person.name if person else "Резидент",
            "email": person.email if person else "",
        }
    return {"cohort_id": cohort.id, "access_role": access_role, "signals": rows}


@router.patch("/memberships/{membership_id}/tracking-signals/{fingerprint}")
async def update_tracking_signal_state(
    membership_id: int,
    fingerprint: str,
    payload: TrackingSignalStateUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, access_role = await tracking_membership_context(
        db, membership_id, user
    )
    if access_role == "resident":
        raise HTTPException(status_code=403, detail="Состояние сигнала меняет трекер или организатор")
    if len(fingerprint) != 64:
        raise HTTPException(status_code=404, detail="Сигнал не найден")
    if payload.state == "snoozed" and payload.snoozed_until <= datetime.utcnow():
        raise HTTPException(status_code=422, detail="Отложить сигнал можно только на будущее")
    current = await TrackingSignalsService(db).get_membership_signals(
        membership, await membership_tracking_risk(db, membership)
    )
    if not any(row["fingerprint"] == fingerprint for row in current):
        raise HTTPException(status_code=404, detail="Сигнал больше не актуален")
    row = (await db.execute(select(AcceleratorTrackingSignalState).where(
        AcceleratorTrackingSignalState.membership_id == membership.id,
        AcceleratorTrackingSignalState.fingerprint == fingerprint,
    ).with_for_update())).scalar_one_or_none()
    if not row:
        row = AcceleratorTrackingSignalState(
            membership_id=membership.id, fingerprint=fingerprint
        )
        db.add(row)
    row.state = payload.state
    row.snoozed_until = payload.snoozed_until if payload.state == "snoozed" else None
    row.note = (payload.note or "").strip() or None
    row.changed_by_user_id = user.id
    row.resolved_at = datetime.utcnow() if payload.state == "resolved" else None
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracking.signal_state_changed",
        target_type="membership", target_id=membership.id,
        details={"fingerprint": fingerprint, "state": payload.state, "note": row.note},
    )
    await db.commit()
    return {"membership_id": membership.id, "fingerprint": fingerprint, "state": row.state, "snoozed_until": row.snoozed_until}


@router.get("/memberships/{membership_id}/tracking")
async def membership_tracking(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, access_role = await tracking_membership_context(db, membership_id, user)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        checkins = (await db.execute(
            select(AcceleratorProgressCheckin, User)
            .join(User, User.id == AcceleratorProgressCheckin.author_user_id)
            .where(AcceleratorProgressCheckin.membership_id == membership.id)
            .order_by(AcceleratorProgressCheckin.period_start.desc())
        )).all()
        feedback = (await db.execute(
            select(AcceleratorTrackingFeedback, User)
            .join(User, User.id == AcceleratorTrackingFeedback.author_user_id)
            .where(AcceleratorTrackingFeedback.membership_id == membership.id)
            .order_by(AcceleratorTrackingFeedback.created_at.desc())
        )).all()
        tasks = (await db.execute(select(AcceleratorTrackingTask).where(
            AcceleratorTrackingTask.membership_id == membership.id
        ).order_by(
            AcceleratorTrackingTask.status != "open",
            AcceleratorTrackingTask.due_at.is_(None),
            AcceleratorTrackingTask.due_at,
            AcceleratorTrackingTask.created_at.desc(),
        ))).scalars().all()
        return {
            "membership_id": membership.id,
            "access_role": access_role,
            "risk": await membership_tracking_risk(
                db, membership, audience="resident" if access_role == "resident" else "staff"
            ),
            "checkins": [{
                "id": row.id, "period_start": row.period_start, "health": row.health,
                "summary": row.summary, "blockers": row.blockers, "next_steps": row.next_steps,
                "help_needed": row.help_needed, "created_at": row.created_at,
                "author": {"id": author.id, "name": author.name},
            } for row, author in checkins],
            "feedback": [{
                "id": row.id, "body": row.body, "created_at": row.created_at,
                "read_at": row.read_at,
                "author": {"id": author.id, "name": author.name},
            } for row, author in feedback],
            "tasks": [tracking_task_dict(row) for row in tasks],
        }
    return await cached_snapshot(cohort.id, f"resident:membership_tracking:membership:{membership_id}:user:{user.id}", snapshot)


@router.post("/memberships/{membership_id}/checkins")
async def upsert_progress_checkin(
    membership_id: int,
    payload: ProgressCheckinUpsert,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, access_role = await tracking_membership_context(db, membership_id, user)
    if access_role != "resident" or membership.status != "enrolled":
        raise HTTPException(status_code=403, detail="Чек-ин заполняет сам зачисленный резидент")
    today = date.today()
    requested_period = payload.period_start or today
    if requested_period > today or requested_period < today - timedelta(days=31):
        raise HTTPException(status_code=422, detail="Чек-ин можно заполнить только за последние 31 день")
    period_start = requested_period - timedelta(days=requested_period.weekday())
    checkin = (await db.execute(select(AcceleratorProgressCheckin).where(
        AcceleratorProgressCheckin.membership_id == membership.id,
        AcceleratorProgressCheckin.period_start == period_start,
    ).with_for_update())).scalar_one_or_none()
    if not checkin:
        checkin = AcceleratorProgressCheckin(
            membership_id=membership.id, author_user_id=user.id, period_start=period_start,
            summary=payload.summary, next_steps=payload.next_steps,
        )
        db.add(checkin)
    checkin.health = payload.health
    checkin.summary = payload.summary
    checkin.blockers = payload.blockers
    checkin.next_steps = payload.next_steps
    checkin.help_needed = payload.help_needed
    await db.flush()
    effective_tracker_ids = await membership_tracker_user_ids(db, membership.id)
    tracker_rows = (await db.execute(
        select(User).where(User.id.in_(effective_tracker_ids))
    )).scalars().all() if effective_tracker_ids else []
    notification_ids = []
    for tracker in tracker_rows:
        notification = await enqueue_notification(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            recipient_email=tracker.email, recipient_user_id=tracker.id, event_type="progress_checkin_submitted",
            subject=f"Новый чек-ин: {user.name}",
            body=f"{user.name} заполнил чек-ин за неделю {period_start.isoformat()}.\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
            idempotency_key=f"progress-checkin:{checkin.id}:{checkin.updated_at.isoformat()}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracking.checkin_upserted",
        target_type="progress_checkin", target_id=checkin.id,
        details={"membership_id": membership.id, "health": checkin.health},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return {"id": checkin.id, "period_start": checkin.period_start, "health": checkin.health}


@router.post("/memberships/{membership_id}/tracking-feedback")
async def create_tracking_feedback(
    membership_id: int,
    payload: TrackingFeedbackCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, access_role = await tracking_membership_context(db, membership_id, user)
    require_mutable_cohort(cohort)
    if access_role == "resident":
        raise HTTPException(status_code=403, detail="Обратную связь оставляет трекер или организатор")
    if membership.status not in ("enrolled", "suspended"):
        raise HTTPException(status_code=409, detail="Обратная связь доступна только активному резиденту")
    feedback = AcceleratorTrackingFeedback(
        membership_id=membership.id, author_user_id=user.id, body=payload.body
    )
    db.add(feedback)
    await db.flush()
    resident = await db.get(User, membership.user_id)
    notification = await enqueue_notification(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        recipient_email=resident.email, recipient_user_id=resident.id, event_type="tracking_feedback_created",
        subject="Новая обратная связь от трекера",
        body=f"Здравствуйте, {resident.name}!\n\n{payload.body}\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
        idempotency_key=f"tracking-feedback:{feedback.id}",
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracking.feedback_created",
        target_type="tracking_feedback", target_id=feedback.id,
        details={"membership_id": membership.id},
    )
    await db.commit()
    background_tasks.add_task(process_notification_event, notification.id)
    return {"id": feedback.id, "body": feedback.body, "created_at": feedback.created_at}


@router.post("/memberships/{membership_id}/tracking-tasks")
async def create_tracking_task(
    membership_id: int,
    payload: TrackingTaskCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, access_role = await tracking_membership_context(db, membership_id, user)
    require_mutable_cohort(cohort)
    if access_role == "resident":
        raise HTTPException(status_code=403, detail="Задачу создаёт трекер или организатор")
    if membership.status != "enrolled":
        raise HTTPException(status_code=409, detail="Задачи можно назначать только активному резиденту")
    if payload.due_at and payload.due_at <= datetime.utcnow():
        raise HTTPException(status_code=422, detail="Срок задачи должен быть в будущем")
    task = AcceleratorTrackingTask(
        membership_id=membership.id, created_by_user_id=user.id,
        title=payload.title.strip(), description=(payload.description or "").strip() or None,
        due_at=payload.due_at,
    )
    db.add(task)
    await db.flush()
    resident = await db.get(User, membership.user_id)
    notification = await enqueue_notification(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        recipient_email=resident.email, recipient_user_id=resident.id, event_type="tracking_task_created",
        subject=f"Новая задача: {task.title}",
        body=f"Здравствуйте, {resident.name}!\n\nВам назначена задача «{task.title}».\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
        idempotency_key=f"tracking-task-created:{task.id}",
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracking.task_created",
        target_type="tracking_task", target_id=task.id,
        details={"membership_id": membership.id, "due_at": task.due_at.isoformat() if task.due_at else None},
    )
    await db.commit()
    background_tasks.add_task(process_notification_event, notification.id)
    return tracking_task_dict(task)


@router.post("/cohorts/{cohort_id}/tracking-tasks/bulk")
async def create_tracking_tasks_bulk(
    cohort_id: int,
    payload: TrackingTaskBulkCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_progress_tracking_module(db, cohort)
    require_mutable_cohort(cohort)
    if payload.due_at and payload.due_at <= datetime.utcnow():
        raise HTTPException(status_code=422, detail="Срок задачи должен быть в будущем")
    membership_ids = set(payload.membership_ids)
    memberships = list((await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.id.in_(membership_ids),
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalars().all())
    if {row.id for row in memberships} != membership_ids:
        raise HTTPException(status_code=422, detail="Часть участников недоступна или не зачислена")
    for membership in memberships:
        access_role = await require_tracker_membership_access(db, user, membership)
        if access_role == "resident":
            raise HTTPException(status_code=403, detail="Задачу создаёт трекер или организатор")
    residents = {row.id: row for row in (await db.execute(select(User).where(
        User.id.in_([membership.user_id for membership in memberships])
    ))).scalars().all()}
    tasks = []
    notification_ids = []
    for membership in memberships:
        task = AcceleratorTrackingTask(
            membership_id=membership.id, created_by_user_id=user.id,
            title=payload.title.strip(),
            description=(payload.description or "").strip() or None,
            due_at=payload.due_at,
        )
        db.add(task)
        await db.flush()
        resident = residents.get(membership.user_id)
        if resident:
            notification = await enqueue_notification(
                db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                recipient_email=resident.email, recipient_user_id=resident.id, event_type="tracking_task_created",
                subject=f"Новая задача: {task.title}",
                body=f"Здравствуйте, {resident.name}!\n\nВам назначена задача «{task.title}».\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
                idempotency_key=f"tracking-task-created:{task.id}",
            )
            notification_ids.append(notification.id)
        tasks.append(task)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracking.tasks_created_bulk",
        target_type="cohort", target_id=cohort.id,
        details={"membership_ids": sorted(membership_ids), "count": len(tasks)},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return {"created": len(tasks), "tasks": [tracking_task_dict(row) for row in tasks]}


@router.patch("/tracking-tasks/{task_id}")
async def update_tracking_task(
    task_id: int,
    payload: TrackingTaskUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    task = (await db.execute(select(AcceleratorTrackingTask).where(
        AcceleratorTrackingTask.id == task_id
    ).with_for_update())).scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    membership, cohort, access_role = await tracking_membership_context(db, task.membership_id, user)
    require_mutable_cohort(cohort)
    if access_role == "resident" and membership.status != "enrolled":
        raise HTTPException(status_code=403, detail="Задачи доступны только активному резиденту")
    if access_role == "resident" and payload.status == "cancelled":
        raise HTTPException(status_code=403, detail="Резидент не может отменить задачу")
    previous = task.status
    allowed = {
        "open": {"done", "cancelled"},
        "done": {"open"},
        "cancelled": {"open"},
    }
    if payload.status != previous and payload.status not in allowed.get(previous, set()):
        raise HTTPException(status_code=409, detail="Недопустимый переход статуса задачи")
    if payload.status == previous:
        return tracking_task_dict(task)
    task.status = payload.status
    if payload.status == "done":
        task.completed_at = datetime.utcnow()
        task.completed_by_user_id = user.id
    else:
        task.completed_at = None
        task.completed_by_user_id = None
    await db.flush()
    resident = await db.get(User, membership.user_id)
    effective_tracker_ids = await membership_tracker_user_ids(db, membership.id)
    tracker_rows = (await db.execute(
        select(User).where(User.id.in_(effective_tracker_ids))
    )).scalars().all() if effective_tracker_ids else []
    creator = await db.get(User, task.created_by_user_id)
    recipients = {
        row.id: row for row in ([resident, creator] + list(tracker_rows))
        if row and row.id != user.id and row.is_active and row.deleted_at is None
    }
    status_label = {"open": "возвращена в работу", "done": "выполнена", "cancelled": "отменена"}[task.status]
    notification_ids = []
    for recipient in recipients.values():
        notification = await enqueue_notification(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id, event_type="tracking_task_status_changed",
            audience="resident" if resident and recipient.id == resident.id else "staff",
            subject=f"Задача {status_label}: {task.title}",
            body=(
                f"Пользователь {user.name} изменил статус задачи «{task.title}»: {status_label}."
                f"\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator"
            ),
            idempotency_key=f"tracking-task-status:{task.id}:{task.updated_at.isoformat()}:{recipient.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="tracking.task_status_changed",
        target_type="tracking_task", target_id=task.id,
        details={"membership_id": membership.id, "from": previous, "to": task.status},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return tracking_task_dict(task)


PROJECT_AUDIT_TYPE_LABELS = {
    "product": "Продукт",
    "market": "Рынок",
    "custdev": "CustDev",
    "business_model": "Бизнес-модель",
    "grant": "Грантовая готовность",
}


async def project_audit_membership_context(
    db: AsyncSession, membership_id: int, user: User
) -> tuple[AcceleratorMembership, AcceleratorCohort, str]:
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_project_audit_module(db, cohort)
    if membership.user_id == user.id:
        access_role = "resident"
    else:
        access_role = await require_tracker_membership_access(db, user, membership)
    if membership.status != "enrolled":
        raise HTTPException(status_code=409, detail="Аудит доступен только зачисленному резиденту")
    return membership, cohort, access_role


async def project_audit_input_snapshot(
    db: AsyncSession, membership: AcceleratorMembership
) -> tuple[Project, dict]:
    if not membership.project_id:
        raise HTTPException(
            status_code=409,
            detail="Для аудита резиденту необходимо привязать паспорт проекта",
        )
    project = await db.get(Project, membership.project_id)
    team_project_access = (await db.execute(
        select(AcceleratorTeamMember.id)
        .join(AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamMember.team_id)
        .where(
            AcceleratorTeamMember.membership_id == membership.id,
            AcceleratorTeamMember.status == "active",
            AcceleratorTeam.status == "active",
            AcceleratorTeam.project_id == membership.project_id,
        )
        .limit(1)
    )).scalar_one_or_none()
    if not project or (
        project.user_id != membership.user_id and team_project_access is None
    ):
        raise HTTPException(status_code=409, detail="Паспорт проекта резидента недоступен")
    application = await db.get(AcceleratorApplication, membership.application_id) if membership.application_id else None
    checkins = (await db.execute(
        select(AcceleratorProgressCheckin).where(
            AcceleratorProgressCheckin.membership_id == membership.id
        ).order_by(AcceleratorProgressCheckin.period_start.desc()).limit(6)
    )).scalars().all()
    demo_day = (await db.execute(
        select(AcceleratorDemoDay).where(
            AcceleratorDemoDay.cohort_id == membership.cohort_id
        ).order_by(AcceleratorDemoDay.created_at.desc(), AcceleratorDemoDay.id.desc()).limit(1)
    )).scalar_one_or_none()
    from accelerator_demo_scoring import criteria_for_project, project_track, uses_raw_sum
    rubric = None
    if demo_day:
        try:
            criteria = criteria_for_project(demo_day, project)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            criteria = []
        rubric = {
            "demo_day_id": demo_day.id, "title": demo_day.title,
            "track": project_track(project), "criteria": criteria,
            "method": "raw_sum" if uses_raw_sum(demo_day) else "weighted",
            "notice": None if criteria else "Для выбранного трека нет настроенных критериев демо-дня. Уточните трек в паспорте и настройки демо-дня.",
        }
    return project, {
        "demo_day_rubric": rubric,
        "project": {
            "id": project.id,
            "name": project.name,
            "readiness_index": project.readiness_index,
            "passport": project.passport or {},
            "passport_updated_at": (
                project.passport_updated_at.isoformat() if project.passport_updated_at else None
            ),
        },
        "application": {
            "type": application.application_type if application else None,
            "answers": application.form_payload if application else {},
        },
        "recent_checkins": [{
            "period_start": row.period_start.isoformat(),
            "health": row.health,
            "summary": row.summary,
            "blockers": row.blockers,
            "next_steps": row.next_steps,
            "help_needed": row.help_needed,
        } for row in checkins],
    }


def project_audit_comparison(current: AcceleratorProjectAudit, previous: AcceleratorProjectAudit | None) -> dict | None:
    if not previous or current.status != "completed" or previous.status != "completed":
        return None
    current_result = current.result or {}
    previous_result = previous.result or {}
    current_findings = {
        str(item.get("title", "")).strip() for item in current_result.get("findings", [])
        if str(item.get("title", "")).strip()
    }
    previous_findings = {
        str(item.get("title", "")).strip() for item in previous_result.get("findings", [])
        if str(item.get("title", "")).strip()
    }
    return {
        "previous_audit_id": previous.id,
        "score_delta": (current.overall_score or 0) - (previous.overall_score or 0),
        "new_findings": sorted(current_findings - previous_findings),
        "resolved_findings": sorted(previous_findings - current_findings),
    }


async def project_audit_dict(
    db: AsyncSession,
    row: AcceleratorProjectAudit,
    previous: AcceleratorProjectAudit | None = None,
) -> dict:
    membership = await db.get(AcceleratorMembership, row.membership_id)
    resident = await db.get(User, membership.user_id) if membership else None
    requester = await db.get(User, row.requested_by_user_id)
    project = await db.get(Project, row.project_id)
    links = (await db.execute(
        select(AcceleratorProjectAuditTaskLink, AcceleratorTrackingTask)
        .join(
            AcceleratorTrackingTask,
            AcceleratorTrackingTask.id == AcceleratorProjectAuditTaskLink.tracking_task_id,
        )
        .where(AcceleratorProjectAuditTaskLink.audit_id == row.id)
        .order_by(AcceleratorProjectAuditTaskLink.recommendation_index)
    )).all()
    return {
        "id": row.id,
        "cohort_id": row.cohort_id,
        "membership_id": row.membership_id,
        "project": {"id": project.id, "name": project.name} if project else None,
        "resident": {"id": resident.id, "name": resident.name} if resident else None,
        "requested_by": {"id": requester.id, "name": requester.name} if requester else None,
        "audit_type": row.audit_type,
        "audit_type_label": PROJECT_AUDIT_TYPE_LABELS.get(row.audit_type, row.audit_type),
        "focus": row.focus,
        "status": row.status,
        "result": row.result,
        "overall_score": row.overall_score,
        "error_message": row.error_message,
        "quota": {
            "resource": row.quota_resource,
            "consumed": row.quota_usage_event_id is not None or (
                row.quota_resource == "project_audits" and row.status == "completed"
            ),
        },
        "linked_tasks": [{
            "recommendation_index": link.recommendation_index,
            "task": tracking_task_dict(task),
        } for link, task in links],
        "comparison": project_audit_comparison(row, previous),
        "completed_at": row.completed_at,
        "created_at": row.created_at,
    }


def previous_project_audit(
    rows: list[AcceleratorProjectAudit], index: int
) -> AcceleratorProjectAudit | None:
    current = rows[index]
    return next((
        candidate for candidate in rows[index + 1:]
        if candidate.membership_id == current.membership_id
        and candidate.audit_type == current.audit_type
        and candidate.status == "completed"
    ), None)


@router.get("/cohorts/{cohort_id}/project-audits")
async def list_cohort_project_audits(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_project_audit_module(db, cohort)
    access_role = await require_cohort_reader(db, user, cohort)
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        query = (
            select(AcceleratorProjectAudit)
            .join(
                AcceleratorMembership,
                AcceleratorMembership.id == AcceleratorProjectAudit.membership_id,
            )
            .where(AcceleratorProjectAudit.cohort_id == cohort.id)
            .order_by(AcceleratorProjectAudit.created_at.desc())
            .limit(300)
        )
        if access_role == "tracker":
            allowed_ids = await tracker_membership_ids(db, user.id, cohort.id)
            query = query.where(AcceleratorProjectAudit.membership_id.in_(allowed_ids))
        rows = list((await db.execute(query)).scalars().all())
        return {
            "access_role": access_role,
            "audits": [
                await project_audit_dict(db, row, previous_project_audit(rows, index))
                for index, row in enumerate(rows)
            ],
        }
    return await cached_json(cohort.id, f"list_cohort_project_audits:user:{user.id}", snapshot)


@router.get("/memberships/{membership_id}/project-options")
async def resident_project_options(membership_id: int, user: User = Depends(get_async_current_user), db: AsyncSession = Depends(get_async_db)):
    return await project_options(db, membership_id, user)


@router.put("/memberships/{membership_id}/project")
async def select_resident_project(membership_id: int, payload: ResidentProjectSelection, user: User = Depends(get_async_current_user), db: AsyncSession = Depends(get_async_db)):
    result = await select_project(db, membership_id, user, payload.project_id)
    await db.commit()
    return result


@router.get("/memberships/{membership_id}/project-audits")
async def list_membership_project_audits(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, access_role = await project_audit_membership_context(db, membership_id, user)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        rows = list((await db.execute(
            select(AcceleratorProjectAudit).where(
                AcceleratorProjectAudit.membership_id == membership_id
            ).order_by(AcceleratorProjectAudit.created_at.desc()).limit(100)
        )).scalars().all())
        return {
            "access_role": access_role,
            "audits": [
                await project_audit_dict(db, row, previous_project_audit(rows, index))
                for index, row in enumerate(rows)
            ],
        }
    return await cached_snapshot(cohort.id, f"resident:list_membership_project_audits:membership:{membership_id}:user:{user.id}", snapshot)


@router.get("/project-audits/{audit_id}")
async def get_project_audit(
    audit_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = await db.get(AcceleratorProjectAudit, audit_id)
    if not row:
        raise HTTPException(status_code=404, detail="Аудит не найден")
    _, cohort, _ = await project_audit_membership_context(db, row.membership_id, user)
    previous = (await db.execute(
        select(AcceleratorProjectAudit).where(
            AcceleratorProjectAudit.membership_id == row.membership_id,
            AcceleratorProjectAudit.audit_type == row.audit_type,
            AcceleratorProjectAudit.status == "completed",
            AcceleratorProjectAudit.created_at < row.created_at,
        ).order_by(AcceleratorProjectAudit.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    return {
        **await project_audit_dict(db, row, previous),
        "can_discuss": user.is_admin or await is_accelerator_organizer(db, user.id, cohort.accelerator_id),
    }


@router.post("/project-audits/{audit_id}/chat")
async def chat_about_project_audit(
    audit_id: int,
    payload: ProjectAuditChatRequest,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = await db.get(AcceleratorProjectAudit, audit_id)
    if not row:
        raise HTTPException(status_code=404, detail="Аудит не найден")
    _, cohort, _ = await project_audit_membership_context(db, row.membership_id, user)
    await require_cohort_manager(db, user, cohort)
    if row.status != "completed" or not row.result:
        raise HTTPException(status_code=409, detail="Обсуждение доступно после завершения аудита")
    report, audit_type, focus = row.result, row.audit_type, row.focus
    await db.rollback()
    try:
        return await discuss_project_audit(report=report, audit_type=audit_type, focus=focus, request=payload)
    except Exception:
        logger.exception("Project audit discussion failed for audit_id=%s", audit_id)
        raise HTTPException(status_code=503, detail="Чат по аудиту временно недоступен")


async def require_cohort_project_audit_quota(
    db: AsyncSession, cohort: AcceleratorCohort, completed_at: datetime
) -> None:
    limit = cohort.project_audit_limit
    if limit == -1:
        return
    month_start = completed_at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = await db.scalar(select(func.count(AcceleratorProjectAudit.id)).where(
        AcceleratorProjectAudit.cohort_id == cohort.id,
        AcceleratorProjectAudit.status == "completed",
        AcceleratorProjectAudit.completed_at >= month_start,
    ))
    if used >= limit:
        raise HTTPException(status_code=402, detail="Исчерпан месячный лимит аудитов проекта для этого потока")


@router.post("/memberships/{membership_id}/project-audits")
async def create_project_audit(
    membership_id: int,
    payload: ProjectAuditCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership, cohort, _ = await project_audit_membership_context(db, membership_id, user)
    require_mutable_cohort(cohort)
    existing = (await db.execute(select(AcceleratorProjectAudit).where(
        AcceleratorProjectAudit.membership_id == membership.id,
        AcceleratorProjectAudit.client_request_id == payload.client_request_id,
    ))).scalar_one_or_none()
    if existing:
        return await project_audit_dict(db, existing)

    project, input_snapshot = await project_audit_input_snapshot(db, membership)
    await require_cohort_project_audit_quota(db, cohort, datetime.utcnow())
    row = AcceleratorProjectAudit(
        cohort_id=cohort.id,
        membership_id=membership.id,
        project_id=project.id,
        requested_by_user_id=user.id,
        client_request_id=payload.client_request_id,
        audit_type=payload.audit_type,
        focus=payload.focus,
        input_snapshot=input_snapshot,
        quota_resource="project_audits",
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        existing = (await db.execute(select(AcceleratorProjectAudit).where(
            AcceleratorProjectAudit.membership_id == membership_id,
            AcceleratorProjectAudit.client_request_id == payload.client_request_id,
        ))).scalar_one_or_none()
        if existing:
            return await project_audit_dict(db, existing)
        raise
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="project_audit.requested",
        target_type="project_audit", target_id=row.id,
        details={"membership_id": membership.id, "audit_type": row.audit_type},
    )
    await db.commit()

    try:
        generated = await generate_project_audit(
            audit_type=row.audit_type,
            project_snapshot=row.input_snapshot,
            focus=row.focus,
        )
    except Exception:
        logger.exception("Project audit generation failed for audit_id=%s", row.id)
        row.status = "failed"
        row.error_message = "Сервис анализа временно недоступен. Повторите запрос позже."
        add_audit(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            actor_user_id=user.id, action="project_audit.failed",
            target_type="project_audit", target_id=row.id,
            details={"membership_id": membership.id, "reason": "generation_failed"},
        )
        await db.commit()
        raise HTTPException(status_code=503, detail=row.error_message)

    # Serialize the final quota check across concurrent audits in this cohort.
    cohort = (await db.execute(
        select(AcceleratorCohort)
        .where(AcceleratorCohort.id == cohort.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one()
    completed_at = datetime.utcnow()
    try:
        await require_cohort_project_audit_quota(db, cohort, completed_at)
    except HTTPException as exc:
        row.status = "failed"
        row.error_message = str(exc.detail)
        add_audit(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            actor_user_id=user.id, action="project_audit.failed",
            target_type="project_audit", target_id=row.id,
            details={"membership_id": membership.id, "reason": "quota_exceeded"},
        )
        await db.commit()
        raise
    row.result = generated.model_dump(mode="json")
    row.overall_score = generated.overall_score
    row.status = "completed"
    row.completed_at = completed_at

    resident = await db.get(User, membership.user_id)
    recipients: dict[int, User] = {}
    if resident and resident.id != user.id:
        recipients[resident.id] = resident
    elif resident:
        effective_tracker_ids = await membership_tracker_user_ids(db, membership.id)
        trackers = (await db.execute(
            select(User).where(User.id.in_(effective_tracker_ids))
        )).scalars().all() if effective_tracker_ids else []
        recipients.update({tracker.id: tracker for tracker in trackers if tracker.id != user.id})
    notification_ids = []
    for recipient in recipients.values():
        notification = await enqueue_notification(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id, event_type="project_audit_completed",
            audience="resident" if resident and recipient.id == resident.id else "staff",
            subject=f"Готов аудит проекта «{project.name}»",
            body=(
                f"Аудит «{PROJECT_AUDIT_TYPE_LABELS[row.audit_type]}» завершён. "
                f"Итоговая оценка: {row.overall_score}/100.\n\n"
                f"Открыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator"
            ),
            idempotency_key=f"project-audit-completed:{row.id}:{recipient.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="project_audit.completed",
        target_type="project_audit", target_id=row.id,
        details={
            "membership_id": membership.id,
            "audit_type": row.audit_type,
            "overall_score": row.overall_score,
            "quota_resource": row.quota_resource,
        },
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return await project_audit_dict(db, row)


@router.post("/project-audits/{audit_id}/tasks")
async def create_project_audit_task(
    audit_id: int,
    payload: ProjectAuditTaskCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = await db.get(AcceleratorProjectAudit, audit_id)
    if not row:
        raise HTTPException(status_code=404, detail="Аудит не найден")
    membership, cohort, access_role = await project_audit_membership_context(
        db, row.membership_id, user
    )
    require_mutable_cohort(cohort)
    if access_role == "resident":
        raise HTTPException(status_code=403, detail="Задачу создаёт трекер или организатор")
    await require_progress_tracking_module(db, cohort)
    if row.status != "completed" or not row.result:
        raise HTTPException(status_code=409, detail="Задачу можно создать только из завершённого аудита")
    recommendations = row.result.get("recommendations", [])
    if payload.recommendation_index >= len(recommendations):
        raise HTTPException(status_code=422, detail="Рекомендация не найдена")
    existing = (await db.execute(
        select(AcceleratorProjectAuditTaskLink, AcceleratorTrackingTask)
        .join(
            AcceleratorTrackingTask,
            AcceleratorTrackingTask.id == AcceleratorProjectAuditTaskLink.tracking_task_id,
        )
        .where(
            AcceleratorProjectAuditTaskLink.audit_id == row.id,
            AcceleratorProjectAuditTaskLink.recommendation_index == payload.recommendation_index,
        )
    )).first()
    if existing:
        link, task = existing
        return {
            "audit_id": row.id,
            "recommendation_index": link.recommendation_index,
            "task": tracking_task_dict(task),
        }
    if payload.due_at and payload.due_at <= datetime.utcnow():
        raise HTTPException(status_code=422, detail="Срок задачи должен быть в будущем")
    recommendation = recommendations[payload.recommendation_index]
    task = AcceleratorTrackingTask(
        membership_id=membership.id,
        created_by_user_id=user.id,
        title=str(recommendation.get("title", "Рекомендация аудита"))[:300],
        description=(
            f"{recommendation.get('description', '')}\n\n"
            f"Ожидаемый результат: {recommendation.get('expected_result', 'не указан')}"
        ).strip(),
        due_at=payload.due_at,
    )
    db.add(task)
    await db.flush()
    link = AcceleratorProjectAuditTaskLink(
        audit_id=row.id,
        recommendation_index=payload.recommendation_index,
        tracking_task_id=task.id,
        created_by_user_id=user.id,
    )
    db.add(link)
    resident = await db.get(User, membership.user_id)
    notification = await enqueue_notification(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        recipient_email=resident.email, recipient_user_id=resident.id, event_type="project_audit_task_created",
        subject=f"Новая задача по аудиту: {task.title}",
        body=(
            f"По результатам аудита проекта создана задача «{task.title}».\n\n"
            f"Открыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator"
        ),
        idempotency_key=f"project-audit-task:{row.id}:{payload.recommendation_index}",
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="project_audit.task_created",
        target_type="tracking_task", target_id=task.id,
        details={
            "membership_id": membership.id,
            "project_audit_id": row.id,
            "recommendation_index": payload.recommendation_index,
        },
    )
    await db.commit()
    background_tasks.add_task(process_notification_event, notification.id)
    return {
        "audit_id": row.id,
        "recommendation_index": payload.recommendation_index,
        "task": tracking_task_dict(task),
    }


async def resident_demo_project_ids(db, demo_day, viewer_id):
    return set((await db.execute(select(AcceleratorMembership.project_id).where(
        AcceleratorMembership.cohort_id == demo_day.cohort_id,
        AcceleratorMembership.user_id == viewer_id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status != "withdrawn",
        AcceleratorMembership.project_id.is_not(None),
    ))).scalars())


async def demo_day_access(
    db: AsyncSession, demo_day: AcceleratorDemoDay, user: User
) -> tuple[AcceleratorCohort, str]:
    cohort = await get_cohort_or_404(db, demo_day.cohort_id)
    await require_demo_day_module(db, cohort)
    if user.is_admin:
        return cohort, "global_admin"
    if await is_accelerator_organizer(db, user.id, cohort.accelerator_id):
        return cohort, "organizer"
    expert = (await db.execute(select(AcceleratorDemoDayExpert.id).where(
        AcceleratorDemoDayExpert.demo_day_id == demo_day.id,
        AcceleratorDemoDayExpert.user_id == user.id,
    ))).scalar_one_or_none()
    if expert is not None:
        return cohort, "expert"
    resident = (await db.execute(
        select(AcceleratorDemoDayProject.id)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorDemoDayProject.membership_id,
        )
        .where(
            AcceleratorDemoDayProject.demo_day_id == demo_day.id,
            AcceleratorMembership.user_id == user.id,
            AcceleratorMembership.role == "resident",
        )
    )).scalar_one_or_none()
    if resident is not None:
        return cohort, "resident"
    own_projects = await resident_demo_project_ids(db, demo_day, user.id)
    shared = (await db.execute(select(AcceleratorDemoDayProject.id).where(
        AcceleratorDemoDayProject.demo_day_id == demo_day.id,
        AcceleratorDemoDayProject.project_id.in_(own_projects),
    ).limit(1))).first() if own_projects else None
    if shared:
        return cohort, "resident"
    raise HTTPException(status_code=403, detail="Нет доступа к этому демо-дню")


def demo_normalized_score(criteria: list[dict], raw_scores: dict[str, float]) -> float:
    keys = {str(item.get("key")) for item in criteria}
    if set(raw_scores) != keys:
        raise HTTPException(status_code=422, detail="Оцените проект по всем критериям")
    total_weight = sum(float(item.get("weight", 0)) for item in criteria)
    if total_weight <= 0:
        raise HTTPException(status_code=409, detail="Критерии демо-дня настроены некорректно")
    total = 0.0
    for criterion in criteria:
        key = str(criterion["key"])
        value = float(raw_scores[key])
        maximum = float(criterion["max_score"])
        if value < 0 or value > maximum:
            raise HTTPException(
                status_code=422,
                detail=f"Оценка «{criterion['label']}» должна быть от 0 до {maximum:g}",
            )
        total += (value / maximum) * float(criterion["weight"])
    return round(total / total_weight * 100, 2)


async def demo_day_dict(
    db: AsyncSession, demo_day: AcceleratorDemoDay, access_role: str, viewer_id: int
) -> dict:
    expert_rows = (await db.execute(
        select(AcceleratorDemoDayExpert, User)
        .join(User, User.id == AcceleratorDemoDayExpert.user_id)
        .where(AcceleratorDemoDayExpert.demo_day_id == demo_day.id)
        .order_by(User.name, User.email)
    )).all()
    project_rows = (await db.execute(
        select(AcceleratorDemoDayProject, AcceleratorMembership, User, Project)
        .join(
            AcceleratorMembership,
            AcceleratorMembership.id == AcceleratorDemoDayProject.membership_id,
        )
        .join(User, User.id == AcceleratorMembership.user_id)
        .join(Project, Project.id == AcceleratorDemoDayProject.project_id)
        .where(AcceleratorDemoDayProject.demo_day_id == demo_day.id)
        .order_by(
            AcceleratorDemoDayProject.rank.is_(None),
            AcceleratorDemoDayProject.rank,
            Project.name,
        )
    )).all()
    project_ids = [row.id for row, _, _, _ in project_rows]
    score_rows = []
    if project_ids:
        score_rows = (await db.execute(
            select(AcceleratorDemoDayScore, User)
            .join(User, User.id == AcceleratorDemoDayScore.expert_user_id)
            .where(AcceleratorDemoDayScore.demo_project_id.in_(project_ids))
            .order_by(AcceleratorDemoDayScore.submitted_at)
        )).all()
    scores_by_project: dict[int, list] = {}
    for score, expert in score_rows:
        scores_by_project.setdefault(score.demo_project_id, []).append((score, expert))
    projects = []
    own_projects = await resident_demo_project_ids(db, demo_day, viewer_id) if access_role == "resident" else set()
    from accelerator_demo_scoring import criteria_for_project, project_track, uses_raw_sum
    for row, membership, resident, project in project_rows:
        if access_role == "resident" and resident.id != viewer_id and project.id not in own_projects:
            continue
        evaluations = scores_by_project.get(row.id, [])
        average = (
            round(sum(float(score.normalized_score) for score, _ in evaluations) / len(evaluations), 2)
            if evaluations else None
        )
        visible_evaluations = []
        for score, expert in evaluations:
            if access_role in ("global_admin", "organizer") or (
                access_role == "expert" and score.expert_user_id == viewer_id
            ):
                visible_evaluations.append({
                    "id": score.id,
                    "expert": {"id": expert.id, "name": expert.name},
                    "scores": score.scores or {},
                    "normalized_score": float(score.normalized_score),
                    "comment": score.comment,
                    "recommendation": score.recommendation,
                    "submitted_at": score.submitted_at,
                })
        projects.append({
            "id": row.id,
            "membership_id": membership.id,
            "resident": {
                "id": resident.id,
                "name": resident.name,
                **({"email": resident.email} if access_role in ("global_admin", "organizer") else {}),
            },
            "project": {
                "id": project.id,
                "name": project.name,
                "readiness_index": project.readiness_index,
            },
            "can_edit_materials": access_role in ("global_admin", "organizer") or resident.id == viewer_id,
            "track": project_track(project),
            "criteria": criteria_for_project(demo_day, project),
            "max_score": sum(c["max_score"] for c in criteria_for_project(demo_day, project)) if uses_raw_sum(demo_day) else 100,
            "selection_reason": row.selection_reason,
            "pitch_title": row.pitch_title,
            "summary": row.summary,
            "presentation_url": row.presentation_url,
            "video_url": row.video_url,
            "attachments": row.attachments or [],
            "submitted_at": row.submitted_at,
            "evaluation_count": len(evaluations),
            "average_score": average if access_role in ("global_admin", "organizer") or demo_day.status == "finalized" else None,
            "score_adjustment": float(row.score_adjustment or 0) if access_role in ("global_admin", "organizer") else None,
            "manager_note": row.manager_note if access_role in ("global_admin", "organizer") else None,
            "outcome": row.outcome if access_role in ("global_admin", "organizer") or demo_day.status == "finalized" else None,
            "final_score": float(row.final_score) if row.final_score is not None and demo_day.status == "finalized" else None,
            "rank": row.rank if demo_day.status == "finalized" else None,
            "evaluations": visible_evaluations,
        })
    return {
        "id": demo_day.id,
        "cohort_id": demo_day.cohort_id,
        "title": demo_day.title,
        "description": demo_day.description,
        "starts_at": demo_day.starts_at,
        "criteria": demo_day.criteria or [],
        "criteria_by_track": (demo_day.evaluation_config or {}).get("criteria_by_track", {}),
        "scoring_method": (demo_day.evaluation_config or {}).get("method", "normalized_average"),
        "status": demo_day.status,
        "access_role": access_role,
        "experts": [{
            "id": assignment.id,
            "user_id": expert.id,
            "name": expert.name,
            **({"email": expert.email} if access_role in ("global_admin", "organizer") else {}),
        } for assignment, expert in expert_rows],
        "projects": projects,
        "finalized_at": demo_day.finalized_at,
        "created_at": demo_day.created_at,
    }


@router.get("/cohorts/{cohort_id}/demo-days")
async def list_cohort_demo_days(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_demo_day_module(db, cohort)
    if user.is_admin:
        access_role = "global_admin"
        query = select(AcceleratorDemoDay).where(AcceleratorDemoDay.cohort_id == cohort.id)
    elif await is_accelerator_organizer(db, user.id, cohort.accelerator_id):
        access_role = "organizer"
        query = select(AcceleratorDemoDay).where(AcceleratorDemoDay.cohort_id == cohort.id)
    else:
        access_role = "expert"
        query = (
            select(AcceleratorDemoDay)
            .join(
                AcceleratorDemoDayExpert,
                AcceleratorDemoDayExpert.demo_day_id == AcceleratorDemoDay.id,
            )
            .where(
                AcceleratorDemoDay.cohort_id == cohort.id,
                AcceleratorDemoDayExpert.user_id == user.id,
            )
        )
        allowed = (await db.execute(select(AcceleratorDemoDayExpert.id).join(
            AcceleratorDemoDay,
            AcceleratorDemoDay.id == AcceleratorDemoDayExpert.demo_day_id,
        ).where(
            AcceleratorDemoDay.cohort_id == cohort.id,
            AcceleratorDemoDayExpert.user_id == user.id,
        ).limit(1))).scalar_one_or_none()
        if allowed is None:
            raise HTTPException(status_code=403, detail="Нет доступа к демо-дню")
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        rows = (await db.execute(query.order_by(AcceleratorDemoDay.created_at.desc()))).scalars().all()
        return {
            "access_role": access_role,
            "demo_days": [await demo_day_dict(db, row, access_role, user.id) for row in rows],
        }
    return await cached_json(cohort.id, f"list_cohort_demo_days:user:{user.id}", snapshot)


@router.get("/memberships/{membership_id}/demo-days")
async def list_membership_demo_days(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.user_id != user.id or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Участие не найдено")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_demo_day_module(db, cohort)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        rows = (await db.execute(
            select(AcceleratorDemoDay)
            .join(
                AcceleratorDemoDayProject,
                AcceleratorDemoDayProject.demo_day_id == AcceleratorDemoDay.id,
            )
            .where(AcceleratorDemoDay.cohort_id == membership.cohort_id,
                   or_(AcceleratorDemoDayProject.membership_id == membership.id,
                       AcceleratorDemoDayProject.project_id == membership.project_id)
                   if membership.project_id else AcceleratorDemoDayProject.membership_id == membership.id)
            .order_by(AcceleratorDemoDay.created_at.desc())
        )).scalars().all()
        return {
            "access_role": "resident",
            "demo_days": [await demo_day_dict(db, row, "resident", user.id) for row in rows],
        }
    return await cached_snapshot(cohort.id, f"resident:list_membership_demo_days:membership:{membership_id}:user:{user.id}", snapshot)


@router.post("/cohorts/{cohort_id}/demo-days")
async def create_demo_day(
    cohort_id: int,
    payload: DemoDayCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_demo_day_module(db, cohort)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    row = AcceleratorDemoDay(
        cohort_id=cohort.id,
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        starts_at=payload.starts_at,
        criteria=[criterion.model_dump(mode="json") for criterion in payload.criteria],
        created_by_user_id=user.id,
    )
    db.add(row)
    await db.flush()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.created",
        target_type="demo_day", target_id=row.id,
        details={"title": row.title, "criteria_count": len(row.criteria)},
    )
    await db.commit()
    return await demo_day_dict(db, row, "global_admin" if user.is_admin else "organizer", user.id)


@router.get("/cohorts/{cohort_id}/demo-day-expert-candidates")
async def search_demo_day_expert_candidates(
    cohort_id: int,
    q: str = Query(min_length=2, max_length=200),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_demo_day_module(db, cohort)
    await require_cohort_manager(db, user, cohort)
    resident_ids = select(AcceleratorMembership.user_id).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
    )
    organizer_ids = select(AcceleratorStaff.user_id).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.role == "organizer",
    )
    search = f"%{q.strip()}%"
    rows = (await db.execute(select(User).where(
        User.is_active.is_(True),
        User.deleted_at.is_(None),
        User.id.not_in(resident_ids),
        User.id.not_in(organizer_ids),
        or_(User.name.ilike(search), User.email.ilike(search)),
    ).order_by(User.name, User.email).limit(20))).scalars().all()
    return [{"id": row.id, "name": row.name, "email": row.email} for row in rows]


@router.post("/demo-days/{demo_day_id}/experts")
async def assign_demo_day_expert(
    demo_day_id: int,
    payload: DemoDayExpertAssign,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    demo_day = await db.get(AcceleratorDemoDay, demo_day_id)
    if not demo_day:
        raise HTTPException(status_code=404, detail="Демо-день не найден")
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if demo_day.status == "finalized":
        raise HTTPException(status_code=409, detail="Финализированный демо-день нельзя изменить")
    expert = await db.get(User, payload.user_id)
    if not expert or not expert.is_active or expert.is_admin or expert.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Активный пользователь не найден")
    forbidden = (await db.execute(select(AcceleratorMembership.id).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == expert.id,
        AcceleratorMembership.role == "resident",
    ))).scalar_one_or_none()
    if forbidden is not None or await is_accelerator_organizer(db, expert.id, cohort.accelerator_id):
        raise HTTPException(status_code=409, detail="Резидент или организатор потока не может оценивать этот демо-день")
    existing = (await db.execute(select(AcceleratorDemoDayExpert).where(
        AcceleratorDemoDayExpert.demo_day_id == demo_day.id,
        AcceleratorDemoDayExpert.user_id == expert.id,
    ))).scalar_one_or_none()
    if existing:
        return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)
    assignment = AcceleratorDemoDayExpert(
        demo_day_id=demo_day.id,
        user_id=expert.id,
        invited_by_user_id=user.id,
    )
    db.add(assignment)
    await db.flush()
    notification = await enqueue_notification(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        recipient_email=expert.email, recipient_user_id=expert.id, event_type="demo_day_expert_invited",
        subject=f"Приглашение оценивать «{demo_day.title}»",
        body=f"Вы приглашены экспертом демо-дня.\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
        idempotency_key=f"demo-day-expert:{demo_day.id}:{expert.id}",
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.expert_assigned",
        target_type="user", target_id=expert.id,
        details={"demo_day_id": demo_day.id},
    )
    await db.commit()
    background_tasks.add_task(process_notification_event, notification.id)
    return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)


@router.delete("/demo-days/{demo_day_id}/experts/{expert_user_id}", status_code=204)
async def remove_demo_day_expert(
    demo_day_id: int,
    expert_user_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    demo_day = await db.get(AcceleratorDemoDay, demo_day_id)
    if not demo_day:
        raise HTTPException(status_code=404, detail="Демо-день не найден")
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if demo_day.status in ("scoring", "finalized"):
        raise HTTPException(status_code=409, detail="После начала оценивания состав экспертов зафиксирован")
    await db.execute(delete(AcceleratorDemoDayExpert).where(
        AcceleratorDemoDayExpert.demo_day_id == demo_day.id,
        AcceleratorDemoDayExpert.user_id == expert_user_id,
    ))
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.expert_removed",
        target_type="user", target_id=expert_user_id,
        details={"demo_day_id": demo_day.id},
    )
    await db.commit()
    return Response(status_code=204)


@router.post("/demo-days/{demo_day_id}/projects")
async def select_demo_day_project(
    demo_day_id: int,
    payload: DemoDayProjectSelect,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    demo_day = await db.get(AcceleratorDemoDay, demo_day_id)
    if not demo_day:
        raise HTTPException(status_code=404, detail="Демо-день не найден")
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if demo_day.status not in ("draft", "open"):
        raise HTTPException(status_code=409, detail="Отбор проектов уже завершён")
    membership = await db.get(AcceleratorMembership, payload.membership_id)
    if (
        not membership or membership.cohort_id != cohort.id
        or membership.role != "resident" or membership.status != "enrolled"
    ):
        raise HTTPException(status_code=404, detail="Зачисленный резидент не найден")
    if not membership.project_id:
        raise HTTPException(status_code=409, detail="У резидента нет паспорта проекта")
    completed_stage = (await db.execute(
        select(AcceleratorProgramStageProgress.id)
        .join(
            AcceleratorProgramStage,
            AcceleratorProgramStage.id == AcceleratorProgramStageProgress.stage_id,
        )
        .where(
            AcceleratorProgramStageProgress.membership_id == membership.id,
            AcceleratorProgramStage.cohort_id == cohort.id,
        ).limit(1)
    )).scalar_one_or_none()
    if completed_stage is None:
        raise HTTPException(status_code=409, detail="Для участия нужно завершить хотя бы один этап программы")
    existing = (await db.execute(select(AcceleratorDemoDayProject).where(
        AcceleratorDemoDayProject.demo_day_id == demo_day.id,
        AcceleratorDemoDayProject.membership_id == membership.id,
    ))).scalar_one_or_none()
    if existing:
        return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)
    project = await db.get(Project, membership.project_id)
    row = AcceleratorDemoDayProject(
        demo_day_id=demo_day.id,
        membership_id=membership.id,
        project_id=project.id,
        selected_by_user_id=user.id,
        selection_reason=(payload.selection_reason or "").strip() or None,
        pitch_title=project.name,
    )
    db.add(row)
    await db.flush()
    resident = await db.get(User, membership.user_id)
    notification = await enqueue_notification(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        recipient_email=resident.email, recipient_user_id=resident.id, event_type="demo_day_project_selected",
        subject=f"Проект отобран на «{demo_day.title}»",
        body=f"Подготовьте презентацию и материалы проекта.\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
        idempotency_key=f"demo-day-project:{demo_day.id}:{membership.id}",
    )
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.project_selected",
        target_type="demo_day_project", target_id=row.id,
        details={"demo_day_id": demo_day.id, "membership_id": membership.id},
    )
    await db.commit()
    background_tasks.add_task(process_notification_event, notification.id)
    return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)


@router.delete("/demo-day-projects/{demo_project_id}", status_code=204)
async def remove_demo_day_project(
    demo_project_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = await db.get(AcceleratorDemoDayProject, demo_project_id)
    if not row:
        raise HTTPException(status_code=404, detail="Проект демо-дня не найден")
    demo_day = await db.get(AcceleratorDemoDay, row.demo_day_id)
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if demo_day.status not in ("draft", "open"):
        raise HTTPException(status_code=409, detail="После начала оценивания отбор зафиксирован")
    await db.delete(row)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.project_removed",
        target_type="demo_day_project", target_id=demo_project_id,
        details={"demo_day_id": demo_day.id},
    )
    await db.commit()
    return Response(status_code=204)


@router.patch("/demo-day-projects/{demo_project_id}/materials")
async def update_demo_day_materials(
    demo_project_id: int,
    payload: DemoDayMaterialsUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = await db.get(AcceleratorDemoDayProject, demo_project_id)
    if not row:
        raise HTTPException(status_code=404, detail="Проект демо-дня не найден")
    demo_day = await db.get(AcceleratorDemoDay, row.demo_day_id)
    cohort, access_role = await demo_day_access(db, demo_day, user)
    require_mutable_cohort(cohort)
    membership = await db.get(AcceleratorMembership, row.membership_id)
    if access_role == "resident" and membership.user_id != user.id:
        raise HTTPException(status_code=403, detail="Можно менять только материалы своего проекта")
    if access_role == "expert":
        raise HTTPException(status_code=403, detail="Эксперт не меняет материалы проекта")
    if demo_day.status != "open":
        raise HTTPException(status_code=409, detail="Материалы принимаются только на открытом демо-дне")
    row.pitch_title = payload.pitch_title.strip()
    row.summary = payload.summary.strip()
    row.presentation_url = payload.presentation_url
    row.video_url = payload.video_url
    row.attachments = payload.attachments
    row.submitted_at = datetime.utcnow()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.materials_submitted",
        target_type="demo_day_project", target_id=row.id,
        details={"demo_day_id": demo_day.id, "membership_id": membership.id},
    )
    notification_ids = []
    if access_role == "resident":
        organizers = (await db.execute(
            select(User)
            .join(AcceleratorStaff, AcceleratorStaff.user_id == User.id)
            .where(
                AcceleratorStaff.accelerator_id == cohort.accelerator_id,
                AcceleratorStaff.role == "organizer",
            )
        )).scalars().all()
        for organizer in organizers:
            notification = await enqueue_notification(
                db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
                recipient_email=organizer.email, recipient_user_id=organizer.id, event_type="demo_day_materials_submitted",
                subject=f"Материалы готовы: {row.pitch_title}",
                body=f"Резидент отправил презентацию для демо-дня «{demo_day.title}».",
                idempotency_key=f"demo-day-materials:{row.id}:{row.submitted_at.isoformat()}:{organizer.id}",
            )
            notification_ids.append(notification.id)
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return await demo_day_dict(db, demo_day, access_role, user.id)


@router.patch("/demo-day-projects/{demo_project_id}/decision")
async def update_demo_day_project_decision(
    demo_project_id: int,
    payload: DemoDayProjectDecision,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    row = await db.get(AcceleratorDemoDayProject, demo_project_id)
    if not row:
        raise HTTPException(status_code=404, detail="Проект демо-дня не найден")
    demo_day = await db.get(AcceleratorDemoDay, row.demo_day_id)
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if demo_day.status == "finalized":
        raise HTTPException(status_code=409, detail="Результаты уже финализированы")
    from accelerator_demo_scoring import uses_raw_sum
    if uses_raw_sum(demo_day) and payload.score_adjustment != 0:
        raise HTTPException(422, "Итог формируется только из пяти критериев эксперта")
    row.score_adjustment = payload.score_adjustment
    row.manager_note = (payload.manager_note or "").strip() or None
    row.outcome = payload.outcome
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.decision_updated",
        target_type="demo_day_project", target_id=row.id,
        details={
            "demo_day_id": demo_day.id,
            "score_adjustment": payload.score_adjustment,
            "outcome": payload.outcome,
        },
    )
    await db.commit()
    return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)


@router.put("/demo-day-projects/{demo_project_id}/score")
async def upsert_demo_day_score(
    demo_project_id: int,
    payload: DemoDayScoreUpsert,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    project_row = await db.get(AcceleratorDemoDayProject, demo_project_id)
    if not project_row:
        raise HTTPException(status_code=404, detail="Проект демо-дня не найден")
    demo_day = (await db.execute(select(AcceleratorDemoDay).where(AcceleratorDemoDay.id == project_row.demo_day_id).with_for_update())).scalar_one()
    cohort, access_role = await demo_day_access(db, demo_day, user)
    require_mutable_cohort(cohort)
    if access_role != "expert":
        raise HTTPException(status_code=403, detail="Проекты оценивают приглашённые эксперты")
    if demo_day.status != "scoring":
        raise HTTPException(status_code=409, detail="Оценивание сейчас закрыто")
    from accelerator_demo_scoring import criteria_for_project, uses_raw_sum, raw_score
    project = await db.get(Project, project_row.project_id)
    criteria = criteria_for_project(demo_day, project)
    if uses_raw_sum(demo_day):
        await db.execute(select(AcceleratorDemoDayProject).where(AcceleratorDemoDayProject.id == project_row.id).with_for_update())
        other = (await db.execute(select(AcceleratorDemoDayScore.id).where(
            AcceleratorDemoDayScore.demo_project_id == project_row.id,
            AcceleratorDemoDayScore.expert_user_id != user.id,
        ))).first()
        if other:
            raise HTTPException(409, "Проект уже оценён другим экспертом")
        normalized = raw_score(criteria, payload.scores)
    else:
        normalized = demo_normalized_score(criteria, payload.scores)
    score = (await db.execute(select(AcceleratorDemoDayScore).where(
        AcceleratorDemoDayScore.demo_project_id == project_row.id,
        AcceleratorDemoDayScore.expert_user_id == user.id,
    ).with_for_update())).scalar_one_or_none()
    if not score:
        score = AcceleratorDemoDayScore(
            demo_project_id=project_row.id,
            expert_user_id=user.id,
            scores=payload.scores,
            normalized_score=normalized,
            recommendation=payload.recommendation,
        )
        db.add(score)
    score.scores = payload.scores
    score.normalized_score = normalized
    score.comment = (payload.comment or "").strip() or None
    score.recommendation = payload.recommendation
    score.submitted_at = datetime.utcnow()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.score_submitted",
        target_type="demo_day_project", target_id=project_row.id,
        details={"demo_day_id": demo_day.id, "normalized_score": normalized},
    )
    await db.commit()
    return await demo_day_dict(db, demo_day, "expert", user.id)


@router.patch("/demo-days/{demo_day_id}/status")
async def update_demo_day_status(
    demo_day_id: int,
    payload: DemoDayStatusUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    demo_day = (await db.execute(select(AcceleratorDemoDay).where(
        AcceleratorDemoDay.id == demo_day_id
    ).with_for_update())).scalar_one_or_none()
    if not demo_day:
        raise HTTPException(status_code=404, detail="Демо-день не найден")
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    if payload.status == demo_day.status:
        return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)
    allowed = {"draft": {"open"}, "open": {"scoring"}, "scoring": {"finalized"}, "finalized": set()}
    if payload.status not in allowed.get(demo_day.status, set()):
        raise HTTPException(status_code=409, detail="Недопустимый переход статуса демо-дня")
    projects = (await db.execute(select(AcceleratorDemoDayProject).where(
        AcceleratorDemoDayProject.demo_day_id == demo_day.id
    ))).scalars().all()
    if payload.status in ("open", "scoring", "finalized") and not projects:
        raise HTTPException(status_code=409, detail="Сначала отберите хотя бы один проект")
    if payload.status == "scoring":
        expert_count = (await db.execute(select(func.count(AcceleratorDemoDayExpert.id)).where(
            AcceleratorDemoDayExpert.demo_day_id == demo_day.id
        ))).scalar_one()
        if not expert_count:
            raise HTTPException(status_code=409, detail="Пригласите хотя бы одного эксперта")
        missing = [row.id for row in projects if not row.submitted_at or not row.presentation_url]
        if missing:
            raise HTTPException(status_code=409, detail="Не все проекты отправили презентации")
    if payload.status == "finalized":
        score_counts = dict((await db.execute(
            select(
                AcceleratorDemoDayScore.demo_project_id,
                func.count(AcceleratorDemoDayScore.id),
            ).where(
                AcceleratorDemoDayScore.demo_project_id.in_([row.id for row in projects])
            ).group_by(AcceleratorDemoDayScore.demo_project_id)
        )).all()) if projects else {}
        if any(score_counts.get(row.id, 0) == 0 for row in projects):
            raise HTTPException(status_code=409, detail="Каждый проект должен получить хотя бы одну оценку")
        scores = (await db.execute(select(AcceleratorDemoDayScore).where(
            AcceleratorDemoDayScore.demo_project_id.in_([row.id for row in projects])
        ))).scalars().all()
        by_project: dict[int, list[float]] = {}
        for score in scores:
            by_project.setdefault(score.demo_project_id, []).append(float(score.normalized_score))
        for row in projects:
            from accelerator_demo_scoring import uses_raw_sum
            if uses_raw_sum(demo_day):
                if len(by_project[row.id]) != 1:
                    raise HTTPException(409, "Для проекта требуется ровно одна оценка эксперта")
                row.final_score = by_project[row.id][0]
            else:
                average = sum(by_project[row.id]) / len(by_project[row.id])
                row.final_score = round(max(0, min(100, average + float(row.score_adjustment or 0))), 2)
        ranked = sorted(projects, key=lambda row: (-float(row.final_score), row.id))
        for rank, row in enumerate(ranked, start=1):
            row.rank = rank
        demo_day.finalized_at = datetime.utcnow()
        demo_day.finalized_by_user_id = user.id
    previous = demo_day.status
    demo_day.status = payload.status
    recipients: dict[int, User] = {}
    if payload.status == "scoring":
        expert_users = (await db.execute(
            select(User)
            .join(AcceleratorDemoDayExpert, AcceleratorDemoDayExpert.user_id == User.id)
            .where(AcceleratorDemoDayExpert.demo_day_id == demo_day.id)
        )).scalars().all()
        recipients.update({person.id: person for person in expert_users})
    elif payload.status == "finalized":
        resident_users = (await db.execute(
            select(User)
            .join(AcceleratorMembership, AcceleratorMembership.user_id == User.id)
            .join(
                AcceleratorDemoDayProject,
                AcceleratorDemoDayProject.membership_id == AcceleratorMembership.id,
            )
            .where(AcceleratorDemoDayProject.demo_day_id == demo_day.id)
        )).scalars().all()
        recipients.update({person.id: person for person in resident_users})
    notification_ids = []
    for recipient in recipients.values():
        notification = await enqueue_notification(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id,
            event_type=f"demo_day_{payload.status}",
            subject=(
                f"Открыто оценивание «{demo_day.title}»"
                if payload.status == "scoring" else f"Опубликованы результаты «{demo_day.title}»"
            ),
            body=f"Откройте рабочее пространство акселератора: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator",
            idempotency_key=f"demo-day-status:{demo_day.id}:{payload.status}:{recipient.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="demo_day.status_changed",
        target_type="demo_day", target_id=demo_day.id,
        details={"from": previous, "to": payload.status},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)


@router.get("/demo-days/{demo_day_id}/export")
async def export_demo_day(
    demo_day_id: int,
    format: str = Query(default="csv", pattern="^(csv|json)$"),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    demo_day = await db.get(AcceleratorDemoDay, demo_day_id)
    if not demo_day:
        raise HTTPException(status_code=404, detail="Демо-день не найден")
    cohort, _ = await demo_day_access(db, demo_day, user)
    await require_cohort_manager(db, user, cohort)
    if demo_day.status != "finalized":
        raise HTTPException(status_code=409, detail="Экспорт доступен после финализации результатов")
    data = await demo_day_dict(db, demo_day, "global_admin" if user.is_admin else "organizer", user.id)
    if format == "csv":
        outcome_labels = {
            "winner": "Победитель",
            "finalist": "Финалист",
            "participant": "Участник",
        }
        csv_rows = [[
            "Место", "Проект", "Резидент", "Итоговая оценка", "Оценка эксперта" if (demo_day.evaluation_config or {}).get("method") == "raw_sum" else "Средняя оценка экспертов",
            "Корректировка организатора", "Результат", "Презентация", "Видео",
        ]]
        for project in data["projects"]:
            csv_rows.append([
                project["rank"], project["project"]["name"], project["resident"]["name"],
                project["final_score"], project["average_score"], project["score_adjustment"],
                outcome_labels.get(project["outcome"], project["outcome"]),
                project["presentation_url"], project["video_url"],
            ])
        return Response(
            content=csv_content(csv_rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{csv_filename(f"demo-day-{demo_day.id}-results")}"'},
        )
    cards = []
    for project_data in data["projects"]:
        project = await db.get(Project, project_data["project"]["id"])
        cards.append({
            **project_data,
            "passport": project.passport or {},
        })
    content = json.dumps({
        "demo_day": {
            "id": demo_day.id,
            "title": demo_day.title,
            "criteria": demo_day.criteria or [],
            "finalized_at": demo_day.finalized_at.isoformat() if demo_day.finalized_at else None,
        },
        "project_cards": cards,
    }, ensure_ascii=False, default=str, indent=2)
    return Response(
        content=content,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="demo-day-{demo_day.id}-project-cards.json"'},
    )


def match_profile_dict(profile: AcceleratorMatchProfile, person: User, active_matches: int = 0) -> dict:
    return {
        "id": profile.id,
        "cohort_id": profile.cohort_id,
        "user_id": profile.user_id,
        "membership_id": profile.membership_id,
        "role": profile.role,
        "name": person.name,
        "email": person.email,
        "bio": profile.bio,
        "expertise": profile.expertise or [],
        "needs": profile.needs or [],
        "industries": profile.industries or [],
        "goals": profile.goals or [],
        "preferred_formats": profile.preferred_formats or [],
        "max_matches": profile.max_matches,
        "active": profile.active,
        "active_matches": active_matches,
        "updated_at": profile.updated_at,
    }


def apply_match_profile_data(
    profile: AcceleratorMatchProfile, payload: MatchProfileData, actor_user_id: int
) -> None:
    profile.bio = payload.bio
    profile.expertise = payload.expertise
    profile.needs = payload.needs
    profile.industries = payload.industries
    profile.goals = payload.goals
    profile.preferred_formats = payload.preferred_formats
    profile.max_matches = payload.max_matches
    profile.active = payload.active
    profile.updated_by_user_id = actor_user_id


def normalized_tag_set(values: list[str] | None) -> set[str]:
    return {" ".join(value.casefold().split()) for value in (values or []) if value.strip()}


def calculate_match_score(
    resident_profile: AcceleratorMatchProfile, counterpart: AcceleratorMatchProfile
) -> tuple[int, list[str]]:
    needs = normalized_tag_set(resident_profile.needs)
    expertise = normalized_tag_set(counterpart.expertise)
    shared_needs = needs & expertise
    resident_industries = normalized_tag_set(resident_profile.industries)
    shared_industries = resident_industries & normalized_tag_set(counterpart.industries)
    resident_goals = normalized_tag_set(resident_profile.goals)
    shared_goals = resident_goals & (expertise | normalized_tag_set(counterpart.goals))
    shared_formats = normalized_tag_set(resident_profile.preferred_formats) & normalized_tag_set(
        counterpart.preferred_formats
    )
    score = 10
    reasons: list[str] = []
    if needs:
        score += round(55 * len(shared_needs) / len(needs))
    elif expertise:
        score += 15
    if shared_needs:
        reasons.append("Закрывает запросы: " + ", ".join(sorted(shared_needs)[:3]))
    if shared_industries:
        score += 20
        reasons.append("Опыт в отрасли: " + ", ".join(sorted(shared_industries)[:2]))
    if shared_goals:
        score += 10
        reasons.append("Совпадают цели и компетенции")
    if shared_formats:
        score += 5
        reasons.append("Подходит формат взаимодействия")
    if not reasons:
        reasons.append("Общий кандидат из пула потока")
    return min(100, score), reasons


async def match_profile_relationship_count(
    db: AsyncSession, profile: AcceleratorMatchProfile
) -> int:
    conditions = [AcceleratorMatch.counterpart_profile_id == profile.id]
    if profile.membership_id:
        conditions.append(AcceleratorMatch.resident_membership_id == profile.membership_id)
    return int((await db.execute(select(func.count(AcceleratorMatch.id)).where(
        AcceleratorMatch.status == "active", or_(*conditions)
    ))).scalar_one() or 0)


async def get_match_profile_or_404(db: AsyncSession, profile_id: int) -> AcceleratorMatchProfile:
    profile = await db.get(AcceleratorMatchProfile, profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Профиль матчмейкинга не найден")
    return profile


async def require_matchmaking_person_access(
    db: AsyncSession, user: User, cohort: AcceleratorCohort
) -> str:
    if user.is_admin:
        return "global_admin"
    if await is_accelerator_organizer(db, user.id, cohort.accelerator_id):
        return "organizer"
    resident = (await db.execute(select(AcceleratorMembership.id).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == user.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status == "enrolled",
    ))).scalar_one_or_none()
    if resident is not None:
        return "resident"
    role = (await db.execute(
        select(AcceleratorMatchProfile.role)
        .join(AcceleratorMatch, AcceleratorMatch.counterpart_profile_id == AcceleratorMatchProfile.id)
        .where(
            AcceleratorMatch.cohort_id == cohort.id,
            AcceleratorMatch.status == "active",
            AcceleratorMatchProfile.user_id == user.id,
        )
        .limit(1)
    )).scalar_one_or_none()
    if role in ("tracker", "expert"):
        return role
    raise HTTPException(status_code=403, detail="Нет доступа к матчмейкингу этого потока")


async def matchmaking_match_dict(db: AsyncSession, match: AcceleratorMatch) -> dict:
    membership = await db.get(AcceleratorMembership, match.resident_membership_id)
    resident = await db.get(User, membership.user_id) if membership else None
    profile = await db.get(AcceleratorMatchProfile, match.counterpart_profile_id)
    counterpart = await db.get(User, profile.user_id) if profile else None
    return {
        "id": match.id,
        "cohort_id": match.cohort_id,
        "resident": {
            "membership_id": membership.id,
            "user_id": resident.id,
            "name": resident.name,
            "email": resident.email,
        } if membership and resident else None,
        "counterpart": match_profile_dict(
            profile, counterpart, await match_profile_relationship_count(db, profile)
        ) if profile and counterpart else None,
        "counterpart_role": match.counterpart_role,
        "score": match.score,
        "reasons": match.reasons or [],
        "status": match.status,
        "created_at": match.created_at,
        "ended_at": match.ended_at,
    }


@router.get("/cohorts/{cohort_id}/matchmaking/candidates")
async def search_matchmaking_candidates(
    cohort_id: int,
    role: str = Query(pattern="^(tracker|expert)$"),
    q: str = Query(min_length=2, max_length=200),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_matchmaking_module(db, cohort)
    search = f"%{q.strip()}%"
    existing_ids = select(AcceleratorMatchProfile.user_id).where(
        AcceleratorMatchProfile.cohort_id == cohort.id,
        AcceleratorMatchProfile.role == role,
    )
    organizer_ids = select(AcceleratorStaff.user_id).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.role == "organizer",
    )
    resident_ids = select(AcceleratorMembership.user_id).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
    )
    rows = (await db.execute(select(User).where(
        User.is_active.is_(True), User.deleted_at.is_(None),
        User.id.not_in(existing_ids), User.id.not_in(organizer_ids), User.id.not_in(resident_ids),
        or_(User.name.ilike(search), User.email.ilike(search)),
    ).order_by(User.name, User.email).limit(20))).scalars().all()
    return [{"id": row.id, "name": row.name, "email": row.email} for row in rows]


@router.get("/cohorts/{cohort_id}/expert")
async def get_cohort_expert(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_reader(db, user, cohort)
    await require_matchmaking_module(db, cohort)
    expert = await db.get(User, cohort.expert_user_id) if cohort.expert_user_id else None
    return {"user_id": expert.id, "name": expert.name, "email": expert.email} if expert else None


@router.put("/cohorts/{cohort_id}/expert")
async def assign_cohort_expert(
    cohort_id: int,
    payload: CohortExpertAssign,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = (await db.execute(select(AcceleratorCohort).where(
        AcceleratorCohort.id == cohort_id
    ).with_for_update())).scalar_one_or_none()
    if not cohort:
        raise HTTPException(status_code=404, detail="Поток не найден")
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_matchmaking_module(db, cohort)
    profile = (await db.execute(select(AcceleratorMatchProfile).where(
        AcceleratorMatchProfile.cohort_id == cohort.id,
        AcceleratorMatchProfile.user_id == payload.user_id,
        AcceleratorMatchProfile.role == "expert",
        AcceleratorMatchProfile.active.is_(True),
    ))).scalar_one_or_none()
    expert = await db.get(User, payload.user_id)
    if not profile or not expert or not expert.is_active or expert.deleted_at is not None:
        raise HTTPException(status_code=422, detail="Сначала добавьте эксперта в пул этого потока")
    previous_expert_user_id = cohort.expert_user_id
    cohort.expert_user_id = expert.id
    add_audit(db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id, actor_user_id=user.id,
              action="cohort.expert_assigned", target_type="cohort", target_id=cohort.id,
              details={
                  "expert_user_id": expert.id,
                  "previous_expert_user_id": previous_expert_user_id,
              })
    await db.commit()
    return {"user_id": expert.id, "name": expert.name, "email": expert.email}


@router.get("/cohorts/{cohort_id}/matchmaking/profiles")
async def list_matchmaking_profiles(
    cohort_id: int,
    role: str | None = Query(default=None, pattern="^(resident|tracker|expert)$"),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_matchmaking_module(db, cohort)
    query = select(AcceleratorMatchProfile, User).join(
        User, User.id == AcceleratorMatchProfile.user_id
    ).where(AcceleratorMatchProfile.cohort_id == cohort.id)
    if role:
        query = query.where(AcceleratorMatchProfile.role == role)
    rows = (await db.execute(query.order_by(
        AcceleratorMatchProfile.role, User.name
    ))).all()
    return [match_profile_dict(profile, person, await match_profile_relationship_count(db, profile))
            for profile, person in rows]


@router.post("/cohorts/{cohort_id}/matchmaking/profiles")
async def create_matchmaking_pool_profile(
    cohort_id: int,
    payload: MatchPoolProfileCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_matchmaking_module(db, cohort)
    person = await db.get(User, payload.user_id)
    if not person or not person.is_active or person.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Активный пользователь не найден")
    if await is_accelerator_organizer(db, person.id, cohort.accelerator_id):
        raise HTTPException(status_code=409, detail="Организатора нельзя добавить в пул")
    resident_membership = (await db.execute(select(AcceleratorMembership.id).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == person.id,
        AcceleratorMembership.role == "resident",
    ))).scalar_one_or_none()
    if resident_membership is not None:
        raise HTTPException(status_code=409, detail="Резидент уже участвует в подборе как резидент")
    existing = (await db.execute(select(AcceleratorMatchProfile.id).where(
        AcceleratorMatchProfile.cohort_id == cohort.id,
        AcceleratorMatchProfile.user_id == person.id,
        AcceleratorMatchProfile.role == payload.role,
    ))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="Пользователь уже добавлен в этот пул")
    profile = AcceleratorMatchProfile(
        cohort_id=cohort.id, user_id=person.id, role=payload.role,
        created_by_user_id=user.id, updated_by_user_id=user.id,
    )
    apply_match_profile_data(profile, payload, user.id)
    db.add(profile)
    await db.flush()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="matchmaking.profile_created",
        target_type="match_profile", target_id=profile.id,
        details={"role": profile.role, "user_id": profile.user_id},
    )
    await db.commit()
    return match_profile_dict(profile, person)


@router.put("/matchmaking/profiles/{profile_id}")
async def update_matchmaking_profile(
    profile_id: int,
    payload: MatchProfileData,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    profile = await get_match_profile_or_404(db, profile_id)
    cohort = await get_cohort_or_404(db, profile.cohort_id)
    await require_matchmaking_module(db, cohort)
    manager = user.is_admin or await is_accelerator_organizer(db, user.id, cohort.accelerator_id)
    if not manager and profile.user_id != user.id:
        raise HTTPException(status_code=403, detail="Можно менять только свой профиль")
    if not manager and payload.active != profile.active:
        raise HTTPException(status_code=403, detail="Статус профиля меняет организатор")
    require_mutable_cohort(cohort)
    apply_match_profile_data(profile, payload, user.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="matchmaking.profile_updated",
        target_type="match_profile", target_id=profile.id,
    )
    await db.commit()
    person = await db.get(User, profile.user_id)
    return match_profile_dict(profile, person, await match_profile_relationship_count(db, profile))


@router.get("/memberships/{membership_id}/match-profile")
async def get_resident_match_profile(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_matchmaking_module(db, cohort)
    manager = user.is_admin or await is_accelerator_organizer(db, user.id, cohort.accelerator_id)
    if not manager and membership.user_id != user.id:
        raise HTTPException(status_code=403, detail="Нет доступа к профилю резидента")
    row = (await db.execute(
        select(AcceleratorMatchProfile, User)
        .join(User, User.id == AcceleratorMatchProfile.user_id)
        .where(AcceleratorMatchProfile.membership_id == membership.id)
    )).one_or_none()
    if not row:
        return None
    profile, person = row
    return match_profile_dict(profile, person, await match_profile_relationship_count(db, profile))


@router.put("/memberships/{membership_id}/match-profile")
async def upsert_resident_match_profile(
    membership_id: int,
    payload: MatchProfileData,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident" or membership.status != "enrolled":
        raise HTTPException(status_code=404, detail="Активный резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_matchmaking_module(db, cohort)
    manager = user.is_admin or await is_accelerator_organizer(db, user.id, cohort.accelerator_id)
    if not manager and membership.user_id != user.id:
        raise HTTPException(status_code=403, detail="Можно менять только свой профиль")
    require_mutable_cohort(cohort)
    profile = (await db.execute(select(AcceleratorMatchProfile).where(
        AcceleratorMatchProfile.membership_id == membership.id
    ).with_for_update())).scalar_one_or_none()
    if not profile:
        profile = AcceleratorMatchProfile(
            cohort_id=cohort.id, user_id=membership.user_id, membership_id=membership.id,
            role="resident", created_by_user_id=user.id, updated_by_user_id=user.id,
        )
        db.add(profile)
    apply_match_profile_data(profile, payload, user.id)
    await db.flush()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="matchmaking.resident_profile_upserted",
        target_type="match_profile", target_id=profile.id,
        details={"membership_id": membership.id},
    )
    await db.commit()
    person = await db.get(User, membership.user_id)
    return match_profile_dict(profile, person, await match_profile_relationship_count(db, profile))


@router.get("/memberships/{membership_id}/matchmaking/recommendations")
async def matchmaking_recommendations(
    membership_id: int,
    role: str = Query(default="expert", pattern="^(resident|tracker|expert)$"),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident" or membership.status != "enrolled":
        raise HTTPException(status_code=404, detail="Активный резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_matchmaking_module(db, cohort)
    manager = user.is_admin or await is_accelerator_organizer(db, user.id, cohort.accelerator_id)
    if not manager and membership.user_id != user.id:
        raise HTTPException(status_code=403, detail="Нет доступа к рекомендациям")
    resident_profile = (await db.execute(select(AcceleratorMatchProfile).where(
        AcceleratorMatchProfile.membership_id == membership.id,
        AcceleratorMatchProfile.active.is_(True),
    ))).scalar_one_or_none()
    if not resident_profile:
        raise HTTPException(status_code=409, detail="Сначала заполните профиль матчмейкинга резидента")
    query = (
        select(AcceleratorMatchProfile, User)
        .join(User, User.id == AcceleratorMatchProfile.user_id)
        .where(
            AcceleratorMatchProfile.cohort_id == cohort.id,
            AcceleratorMatchProfile.role == role,
            AcceleratorMatchProfile.active.is_(True),
            AcceleratorMatchProfile.user_id != membership.user_id,
        )
    )
    if role == "resident":
        query = query.join(
            AcceleratorMembership, AcceleratorMembership.id == AcceleratorMatchProfile.membership_id
        ).where(AcceleratorMembership.status == "enrolled")
    candidates = []
    for profile, person in (await db.execute(query)).all():
        active_count = await match_profile_relationship_count(db, profile)
        if active_count >= profile.max_matches:
            continue
        score, reasons = calculate_match_score(resident_profile, profile)
        existing_status = (await db.execute(select(AcceleratorMatch.status).where(
            AcceleratorMatch.resident_membership_id == membership.id,
            AcceleratorMatch.counterpart_profile_id == profile.id,
        ))).scalar_one_or_none()
        data = match_profile_dict(profile, person, active_count)
        if not manager:
            data.pop("email", None)
        candidates.append({"profile": data, "score": score, "reasons": reasons,
                           "existing_status": existing_status})
    return sorted(candidates, key=lambda row: (-row["score"], row["profile"]["name"]))


async def ensure_tracker_match_assignment(
    db: AsyncSession,
    cohort: AcceleratorCohort,
    match: AcceleratorMatch,
    profile: AcceleratorMatchProfile,
    actor_user_id: int,
) -> None:
    staff = (await db.execute(select(AcceleratorStaff).where(
        AcceleratorStaff.accelerator_id == cohort.accelerator_id,
        AcceleratorStaff.user_id == profile.user_id,
    ))).scalar_one_or_none()
    if staff and staff.role != "tracker":
        raise HTTPException(status_code=409, detail="Кандидат уже назначен организатором")
    if not staff:
        db.add(AcceleratorStaff(
            accelerator_id=cohort.accelerator_id, user_id=profile.user_id,
            role="tracker", created_by_user_id=actor_user_id,
        ))
    assignment = (await db.execute(select(AcceleratorTrackerAssignment).where(
        AcceleratorTrackerAssignment.tracker_user_id == profile.user_id,
        AcceleratorTrackerAssignment.membership_id == match.resident_membership_id,
    ))).scalar_one_or_none()
    if not assignment:
        assignment = AcceleratorTrackerAssignment(
            tracker_user_id=profile.user_id, membership_id=match.resident_membership_id,
            assigned_by_user_id=actor_user_id,
        )
        db.add(assignment)
        await db.flush()
        match.tracker_assignment_id = assignment.id


@router.post("/memberships/{membership_id}/matches")
async def create_accelerator_match(
    membership_id: int,
    payload: MatchCreate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident" or membership.status != "enrolled":
        raise HTTPException(status_code=404, detail="Активный резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_matchmaking_module(db, cohort)
    profile = await get_match_profile_or_404(db, payload.counterpart_profile_id)
    if profile.cohort_id != cohort.id or not profile.active or profile.user_id == membership.user_id:
        raise HTTPException(status_code=422, detail="Кандидат недоступен для этого резидента")
    if profile.role == "resident":
        peer = await db.get(AcceleratorMembership, profile.membership_id)
        if not peer or peer.status != "enrolled":
            raise HTTPException(status_code=422, detail="Резидент-кандидат не активен")
    active_count = await match_profile_relationship_count(db, profile)
    existing = (await db.execute(select(AcceleratorMatch).where(
        AcceleratorMatch.resident_membership_id == membership.id,
        AcceleratorMatch.counterpart_profile_id == profile.id,
    ).with_for_update())).scalar_one_or_none()
    if existing and existing.status == "active":
        raise HTTPException(status_code=409, detail="Связка уже подтверждена")
    if active_count >= profile.max_matches:
        raise HTTPException(status_code=409, detail="У кандидата закончились свободные слоты")
    resident_profile = (await db.execute(select(AcceleratorMatchProfile).where(
        AcceleratorMatchProfile.membership_id == membership.id,
        AcceleratorMatchProfile.active.is_(True),
    ))).scalar_one_or_none()
    if not resident_profile:
        raise HTTPException(status_code=409, detail="Сначала заполните профиль резидента")
    if await match_profile_relationship_count(db, resident_profile) >= resident_profile.max_matches:
        raise HTTPException(status_code=409, detail="У резидента закончились свободные слоты")
    if profile.role == "resident":
        reverse_match = (await db.execute(select(AcceleratorMatch.id).where(
            AcceleratorMatch.resident_membership_id == profile.membership_id,
            AcceleratorMatch.counterpart_profile_id == resident_profile.id,
            AcceleratorMatch.status == "active",
        ))).scalar_one_or_none()
        if reverse_match is not None:
            raise HTTPException(status_code=409, detail="Связка между резидентами уже подтверждена")
    score, reasons = calculate_match_score(resident_profile, profile)
    match = existing or AcceleratorMatch(
        cohort_id=cohort.id, resident_membership_id=membership.id,
        counterpart_profile_id=profile.id, counterpart_role=profile.role,
        created_by_user_id=user.id,
    )
    if not existing:
        db.add(match)
    match.status = "active"
    match.score = score
    match.reasons = reasons
    match.ended_at = None
    match.ended_by_user_id = None
    if profile.role == "tracker":
        await ensure_tracker_match_assignment(db, cohort, match, profile, user.id)
    await db.flush()
    resident = await db.get(User, membership.user_id)
    counterpart = await db.get(User, profile.user_id)
    notification_ids = []
    for recipient, other_name in ((resident, counterpart.name), (counterpart, resident.name)):
        notification = await enqueue_notification(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id, event_type="matchmaking_match_created",
            audience="resident" if resident and recipient.id == resident.id else "staff",
            subject="Новая связка в акселераторе",
            body=(f"Для вас подтверждена связка с {other_name}."
                  f"\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator"),
            idempotency_key=f"match-created:{match.id}:{match.updated_at.isoformat()}:{recipient.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="matchmaking.match_created",
        target_type="match", target_id=match.id,
        details={"membership_id": membership.id, "counterpart_profile_id": profile.id,
                 "role": profile.role, "score": score},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return await matchmaking_match_dict(db, match)


@router.get("/cohorts/{cohort_id}/matches")
async def list_accelerator_matches(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    await require_matchmaking_module(db, cohort)
    rows = (await db.execute(select(AcceleratorMatch).where(
        AcceleratorMatch.cohort_id == cohort.id
    ).order_by(AcceleratorMatch.status, AcceleratorMatch.created_at.desc()))).scalars().all()
    return [await matchmaking_match_dict(db, row) for row in rows]


@router.get("/cohorts/{cohort_id}/matchmaking/me")
async def my_accelerator_matches(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_matchmaking_module(db, cohort)
    access_role = await require_matchmaking_person_access(db, user, cohort)
    profiles = (await db.execute(select(AcceleratorMatchProfile).where(
        AcceleratorMatchProfile.cohort_id == cohort.id,
        AcceleratorMatchProfile.user_id == user.id,
    ))).scalars().all()
    own_membership_ids = set((await db.execute(select(AcceleratorMembership.id).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.user_id == user.id,
    ))).scalars().all())
    own_profile_ids = {profile.id for profile in profiles}
    query = select(AcceleratorMatch).where(AcceleratorMatch.cohort_id == cohort.id)
    if access_role not in ("global_admin", "organizer"):
        query = query.where(or_(
            AcceleratorMatch.resident_membership_id.in_(own_membership_ids),
            AcceleratorMatch.counterpart_profile_id.in_(own_profile_ids),
        ))
    matches = (await db.execute(query.order_by(
        AcceleratorMatch.status, AcceleratorMatch.created_at.desc()
    ))).scalars().all()
    return {
        "access_role": access_role,
        "profiles": [match_profile_dict(profile, user, await match_profile_relationship_count(db, profile))
                     for profile in profiles],
        "matches": [await matchmaking_match_dict(db, row) for row in matches],
    }


@router.patch("/matches/{match_id}")
async def update_accelerator_match(
    match_id: int,
    payload: MatchStatusUpdate,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    match = (await db.execute(select(AcceleratorMatch).where(
        AcceleratorMatch.id == match_id
    ).with_for_update())).scalar_one_or_none()
    if not match:
        raise HTTPException(status_code=404, detail="Связка не найдена")
    cohort = await get_cohort_or_404(db, match.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    await require_matchmaking_module(db, cohort)
    if match.status == payload.status:
        return await matchmaking_match_dict(db, match)
    profile = await get_match_profile_or_404(db, match.counterpart_profile_id)
    if payload.status == "active":
        if not profile.active or await match_profile_relationship_count(db, profile) >= profile.max_matches:
            raise HTTPException(status_code=409, detail="Кандидат сейчас недоступен")
        resident_profile = (await db.execute(select(AcceleratorMatchProfile).where(
            AcceleratorMatchProfile.membership_id == match.resident_membership_id,
            AcceleratorMatchProfile.active.is_(True),
        ))).scalar_one_or_none()
        if not resident_profile or await match_profile_relationship_count(db, resident_profile) >= resident_profile.max_matches:
            raise HTTPException(status_code=409, detail="Резидент сейчас недоступен")
        match.status = "active"
        match.ended_at = None
        match.ended_by_user_id = None
        if profile.role == "tracker":
            await ensure_tracker_match_assignment(db, cohort, match, profile, user.id)
    else:
        match.status = "ended"
        match.ended_at = datetime.utcnow()
        match.ended_by_user_id = user.id
        if match.tracker_assignment_id:
            assignment = await db.get(AcceleratorTrackerAssignment, match.tracker_assignment_id)
            match.tracker_assignment_id = None
            if assignment:
                await db.delete(assignment)
                await db.flush()
                await remove_tracker_staff_if_unused(
                    db, accelerator_id=cohort.accelerator_id,
                    tracker_user_id=profile.user_id,
                )
    await db.flush()
    membership = await db.get(AcceleratorMembership, match.resident_membership_id)
    resident = await db.get(User, membership.user_id)
    counterpart = await db.get(User, profile.user_id)
    notification_ids = []
    for recipient in (resident, counterpart):
        notification = await enqueue_notification(
            db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
            recipient_email=recipient.email, recipient_user_id=recipient.id, event_type="matchmaking_match_status_changed",
            audience="resident" if resident and recipient.id == resident.id else "staff",
            subject="Связка матчмейкинга изменена",
            body=(f"Статус вашей связки изменён: {'активна' if match.status == 'active' else 'завершена'}."
                  f"\n\nОткрыть: {os.getenv('FRONTEND_URL', 'https://pitchy.pro').rstrip('/')}/accelerator"),
            idempotency_key=f"match-status:{match.id}:{match.updated_at.isoformat()}:{recipient.id}",
        )
        notification_ids.append(notification.id)
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="matchmaking.match_status_changed",
        target_type="match", target_id=match.id, details={"status": match.status},
    )
    await db.commit()
    for notification_id in notification_ids:
        background_tasks.add_task(process_notification_event, notification_id)
    return await matchmaking_match_dict(db, match)


async def assign_resident_quota(
    membership_id: int,
    payload: ResidentQuotaAssign,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    require_global_admin_user(admin)
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership:
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    assignment = await assign_quota_override(
        db,
        membership=membership,
        source="individual",
        limits=payload.limits.model_dump(),
        created_by_user_id=admin.id,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at or cohort.ends_at,
        reason=payload.reason,
    )
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=admin.id,
        action="resident_quota.assigned",
        target_type="membership",
        target_id=membership.id,
        details={"quota_override_id": assignment.id, "limits": assignment.limits, "source": "individual"},
    )
    await db.commit()
    return {"id": assignment.id, "membership_id": membership.id, "source": assignment.source, "limits": assignment.limits, "starts_at": assignment.starts_at, "ends_at": assignment.ends_at}


async def assign_cohort_quota(
    cohort_id: int,
    payload: CohortQuotaAssign,
    admin: User = Depends(require_async_admin),
    db: AsyncSession = Depends(get_async_db),
):
    require_global_admin_user(admin)
    cohort = await get_cohort_or_404(db, cohort_id)
    limits = normalize_resident_limits(payload.limits.model_dump())
    cohort.default_quota_config = limits
    cohort.default_quota_updated_by_user_id = admin.id
    affected = 0
    skipped_personal = 0
    if payload.apply_to_existing:
        memberships = (await db.execute(select(AcceleratorMembership).where(
            AcceleratorMembership.cohort_id == cohort.id,
            AcceleratorMembership.role == "resident",
            AcceleratorMembership.status == "enrolled",
        ))).scalars().all()
        for membership in memberships:
            if not payload.overwrite_personal and await has_active_personal_override(db, membership.id):
                skipped_personal += 1
                continue
            if payload.overwrite_personal:
                effective_at = payload.starts_at or datetime.utcnow()
                personal_rows = (await db.execute(
                    select(AcceleratorResidentQuotaOverride).where(
                        AcceleratorResidentQuotaOverride.membership_id == membership.id,
                        AcceleratorResidentQuotaOverride.source == "individual",
                        (
                            AcceleratorResidentQuotaOverride.superseded_at.is_(None)
                            | (AcceleratorResidentQuotaOverride.superseded_at > effective_at)
                        ),
                    ).with_for_update()
                )).scalars().all()
                for personal in personal_rows:
                    personal.superseded_at = effective_at
            await assign_quota_override(
                db,
                membership=membership,
                source="cohort",
                limits=limits,
                created_by_user_id=admin.id,
                starts_at=payload.starts_at,
                ends_at=payload.ends_at or cohort.ends_at,
                reason=payload.reason or "Массовое назначение лимитов потока",
            )
            affected += 1
    add_audit(
        db,
        accelerator_id=cohort.accelerator_id,
        cohort_id=cohort.id,
        actor_user_id=admin.id,
        action="cohort_quota.assigned",
        target_type="cohort",
        target_id=cohort.id,
        details={
            "limits": limits,
            "apply_to_existing": payload.apply_to_existing,
            "overwrite_personal": payload.overwrite_personal,
            "affected": affected,
            "skipped_personal": skipped_personal,
        },
    )
    await db.commit()
    return {"cohort_id": cohort.id, "limits": limits, "affected": affected, "skipped_personal": skipped_personal}


async def get_resident_quota(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership:
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    if user.id != membership.user_id:
        await require_cohort_manager(db, user, cohort)
    resources = {}
    for resource in ("messages", "roadmaps", "custdev", "grants"):
        snapshot = await accelerator_membership_quota_snapshot(db, membership.id, resource)
        if snapshot:
            resources[resource] = {
                "limit": snapshot["limit"],
                "used": snapshot["used"],
                "remaining": snapshot["remaining"],
                "source": snapshot["override"].source,
                "starts_at": snapshot["override"].starts_at,
                "ends_at": snapshot["override"].ends_at,
            }
    return {"membership_id": membership.id, "resources": resources}


async def list_audit(
    accelerator_id: int,
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    await get_accelerator_or_404(db, accelerator_id)
    if not user.is_admin and not await is_accelerator_organizer(db, user.id, accelerator_id):
        raise HTTPException(status_code=403, detail="Нет доступа к журналу акселератора")
    rows = (await db.execute(
        select(AcceleratorAuditLog)
        .where(AcceleratorAuditLog.accelerator_id == accelerator_id)
        .order_by(AcceleratorAuditLog.created_at.desc())
        .limit(limit)
    )).scalars().all()
    return [{
        "id": row.id,
        "cohort_id": row.cohort_id,
        "actor_user_id": row.actor_user_id,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "details": row.details,
        "created_at": row.created_at,
    } for row in rows]


@router.put("/memberships/{membership_id}/tracker")
async def set_membership_tracker(
    membership_id: int,
    payload: MembershipTrackerUpdate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    await require_cohort_manager(db, user, cohort)
    require_mutable_cohort(cohort)
    team_member = (await db.execute(select(AcceleratorTeamMember).join(
        AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamMember.team_id
    ).where(
        AcceleratorTeamMember.membership_id == membership.id,
        AcceleratorTeamMember.status == "active",
        AcceleratorTeam.status == "active",
    ))).scalar_one_or_none()
    if team_member:
        raise HTTPException(
            status_code=409,
            detail="Участнику команды трекер назначается через карточку команды",
        )
    await db.execute(delete(AcceleratorTrackerAssignment).where(
        AcceleratorTrackerAssignment.membership_id == membership.id
    ))
    tracker = None
    if payload.tracker_user_id:
        tracker = (await db.execute(select(User).join(
            AcceleratorStaff,
            AcceleratorStaff.user_id == User.id,
        ).where(
            User.id == payload.tracker_user_id,
            User.is_active.is_(True),
            User.deleted_at.is_(None),
            AcceleratorStaff.accelerator_id == cohort.accelerator_id,
            AcceleratorStaff.role == "tracker",
        ))).scalar_one_or_none()
        if not tracker:
            raise HTTPException(status_code=404, detail="Трекер акселератора не найден")
        db.add(AcceleratorTrackerAssignment(
            tracker_user_id=tracker.id,
            membership_id=membership.id,
            assigned_by_user_id=user.id,
        ))
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="resident.tracker_changed",
        target_type="membership", target_id=membership.id,
        details={"tracker_user_id": tracker.id if tracker else None},
    )
    await db.commit()
    return {
        "membership_id": membership.id,
        "tracker": ({"user_id": tracker.id, "name": tracker.name} if tracker else None),
    }


@router.get("/cohorts/{cohort_id}/work-summary")
async def cohort_work_summary(
    cohort_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    cohort = await get_cohort_or_404(db, cohort_id)
    await require_cohort_manager(db, user, cohort)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    modules = config.modules or {} if config else {}
    applications = list((await db.execute(select(AcceleratorApplication).where(
        AcceleratorApplication.cohort_id == cohort.id,
        AcceleratorApplication.status.in_(("submitted", "under_review", "needs_info", "waitlisted")),
    ).order_by(AcceleratorApplication.submitted_at))).scalars().all())
    pending_homework = []
    if modules.get("homework"):
        pending_homework = list((await db.execute(select(
            AcceleratorHomeworkSubmission, AcceleratorHomeworkAssignment
        ).join(
            AcceleratorHomeworkAssignment,
            AcceleratorHomeworkAssignment.id == AcceleratorHomeworkSubmission.assignment_id,
        ).where(
            AcceleratorHomeworkAssignment.cohort_id == cohort.id,
            AcceleratorHomeworkSubmission.status == "submitted",
        ).order_by(AcceleratorHomeworkSubmission.submitted_at))).all())
    active_teams = list((await db.execute(select(AcceleratorTeam).where(
        AcceleratorTeam.cohort_id == cohort.id,
        AcceleratorTeam.status == "active",
    ))).scalars().all())
    assigned_team_ids = set((await db.execute(select(AcceleratorTeamTrackerAssignment.team_id).where(
        AcceleratorTeamTrackerAssignment.team_id.in_([row.id for row in active_teams])
    ))).scalars().all()) if active_teams else set()
    memberships = list((await db.execute(select(AcceleratorMembership).where(
        AcceleratorMembership.cohort_id == cohort.id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status.in_(("enrolled", "suspended")),
    ))).scalars().all())
    membership_ids = [row.id for row in memberships]
    teamed_ids = set((await db.execute(select(AcceleratorTeamMember.membership_id).where(
        AcceleratorTeamMember.membership_id.in_(membership_ids),
        AcceleratorTeamMember.status == "active",
    ))).scalars().all()) if membership_ids else set()
    personally_tracked = set((await db.execute(select(AcceleratorTrackerAssignment.membership_id).where(
        AcceleratorTrackerAssignment.membership_id.in_(membership_ids)
    ))).scalars().all()) if membership_ids else set()
    people = {row.id: row for row in (await db.execute(select(User).where(
        User.id.in_([membership.user_id for membership in memberships])
    ))).scalars().all()} if memberships else {}
    risks = []
    if modules.get("progress_tracking"):
        risk_now = datetime.utcnow()
        facts = await load_tracking_facts(db, memberships, now=risk_now)
        for membership in memberships:
            risk = tracking_risk_from_facts(membership, facts[membership.id], now=risk_now)
            if risk["level"] != "green":
                risks.append({
                    "membership_id": membership.id,
                    "name": people.get(membership.user_id).name if people.get(membership.user_id) else "Резидент",
                    **risk,
                })
    try:
        cohort_zone = ZoneInfo(cohort.timezone or "UTC")
    except Exception:
        cohort_zone = ZoneInfo("UTC")
    local_day = datetime.now(cohort_zone).date()
    day_start = datetime.combine(local_day, time.min, tzinfo=cohort_zone).astimezone(timezone.utc).replace(tzinfo=None)
    day_end = datetime.combine(local_day + timedelta(days=1), time.min, tzinfo=cohort_zone).astimezone(timezone.utc).replace(tzinfo=None)
    events = list((await db.execute(select(AcceleratorEvent).where(
        AcceleratorEvent.cohort_id == cohort.id,
        AcceleratorEvent.status.in_(("published", "completed")),
        AcceleratorEvent.starts_at < day_end,
        AcceleratorEvent.ends_at >= day_start,
    ).order_by(AcceleratorEvent.starts_at))).scalars().all())
    untracked_members = [row for row in memberships if row.id not in teamed_ids and row.id not in personally_tracked]
    return {
        "cohort_id": cohort.id,
        "counts": {
            "new_applications": len(applications),
            "pending_homework": len(pending_homework),
            "teams_without_tracker": sum(row.id not in assigned_team_ids for row in active_teams),
            "participants_without_tracker": len(untracked_members),
            "risks": len(risks),
            "today_events": len(events),
        },
        "applications": [{"id": row.id, "name": row.applicant_name, "status": row.status} for row in applications[:10]],
        "pending_homework": [{"submission_id": row.id, "membership_id": row.membership_id, "assignment": assignment.title} for row, assignment in pending_homework[:10]],
        "teams_without_tracker": [{"id": row.id, "name": row.name} for row in active_teams if row.id not in assigned_team_ids],
        "participants_without_tracker": [{"membership_id": row.id, "name": people.get(row.user_id).name if people.get(row.user_id) else "Резидент"} for row in untracked_members],
        "risks": sorted(risks, key=lambda row: (row["level"] != "red", -(row["inactive_days"] or 0)))[:10],
        "today_events": [{"id": row.id, "title": row.title, "starts_at": utc_datetime(row.starts_at), "ends_at": utc_datetime(row.ends_at), "format": row.event_format} for row in events],
    }


@router.get("/memberships/{membership_id}/organizer-card")
async def membership_organizer_card(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    config = (await db.execute(select(AcceleratorProgramConfig).where(
        AcceleratorProgramConfig.cohort_id == cohort.id
    ))).scalar_one_or_none()
    access_role = await require_tracker_membership_access(db, user, membership)
    can_manage = access_role in ("global_admin", "organizer")
    from accelerator_dashboard_cache import cached_json
    async def snapshot():
        person = await db.get(User, membership.user_id)
        application = await db.get(AcceleratorApplication, membership.application_id) if membership.application_id else None
        profile = (await db.execute(select(AcceleratorParticipantProfile).where(
            AcceleratorParticipantProfile.membership_id == membership.id
        ))).scalar_one_or_none()
        project = await db.get(Project, membership.project_id) if membership.project_id else None
        team_row = (await db.execute(select(AcceleratorTeamMember, AcceleratorTeam).join(
            AcceleratorTeam, AcceleratorTeam.id == AcceleratorTeamMember.team_id
        ).where(
            AcceleratorTeamMember.membership_id == membership.id,
            AcceleratorTeamMember.status == "active",
            AcceleratorTeam.status == "active",
        ))).first()
        tracker_ids = await membership_tracker_user_ids(db, membership.id)
        trackers = list((await db.execute(select(User).where(User.id.in_(tracker_ids)))).scalars().all()) if tracker_ids else []
        tracker_options = []
        if can_manage:
            tracker_options = list((await db.execute(select(User).join(
                AcceleratorStaff, AcceleratorStaff.user_id == User.id
            ).where(
                AcceleratorStaff.accelerator_id == cohort.accelerator_id,
                AcceleratorStaff.role == "tracker",
                User.is_active.is_(True), User.deleted_at.is_(None),
            ).order_by(User.name))).scalars().all())
        assignments = list((await db.execute(select(AcceleratorHomeworkAssignment).where(
            AcceleratorHomeworkAssignment.cohort_id == cohort.id,
            AcceleratorHomeworkAssignment.status == "published",
        ))).scalars().all())
        submissions = list((await participant_results(db, [membership.id], [a.id for a in assignments])).values())
        assignment_titles = {row.id: row.title for row in assignments}
        checkins = list((await db.execute(select(AcceleratorProgressCheckin).where(
            AcceleratorProgressCheckin.membership_id == membership.id
        ).order_by(AcceleratorProgressCheckin.period_start.desc()).limit(5))).scalars().all())
        feedback = list((await db.execute(select(AcceleratorTrackingFeedback).where(
            AcceleratorTrackingFeedback.membership_id == membership.id
        ).order_by(AcceleratorTrackingFeedback.created_at.desc()).limit(5))).scalars().all())
        audits = (await db.execute(select(
            AcceleratorProjectAudit.id,
            AcceleratorProjectAudit.audit_type,
            AcceleratorProjectAudit.status,
            AcceleratorProjectAudit.overall_score,
            AcceleratorProjectAudit.created_at,
            func.row_number().over(order_by=(AcceleratorProjectAudit.created_at, AcceleratorProjectAudit.id)).label("number"),
        ).where(
            AcceleratorProjectAudit.membership_id == membership.id
        ).order_by(AcceleratorProjectAudit.created_at.desc(), AcceleratorProjectAudit.id.desc()).limit(100))).all()
        audit = audits[0] if audits else None
        lifecycle = list((await db.execute(select(AcceleratorMembershipEvent).where(
            AcceleratorMembershipEvent.membership_id == membership.id
        ).order_by(AcceleratorMembershipEvent.created_at.desc()).limit(10))).scalars().all())
        stage_progress = (await db.execute(
            select(AcceleratorProgramStageProgress, AcceleratorProgramStage)
            .join(AcceleratorProgramStage, AcceleratorProgramStage.id == AcceleratorProgramStageProgress.stage_id)
            .where(AcceleratorProgramStageProgress.membership_id == membership.id)
            .order_by(AcceleratorProgramStageProgress.completed_at.desc())
            .limit(20)
        )).all()
        material_progress = (await db.execute(
            select(AcceleratorProgramMaterialProgress, AcceleratorProgramMaterial)
            .join(AcceleratorProgramMaterial, AcceleratorProgramMaterial.id == AcceleratorProgramMaterialProgress.material_id)
            .where(AcceleratorProgramMaterialProgress.membership_id == membership.id)
            .order_by(AcceleratorProgramMaterialProgress.completed_at.desc())
            .limit(20)
        )).all()
        attended_events = (await db.execute(
            select(AcceleratorAttendanceRecord, AcceleratorEvent)
            .join(AcceleratorEvent, AcceleratorEvent.id == AcceleratorAttendanceRecord.event_id)
            .where(
                AcceleratorAttendanceRecord.membership_id == membership.id,
                AcceleratorAttendanceRecord.status == "present",
            )
            .order_by(AcceleratorAttendanceRecord.checked_in_at.desc())
            .limit(20)
        )).all()
        read_notifications = list((await db.execute(
            select(AcceleratorNotification).where(
                AcceleratorNotification.membership_id == membership.id,
                AcceleratorNotification.read_at.is_not(None),
            ).order_by(AcceleratorNotification.read_at.desc()).limit(20)
        )).scalars().all())
        open_tasks = (await db.execute(
            select(AcceleratorTrackingTask).where(
                AcceleratorTrackingTask.membership_id == membership.id,
                AcceleratorTrackingTask.status == "open",
            ).order_by(
                AcceleratorTrackingTask.due_at.is_(None),
                AcceleratorTrackingTask.due_at,
                AcceleratorTrackingTask.created_at.desc(),
                AcceleratorTrackingTask.id.desc(),
            )
        )).scalars().all()
        completed_tasks = list((await db.execute(
            select(AcceleratorTrackingTask).where(
                AcceleratorTrackingTask.membership_id == membership.id,
                AcceleratorTrackingTask.status == "done",
                AcceleratorTrackingTask.completed_at.is_not(None),
            ).order_by(AcceleratorTrackingTask.completed_at.desc()).limit(20)
        )).scalars().all())
        activity = [
            {"key": f"status:{row.id}", "kind": "status", "title": f"Статус: {row.to_status}", "detail": row.reason, "at": row.created_at}
            for row in lifecycle
        ]
        activity += [
            {"key": f"homework:{row.id}", "kind": "homework", "title": f"Отправлено ДЗ «{assignment_titles.get(row.assignment_id, 'Задание')}»", "detail": row.status, "at": row.submitted_at}
            for row in submissions
        ]
        activity += [
            {"key": f"stage:{progress.id}", "kind": "program", "title": f"Завершён этап «{stage.title}»", "detail": None, "at": progress.completed_at}
            for progress, stage in stage_progress
        ]
        activity += [
            {"key": f"material:{progress.id}", "kind": "program", "title": f"Изучен материал «{material.title}»", "detail": None, "at": progress.completed_at}
            for progress, material in material_progress
        ]
        activity += [
            {"key": f"attendance:{record.id}", "kind": "event", "title": f"Посещено мероприятие «{event.title}»", "detail": record.checkin_method, "at": record.checked_in_at or record.updated_at}
            for record, event in attended_events
        ]
        activity += [
            {"key": f"notification:{row.id}", "kind": "notification", "title": f"Прочитано уведомление «{row.title}»", "detail": None, "at": row.read_at}
            for row in read_notifications
        ]
        activity += [
            {"key": f"task:{row.id}", "kind": "task", "title": f"Выполнена задача «{row.title}»", "detail": None, "at": row.completed_at}
            for row in completed_tasks
        ]
        activity = sorted((row for row in activity if row["at"]), key=lambda row: row["at"], reverse=True)[:50]
        risk = await membership_tracking_risk(db, membership)
        program = await ProgramProgressService(db).get_membership_progress(membership.id)
        program_stages = list((await db.execute(select(AcceleratorProgramStage).where(
            AcceleratorProgramStage.cohort_id == cohort.id,
            AcceleratorProgramStage.status == "published",
        ).order_by(AcceleratorProgramStage.position))).scalars().all())
        program_by_id = {row.id: row for row in program_stages}
        last_candidates = [(membership.updated_at, "Профиль участия обновлён")]
        last_candidates += [(row.submitted_at, f"Отправлено ДЗ «{assignment_titles.get(row.assignment_id, 'Задание')}»") for row in submissions[:1]]
        last_candidates += [(row.created_at, "Заполнен чек-ин") for row in checkins[:1]]
        last_candidates += [(row.created_at, "Получена обратная связь") for row in feedback[:1]]
        last_candidates += [(row.created_at, "Запущен аудит проекта") for row in ([audit] if audit else [])]
        last_at, last_title = max((row for row in last_candidates if row[0]), key=lambda row: row[0])
        participant_profile = participant_profile_with_institute(
            (profile.profile or {}) if profile else {}, application.form_payload if application else None
        )
        participant_profile.pop("application_data", None)
        from accelerator_participant_service import visible_profile
        participant_profile = visible_profile(participant_profile, private=can_manage)
        return {
            "membership_id": membership.id,
            "access_role": access_role,
            "can_manage": can_manage,
            "modules": {**DEFAULT_MODULES, **((config.modules or {}) if config else {})},
            "attendance": (await attendance_summaries(db, [membership]))[membership.id],
            "available_statuses": sorted(MEMBERSHIP_STATUS_TRANSITIONS.get(membership.status, set())),
            "person": {"id": person.id, "name": person.name, "email": person.email} if person else None,
            "membership": {"status": membership.status, "status_reason": membership.status_reason, "accepted_at": membership.accepted_at, "enrolled_at": membership.enrolled_at},
            "application": ({"id": application.id, "type": application.application_type, "status": application.status, "form_version": application.form_version, "answers": application.form_payload, "submitted_at": application.submitted_at} if application else None),
            "profile": participant_profile,
            "project": ({"id": project.id, "name": project.name, "readiness": project.readiness_index, "status": project.status, **accelerator_project_description(project)} if project else None),
            "team": ({"id": team_row[1].id, "name": team_row[1].name, "role": team_row[0].role} if team_row else None),
            "trackers": [{"user_id": row.id, "name": row.name, "email": row.email} for row in trackers],
            "tracker_options": [{"user_id": row.id, "name": row.name, "email": row.email} for row in tracker_options],
            "homework": {"published": len(assignments), "accepted": sum(row.status == "accepted" for row in submissions), "pending": sum(row.status == "submitted" for row in submissions), "overdue": risk["overdue_homework"], "submissions": [{"id": row.id, "title": assignment_titles.get(row.assignment_id, "Задание"), "status": row.status, "submitted_at": row.submitted_at} for row in submissions[:8]]},
            "program": {
                "enabled": (config.modules or {}).get("program_progress", True) if config else True,
                "completed": program["completed"],
                "total": program["total"],
                "percent": program["percent"],
                "stages": [{
                    **row,
                    "id": row["stage_id"],
                    "title": program_by_id[row["stage_id"]].title,
                } for row in program["stages"]],
            },
            "risk": risk,
            "checkins": [{"id": row.id, "period_start": row.period_start, "health": row.health, "summary": row.summary, "blockers": row.blockers} for row in checkins],
            "feedback": [{"id": row.id, "body": row.body, "read_at": row.read_at, "created_at": row.created_at} for row in feedback],
            "tasks": [tracking_task_dict(task) for task in open_tasks],
            "audit": ({"id": audit.id, "type": audit.audit_type, "status": audit.status, "score": audit.overall_score, "created_at": audit.created_at} if audit else None),
            "audits": [{
                "id": row.id,
                "number": row.number,
                "type": PROJECT_AUDIT_TYPE_LABELS.get(row.audit_type, row.audit_type),
                "status": row.status,
                "score": row.overall_score,
                "created_at": row.created_at,
            } for row in audits],
            "lifecycle": [{"id": row.id, "from_status": row.from_status, "to_status": row.to_status, "reason": row.reason, "created_at": row.created_at} for row in lifecycle],
            "activity": activity,
            "last_action": {"title": last_title, "at": last_at},
        }
    return await cached_json(cohort.id, f"participant:{membership_id}:user:{user.id}", snapshot)


def today_card_fingerprint(card: dict) -> str:
    reason = card.get("reason") or {}
    return hashlib.sha256(
        json.dumps(reason, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


async def today_recommendation_candidates(
    db: AsyncSession,
    membership: AcceleratorMembership,
    *,
    stages: list[dict],
    homework: list[dict],
    modules: dict,
) -> list[dict]:
    rows: list[dict] = []
    manual = (await db.execute(
        select(AcceleratorRecommendation, User)
        .join(User, User.id == AcceleratorRecommendation.created_by_user_id)
        .where(
            AcceleratorRecommendation.membership_id == membership.id,
            AcceleratorRecommendation.status == "active",
        )
        .order_by(AcceleratorRecommendation.created_at.desc())
    )).all()
    for recommendation, author in manual:
        rows.append({
            "key": f"manual:{recommendation.id}",
            "title": recommendation.title,
            "description": recommendation.description,
            "source": f"От {author.name}",
            "source_type": "manual",
            "section": recommendation.section,
            "href": recommendation.href,
            "priority": 0,
            "reason": {"recommendation_id": recommendation.id, "updated_at": recommendation.updated_at},
        })

    current_stage = next(
        (stage for stage in stages if stage.get("state") in ("available", "in_progress", "overdue")),
        next((stage for stage in reversed(stages) if stage.get("state") == "completed"), None),
    )
    if current_stage:
        incomplete = [
            material for material in current_stage.get("materials", [])
            if material.get("required") and not material.get("completed")
        ]
        rows.append({
            "key": f"stage:{current_stage['id']}",
            "title": (
                f"Закрепить результат этапа «{current_stage['title']}»"
                if current_stage.get("state") == "completed"
                else f"Продолжить этап «{current_stage['title']}»"
            ),
            "description": (
                f"Осталось обязательных материалов: {len(incomplete)}."
                if incomplete else "Закрепите результат этапа и переходите к следующему шагу."
            ),
            "source": "Текущий этап",
            "source_type": "system",
            "section": "program",
            "href": None,
            "priority": 1,
            "reason": {"stage_id": current_stage["id"], "incomplete_material_ids": [row["id"] for row in incomplete]},
        })

    project = await db.get(Project, membership.project_id) if membership.project_id else None
    if project:
        readiness = max(0, min(100, project.readiness_index or 0))
        if readiness < 100:
            rows.append({
                "key": "passport",
                "title": "Дополнить паспорт проекта",
                "description": f"Сейчас заполнено {readiness}%. Полный контекст сделает анализ и следующие шаги точнее.",
                "source": "Состояние проекта",
                "source_type": "system",
                "section": None,
                "href": f"/passport/{project.id}",
                "priority": 2,
                "reason": {"project_id": project.id, "readiness": readiness},
            })

    if modules.get("project_audit") and project:
        latest_audit = (await db.execute(
            select(AcceleratorProjectAudit)
            .where(AcceleratorProjectAudit.membership_id == membership.id)
            .order_by(AcceleratorProjectAudit.created_at.desc())
            .limit(1)
        )).scalar_one_or_none()
        if not latest_audit or latest_audit.status == "failed":
            rows.append({
                "key": "project-audit",
                "title": "Проверить проект аудитом",
                "description": "Получите список сильных сторон, рисков и следующих проверок для текущего этапа.",
                "source": "Состояние проекта",
                "source_type": "system",
                "section": "project_audit",
                "href": None,
                "priority": 2,
                "reason": {"latest_audit_id": latest_audit.id if latest_audit else None, "status": latest_audit.status if latest_audit else "missing"},
            })
        elif latest_audit.status == "completed" and (latest_audit.overall_score or 0) < 70:
            rows.append({
                "key": f"project-audit-result:{latest_audit.id}",
                "title": "Разобрать риски из аудита проекта",
                "description": "Выберите одну рекомендацию аудита и превратите её в следующий проверяемый шаг.",
                "source": "Аудит проекта",
                "source_type": "system",
                "section": "project_audit",
                "href": None,
                "priority": 2,
                "reason": {"audit_id": latest_audit.id, "score": latest_audit.overall_score, "updated_at": latest_audit.updated_at},
            })

    pending_homework = [row["id"] for row in homework if row.get("display_status") == "not_started"]
    if pending_homework:
        rows.append({
            "key": "homework-next",
            "title": "Выбрать следующее домашнее задание",
            "description": "Откройте список заданий и запланируйте ближайшую отправку.",
            "source": "Программа",
            "source_type": "system",
            "section": "homework",
            "href": None,
            "priority": 2,
            "reason": {"pending_assignment_ids": pending_homework},
        })

    for row in rows:
        row["reason_fingerprint"] = today_card_fingerprint(row)
        row.pop("reason", None)
    return rows


async def cache_system_recommendations(
    db: AsyncSession, membership_id: int, recommendations: list[dict]
) -> list[dict]:
    system_rows = [row for row in recommendations if row["source_type"] == "system"]
    state_fingerprint = hashlib.sha256(
        json.dumps(system_rows, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    cache = (await db.execute(
        select(AcceleratorTodayRecommendationCache)
        .where(AcceleratorTodayRecommendationCache.membership_id == membership_id)
        .with_for_update()
    )).scalar_one_or_none()
    if cache and cache.state_fingerprint == state_fingerprint:
        return cache.recommendations or system_rows
    if not cache:
        cache = AcceleratorTodayRecommendationCache(membership_id=membership_id)
        db.add(cache)
    selected_rows = system_rows
    generated_by = "deterministic_fallback"
    if (
        os.getenv("ACCELERATOR_TODAY_AI_ENABLED", "").lower() in {"1", "true", "yes"}
        and os.getenv("ROUTERAI_API_KEY")
        and system_rows
    ):
        try:
            client = get_instructor_client("routerai")
            result = await client.chat.completions.create(
                model=os.getenv("ACCELERATOR_TODAY_AI_MODEL", "openai/gpt-4.1-mini"),
                response_model=TodayAIRecommendationSelection,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Выбери до трёх рекомендаций для участника акселератора. "
                            "Разрешено использовать только переданные key. Можно упростить "
                            "заголовок и описание, нельзя добавлять новые факты, советы или key. "
                            "Отвечай по-русски."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(system_rows, ensure_ascii=False, default=str),
                    },
                ],
                temperature=0.1,
                max_tokens=1200,
                max_retries=1,
            )
            allowed = {row["key"]: row for row in system_rows}
            selected_rows = []
            used: set[str] = set()
            for item in result.recommendations:
                if item.key not in allowed or item.key in used:
                    continue
                used.add(item.key)
                selected_rows.append({
                    **allowed[item.key],
                    "title": item.title.strip(),
                    "description": item.description.strip(),
                })
            if selected_rows:
                generated_by = "ai"
            else:
                selected_rows = system_rows
        except Exception:
            logger.exception(
                "accelerator today AI recommendations unavailable",
                extra={"membership_id": membership_id},
            )
    cache.state_fingerprint = state_fingerprint
    cache.recommendations = selected_rows
    cache.generated_by = generated_by
    return selected_rows


@router.get("/memberships/{membership_id}/today")
async def membership_today(
    membership_id: int,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await get_resident_membership(db, membership_id, user)
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    from accelerator_dashboard_cache import cached_snapshot
    async def snapshot():
        config = (await db.execute(select(AcceleratorProgramConfig).where(
            AcceleratorProgramConfig.cohort_id == cohort.id
        ))).scalar_one()
        modules = config.modules or {}
        unavailable: list[str] = []
        stages: list[dict] = []
        homework: list[dict] = []
        events: list[dict] = []
        tracking: dict = {"feedback": [], "tasks": [], "checkins": [], "risk": None}

        async def load_section(name: str, loader, fallback):
            try:
                return await loader()
            except Exception:
                logger.exception("accelerator today section unavailable", extra={"section": name, "membership_id": membership.id})
                unavailable.append(name)
                return fallback

        if modules.get("program", True) and modules.get("program_progress", True):
            stages = await load_section("program", lambda: resident_program_rows(db, membership), [])
        if modules.get("homework"):
            homework = await load_section("homework", lambda: list_resident_homework(membership.id, user, db), [])
        if modules.get("attendance"):
            events = await load_section("events", lambda: list_resident_events(membership.id, user, db), [])
        if modules.get("progress_tracking"):
            tracking = await load_section(
                "tracking", lambda: membership_tracking(membership.id, user, db),
                {"feedback": [], "tasks": [], "checkins": [], "risk": None},
            )

        now = datetime.utcnow()
        required_actions: list[dict] = []
        for task in tracking.get("tasks", []):
            due_at = task.get("due_at")
            if task.get("status") == "open" and due_at:
                required_actions.append({
                    "key": f"task:{task['id']}", "title": task["title"],
                    "description": task.get("description") or "Задача от организатора или трекера.",
                    "due_at": due_at, "section": "tracking",
                    "target_id": task["id"], "kind": "task", "overdue": due_at < now,
                })
        for assignment in homework:
            status = assignment.get("display_status")
            if status in {"needs_revision", "overdue"}:
                submission = assignment.get("submission") or {}
                required_actions.append({
                    "key": f"homework:{assignment['id']}",
                    "title": f"Доработать: {assignment['title']}" if status == "needs_revision" else assignment["title"],
                    "description": submission.get("review_comment") or ("Срок задания прошёл." if status == "overdue" else "Нужно повторно отправить ответ."),
                    "due_at": assignment.get("due_at"), "section": "homework",
                    "target_id": assignment["id"], "kind": "homework", "overdue": status == "overdue",
                })
        current_stage = next((row for row in stages if row.get("state") == "available"), None)
        if current_stage:
            required_material = next((row for row in current_stage.get("materials", []) if row.get("required") and not row.get("completed")), None)
            if required_material:
                required_actions.append({
                    "key": f"material:{required_material['id']}", "title": required_material["title"],
                    "description": f"Обязательный материал этапа «{current_stage['title']}».",
                    "due_at": None, "section": "program", "target_id": required_material["id"],
                    "stage_id": current_stage["id"], "kind": "material", "overdue": False,
                })
        required_actions.sort(key=lambda row: (not row["overdue"], row["due_at"] is None, row["due_at"] or datetime.max))

        upcoming = [{
            "key": f"event:{row['id']}", "kind": "event", "title": row["title"],
            "starts_at": row["starts_at"], "description": row.get("location") or ("Онлайн-встреча" if row.get("meeting_url") else None),
            "section": "events", "target_id": row["id"],
            "meeting_url": row.get("meeting_url"), "location": row.get("location"),
            "event_format": row.get("event_format"),
        } for row in events if row.get("status") == "published" and utc_datetime(row["starts_at"]) >= utc_datetime(now)]
        upcoming.extend({
            "key": f"deadline:{row['id']}", "kind": "deadline", "title": row["title"],
            "starts_at": utc_datetime(row["due_at"]), "description": "Срок домашнего задания",
            "section": "homework", "target_id": row["id"],
        } for row in homework if row.get("due_at") and row["due_at"] >= now
        and row.get("display_status") == "not_started"
        and not any(action["key"] == f"homework:{row['id']}" for action in required_actions))
        upcoming = sorted(upcoming, key=lambda row: utc_datetime(row["starts_at"]))[:2]

        feedback = [row for row in tracking.get("feedback", []) if not row.get("read_at")]
        team_applications = (
            await pending_team_application_summary(db, membership, cohort)
            if modules.get("matchmaking") and membership.user_id == user.id else None
        )
        completed_stages = sum(row.get("state") == "completed" for row in stages)
        attendance = (await attendance_summaries(db, [membership], now=now))[membership.id] if modules.get("attendance") and "events" not in unavailable else None
        project = await db.get(Project, membership.project_id) if membership.project_id else None
        project_readiness = max(0, min(100, project.readiness_index or 0)) if project else None
        tracker_ids = await membership_tracker_user_ids(db, membership.id)
        trackers = (await db.execute(select(User).where(User.id.in_(tracker_ids)).order_by(User.name))).scalars().all() if tracker_ids else []

        candidates = await today_recommendation_candidates(
            db, membership, stages=stages, homework=homework, modules=modules
        )
        system_cached = await cache_system_recommendations(db, membership.id, candidates)
        candidates = [row for row in candidates if row["source_type"] == "manual"] + system_cached
        dismissals = (await db.execute(select(AcceleratorRecommendationDismissal).where(
            AcceleratorRecommendationDismissal.membership_id == membership.id
        ))).scalars().all()
        dismissal_by_key = {row.recommendation_key: row for row in dismissals}
        visible: list[dict] = []
        hidden: list[dict] = []
        for recommendation in sorted(candidates, key=lambda row: (row["priority"], row["key"])):
            dismissal = dismissal_by_key.get(recommendation["key"])
            if dismissal and dismissal.reason_fingerprint == recommendation["reason_fingerprint"]:
                hidden.append(recommendation)
            else:
                visible.append(recommendation)
        await db.commit()
        return {
            "membership_id": membership.id,
            "generated_at": now,
            "timezone": cohort.timezone,
            "required_actions": required_actions,
            "upcoming": upcoming,
            "unread_feedback": feedback[:5],
            "team_applications": team_applications,
            "progress": {
                "percent": round(completed_stages * 100 / len(stages)) if stages else 0,
                "completed_stages": completed_stages,
                "total_stages": len(stages),
                "current_stage": {"id": current_stage["id"], "title": current_stage["title"]} if current_stage else None,
                "project_readiness": project_readiness,
            },
            "attendance": ({
                **{key: attendance[key] for key in ("present", "total", "unmarked", "percent")},
                **({"basis": "planned"} if attendance["basis"] == "planned" else {}),
            } if attendance is not None else None),
            "support": {
                "enabled": bool(modules.get("progress_tracking")),
                "trackers": [{"id": row.id, "name": row.name, "email": row.email} for row in trackers],
                "risk": tracking.get("risk"),
            },
            "recommendations": visible[:3],
            "dismissed_recommendations": hidden,
            "unavailable_sections": unavailable,
        }
    return await cached_snapshot(cohort.id, f"resident:membership_today:membership:{membership_id}:user:{user.id}", snapshot,
                                 cache_if=lambda result: not result.get("unavailable_sections"))


@router.post("/memberships/{membership_id}/feedback/read")
async def mark_membership_feedback_read(
    membership_id: int,
    payload: FeedbackRead,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await get_resident_membership(db, membership_id, user)
    query = select(AcceleratorTrackingFeedback).where(
        AcceleratorTrackingFeedback.membership_id == membership.id,
        AcceleratorTrackingFeedback.read_at.is_(None),
    )
    if payload.feedback_ids:
        query = query.where(AcceleratorTrackingFeedback.id.in_(payload.feedback_ids))
    rows = (await db.execute(query.with_for_update())).scalars().all()
    read_at = datetime.utcnow()
    for row in rows:
        row.read_at = read_at
    await db.commit()
    return {"membership_id": membership.id, "read_feedback_ids": [row.id for row in rows], "read_at": read_at}


@router.post("/memberships/{membership_id}/recommendations")
async def create_membership_recommendation(
    membership_id: int,
    payload: RecommendationCreate,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await db.get(AcceleratorMembership, membership_id)
    if not membership or membership.role != "resident":
        raise HTTPException(status_code=404, detail="Резидент не найден")
    cohort = await get_cohort_or_404(db, membership.cohort_id)
    access_role = await require_tracker_membership_access(db, user, membership)
    if access_role not in {"global_admin", "organizer", "tracker"}:
        raise HTTPException(status_code=403, detail="Нет доступа к рекомендациям резидента")
    require_mutable_cohort(cohort)
    recommendation = AcceleratorRecommendation(
        membership_id=membership.id,
        created_by_user_id=user.id,
        title=payload.title.strip(),
        description=payload.description.strip(),
        section=payload.section,
        href=payload.href,
    )
    db.add(recommendation)
    await db.flush()
    add_audit(
        db, accelerator_id=cohort.accelerator_id, cohort_id=cohort.id,
        actor_user_id=user.id, action="recommendation.created",
        target_type="recommendation", target_id=recommendation.id,
        details={"membership_id": membership.id},
    )
    await db.commit()
    return {"id": recommendation.id, "key": f"manual:{recommendation.id}"}


@router.post("/memberships/{membership_id}/recommendations/{recommendation_key:path}/dismiss")
async def dismiss_membership_recommendation(
    membership_id: int,
    recommendation_key: str,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await get_resident_membership(db, membership_id, user)
    today = await membership_today(membership.id, user, db)
    candidates = today["recommendations"] + today["dismissed_recommendations"]
    recommendation = next((row for row in candidates if row["key"] == recommendation_key), None)
    if not recommendation:
        raise HTTPException(status_code=404, detail="Рекомендация не найдена")
    dismissal = (await db.execute(
        select(AcceleratorRecommendationDismissal)
        .where(
            AcceleratorRecommendationDismissal.membership_id == membership.id,
            AcceleratorRecommendationDismissal.recommendation_key == recommendation_key,
        )
        .with_for_update()
    )).scalar_one_or_none()
    if not dismissal:
        dismissal = AcceleratorRecommendationDismissal(
            membership_id=membership.id, recommendation_key=recommendation_key
        )
        db.add(dismissal)
    dismissal.reason_fingerprint = recommendation["reason_fingerprint"]
    dismissal.dismissed_at = datetime.utcnow()
    await db.commit()
    return {"key": recommendation_key, "dismissed": True}


@router.delete("/memberships/{membership_id}/recommendations/{recommendation_key:path}/dismissal")
async def restore_membership_recommendation(
    membership_id: int,
    recommendation_key: str,
    user: User = Depends(get_async_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    membership = await get_resident_membership(db, membership_id, user)
    await db.execute(delete(AcceleratorRecommendationDismissal).where(
        AcceleratorRecommendationDismissal.membership_id == membership.id,
        AcceleratorRecommendationDismissal.recommendation_key == recommendation_key,
    ))
    await db.commit()
    return Response(status_code=204)
