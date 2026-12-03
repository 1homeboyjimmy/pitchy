from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text, JSON, Numeric, UniqueConstraint, Index, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base

class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, index=True, nullable=True)
    username: Mapped[str | None] = mapped_column(String(32), unique=True, index=True, nullable=True)
    local_login_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    failed_login_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    email_verify_token_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email_verify_code_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email_verify_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    password_reset_token_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_reset_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    subscription_tier: Mapped[str] = mapped_column(String(50), default="free", server_default="free")
    subscription_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cookie_consent: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    privacy_consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cookies_consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    analyses: Mapped[list["Analysis"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    chat_sessions: Mapped[list["ChatSession"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    social_accounts: Mapped[list["SocialAccount"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    payments: Mapped[list["Payment"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    project_trees: Mapped[list["ProjectTree"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    tool_results: Mapped[list["ToolResult"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    research_jobs: Mapped[list["ResearchJob"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    projects: Mapped[list["Project"]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    custom_subscription: Mapped["CustomSubscription | None"] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True, uselist=False
    )
    usage_events: Mapped[list["SubscriptionUsageEvent"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )


class Project(Base):
    """Папка проекта (паспорт проекта).

    Контейнер для всех чатов одного проекта. Хранит структурированный
    паспорт (passport JSONB) — золотой источник истины, который читают и
    дозаполняют все фичи (презентации, custdev, дорожная карта, гранты).
    Память между чатами скоупится по project_id, поэтому контекст из
    другого проекта не протекает.
    """
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(500), default="Новый проект")
    # Структурированный паспорт. Схема секций (core/market/metrics/team/
    # legal/assets/custom) описана в schemas.base.PassportData.
    # Каждое поле может нести метаданные источника (manual|ai|grant) —
    # хранятся в passport["_meta"][field_path].
    passport: Mapped[dict] = mapped_column(JSON, default=dict)
    # 0..100 — процент заполненности ключевых полей паспорта.
    readiness_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(30), default="active")  # active, archived
    passport_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="projects")
    memories: Mapped[list["ProjectMemory"]] = relationship(back_populates="project", cascade="all, delete-orphan", passive_deletes=True)


class ProjectMemory(Base):
    """Извлечённый факт о проекте (активная память).

    Фоновый SLM-проход после значимого чата кладёт сюда 1–5 фактов.
    Перед новым ответом делаем RAG-выборку по project_id, поэтому память
    не пересекается между проектами.
    """
    __tablename__ = "project_memory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(30), default="fact")  # fact, decision, metric, risk, persona
    content: Mapped[str] = mapped_column(Text)
    source_session_id: Mapped[int | None] = mapped_column(ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True)
    confidence: Mapped[float] = mapped_column(Numeric(3, 2), default=0.5)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    project: Mapped["Project"] = relationship(back_populates="memories")


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    yookassa_payment_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(30), default="yookassa", server_default="yookassa", index=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    provider_order_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    amount: Mapped[float] = mapped_column(Numeric(10, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RUB")
    status: Mapped[str] = mapped_column(String(50), default="pending")  # pending, waiting_for_capture, succeeded, canceled
    tier: Mapped[str] = mapped_column(String(50))  # pro, premium
    is_annual: Mapped[bool] = mapped_column(Boolean, default=False)
    promo_code_id: Mapped[int | None] = mapped_column(ForeignKey("promocodes.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(50), default="legacy", server_default="legacy")
    quota_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    payment_method_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    period_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    promo_context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="payments")
    promo_code: Mapped["PromoCode | None"] = relationship(back_populates="payments")


class CustomSubscription(Base):
    """Monthly configurable subscription used by the 2490 RUB billing model."""

    __tablename__ = "custom_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True
    )
    status: Mapped[str] = mapped_column(String(30), default="pending", server_default="pending")
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    payment_method_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    current_period_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    current_config: Mapped[dict] = mapped_column(JSON, default=dict)
    next_config: Mapped[dict] = mapped_column(JSON, default=dict)
    used: Mapped[dict] = mapped_column(JSON, default=dict)
    renewal_attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    renewal_retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    promo_campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("promo_campaigns.id", ondelete="SET NULL"), nullable=True, index=True
    )
    promo_ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    promo_post_action: Mapped[str | None] = mapped_column(String(30), nullable=True)
    promo_consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    promo_consent_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    renewal_price_override: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="custom_subscription")


class SubscriptionUsageEvent(Base):
    """Immutable ledger entry for every quota credit/reset/debit."""

    __tablename__ = "subscription_usage_events"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_usage_event_idempotency_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    subscription_id: Mapped[int | None] = mapped_column(
        ForeignKey("custom_subscriptions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    resource: Mapped[str] = mapped_column(String(30), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(String(20))  # debit | period_reset
    idempotency_key: Mapped[str] = mapped_column(String(255))
    reference_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    reference_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    user: Mapped["User"] = relationship(back_populates="usage_events")


class Accelerator(Base):
    """Workspace owned by Pitchy and operated by assigned organizers."""

    __tablename__ = "accelerators"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    organization_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_organizations.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    organization: Mapped[str | None] = mapped_column(String(200), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="draft", server_default="draft", index=True)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorOrganization(Base):
    __tablename__ = "accelerator_organizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="active", server_default="active", index=True)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorStaff(Base):
    """Accelerator-scoped staff assignment; organizers are not global admins."""

    __tablename__ = "accelerator_staff"
    __table_args__ = (
        UniqueConstraint("accelerator_id", "user_id", name="uq_accelerator_staff_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    accelerator_id: Mapped[int] = mapped_column(ForeignKey("accelerators.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(30), default="organizer", server_default="organizer")
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorCohort(Base):
    __tablename__ = "accelerator_cohorts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    accelerator_id: Mapped[int] = mapped_column(ForeignKey("accelerators.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(30), default="draft", server_default="draft", index=True)
    admin_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    timezone: Mapped[str] = mapped_column(String(80), default="Europe/Moscow", server_default="Europe/Moscow")
    attendance_scope: Mapped[str] = mapped_column(String(20), default="individual", server_default="individual")
    attendance_policy: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expert_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    application_form_schema: Mapped[dict] = mapped_column(JSON, default=dict)
    application_form_draft: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    application_form_draft_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    application_form_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    homework_pitchy_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    project_audit_limit: Mapped[int] = mapped_column(Integer, default=-1, server_default="-1")
    default_quota_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    default_quota_updated_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorApplicationFormVersion(Base):
    __tablename__ = "accelerator_application_form_versions"
    __table_args__ = (
        UniqueConstraint("cohort_id", "version", name="uq_accelerator_form_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    schema: Mapped[dict] = mapped_column(JSON, default=dict)
    published_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    published_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorProgramConfig(Base):
    """Versioned switches for modules that can be implemented independently."""

    __tablename__ = "accelerator_program_configs"
    __table_args__ = (
        UniqueConstraint("cohort_id", name="uq_accelerator_program_config_cohort"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    modules: Mapped[dict] = mapped_column(JSON, default=dict)
    locked_modules: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorApplication(Base):
    __tablename__ = "accelerator_applications"
    __table_args__ = (
        UniqueConstraint("cohort_id", "user_id", name="uq_accelerator_application_user"),
        UniqueConstraint("cohort_id", "applicant_email", name="uq_accelerator_application_email"),
        UniqueConstraint("cohort_id", "source_batch_id", "source_row", name="uq_accelerator_import_row"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    applicant_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    applicant_email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    application_type: Mapped[str] = mapped_column(String(30), default="project", server_default="project")
    status: Mapped[str] = mapped_column(String(30), default="submitted", server_default="submitted", index=True)
    form_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    form_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    form_schema_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    source_type: Mapped[str] = mapped_column(String(30), default="pitchy", server_default="pitchy")
    source_batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    privacy_consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    program_rules_consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    revision_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revision_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorFile(Base):
    __tablename__ = "accelerator_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    uploader_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    application_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_applications.id", ondelete="CASCADE"), nullable=True, index=True
    )
    submission_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_homework_submissions.id", ondelete="CASCADE"), nullable=True, index=True
    )
    purpose: Mapped[str] = mapped_column(String(30), index=True)
    original_name: Mapped[str] = mapped_column(String(500))
    stored_name: Mapped[str] = mapped_column(String(160), unique=True)
    mime_type: Mapped[str] = mapped_column(String(160))
    size_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorMembership(Base):
    __tablename__ = "accelerator_memberships"
    __table_args__ = (
        UniqueConstraint("cohort_id", "user_id", name="uq_accelerator_membership_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    application_id: Mapped[int | None] = mapped_column(ForeignKey("accelerator_applications.id", ondelete="RESTRICT"), unique=True, nullable=True)
    role: Mapped[str] = mapped_column(String(30), default="resident", server_default="resident")
    status: Mapped[str] = mapped_column(String(30), default="accepted", server_default="accepted", index=True)
    accepted_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    accepted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    enrolled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status_changed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorResidentImport(Base):
    __tablename__ = "accelerator_resident_imports"
    __table_args__ = (UniqueConstraint("cohort_id", "batch_key", name="uq_resident_import_batch"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"))
    batch_key: Mapped[str] = mapped_column(String(100))
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorTrackerAssignment(Base):
    """A tracker can access only explicitly assigned residents."""

    __tablename__ = "accelerator_tracker_assignments"
    __table_args__ = (
        UniqueConstraint("tracker_user_id", "membership_id", name="uq_accelerator_tracker_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tracker_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    assigned_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorMembershipEvent(Base):
    __tablename__ = "accelerator_membership_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30), index=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorProgressCheckin(Base):
    __tablename__ = "accelerator_progress_checkins"
    __table_args__ = (
        UniqueConstraint("membership_id", "period_start", name="uq_accelerator_checkin_membership_period"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    period_start: Mapped[date] = mapped_column(Date, index=True)
    health: Mapped[str] = mapped_column(String(20), default="green", server_default="green", index=True)
    summary: Mapped[str] = mapped_column(Text)
    blockers: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_steps: Mapped[str] = mapped_column(Text)
    help_needed: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorTrackingFeedback(Base):
    __tablename__ = "accelerator_tracking_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    body: Mapped[str] = mapped_column(Text)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorRecommendation(Base):
    __tablename__ = "accelerator_recommendations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text)
    section: Mapped[str | None] = mapped_column(String(40), nullable=True)
    href: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorRecommendationDismissal(Base):
    __tablename__ = "accelerator_recommendation_dismissals"
    __table_args__ = (
        UniqueConstraint(
            "membership_id", "recommendation_key",
            name="uq_accelerator_recommendation_dismissal_key",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    recommendation_key: Mapped[str] = mapped_column(String(160), index=True)
    reason_fingerprint: Mapped[str] = mapped_column(String(64))
    dismissed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorTodayRecommendationCache(Base):
    __tablename__ = "accelerator_today_recommendation_cache"
    __table_args__ = (
        UniqueConstraint("membership_id", name="uq_accelerator_today_cache_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    state_fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    recommendations: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    generated_by: Mapped[str] = mapped_column(
        String(30), default="deterministic", server_default="deterministic"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorTrackingTask(Base):
    __tablename__ = "accelerator_tracking_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open", index=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorProjectAudit(Base):
    """Cohort-scoped AI review of one resident project."""

    __tablename__ = "accelerator_project_audits"
    __table_args__ = (
        UniqueConstraint(
            "membership_id", "client_request_id",
            name="uq_accelerator_project_audit_request",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), index=True
    )
    requested_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    client_request_id: Mapped[str] = mapped_column(String(64))
    audit_type: Mapped[str] = mapped_column(String(30), index=True)
    focus: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="running", server_default="running", index=True
    )
    input_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    overall_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    quota_resource: Mapped[str] = mapped_column(
        String(30), default="messages", server_default="messages"
    )
    quota_usage_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_quota_usage_events.id", ondelete="SET NULL"),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorProjectAuditTaskLink(Base):
    __tablename__ = "accelerator_project_audit_task_links"
    __table_args__ = (
        UniqueConstraint(
            "audit_id", "recommendation_index",
            name="uq_accelerator_project_audit_recommendation",
        ),
        UniqueConstraint("tracking_task_id", name="uq_accelerator_project_audit_task"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    audit_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_project_audits.id", ondelete="CASCADE"), index=True
    )
    recommendation_index: Mapped[int] = mapped_column(Integer)
    tracking_task_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_tracking_tasks.id", ondelete="CASCADE"), index=True
    )
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorDemoDay(Base):
    __tablename__ = "accelerator_demo_days"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    criteria: Mapped[list] = mapped_column(JSON, default=list)
    evaluation_config: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft", index=True
    )
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    finalized_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorDemoDayExpert(Base):
    __tablename__ = "accelerator_demo_day_experts"
    __table_args__ = (
        UniqueConstraint("demo_day_id", "user_id", name="uq_accelerator_demo_day_expert"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    demo_day_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_demo_days.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    invited_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorDemoDayProject(Base):
    __tablename__ = "accelerator_demo_day_projects"
    __table_args__ = (
        UniqueConstraint(
            "demo_day_id", "membership_id", name="uq_accelerator_demo_day_membership"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    demo_day_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_demo_days.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), index=True
    )
    selected_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    selection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    pitch_title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    presentation_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    video_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    score_adjustment: Mapped[float] = mapped_column(
        Numeric(6, 2), default=0, server_default="0"
    )
    manager_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str] = mapped_column(
        String(30), default="participant", server_default="participant", index=True
    )
    final_score: Mapped[float | None] = mapped_column(Numeric(6, 2), nullable=True)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorDemoDayScore(Base):
    __tablename__ = "accelerator_demo_day_scores"
    __table_args__ = (
        UniqueConstraint(
            "demo_project_id", "expert_user_id", name="uq_accelerator_demo_day_score"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    demo_project_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_demo_day_projects.id", ondelete="CASCADE"), index=True
    )
    expert_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    scores: Mapped[dict] = mapped_column(JSON, default=dict)
    normalized_score: Mapped[float] = mapped_column(Numeric(6, 2))
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    recommendation: Mapped[str] = mapped_column(String(20), index=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorMatchProfile(Base):
    """Cohort-scoped matching data for residents, trackers and experts."""

    __tablename__ = "accelerator_match_profiles"
    __table_args__ = (
        UniqueConstraint("cohort_id", "user_id", "role", name="uq_accelerator_match_profile_user_role"),
        UniqueConstraint("membership_id", name="uq_accelerator_match_profile_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), nullable=True, index=True
    )
    role: Mapped[str] = mapped_column(String(20), index=True)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    expertise: Mapped[list] = mapped_column(JSON, default=list)
    needs: Mapped[list] = mapped_column(JSON, default=list)
    industries: Mapped[list] = mapped_column(JSON, default=list)
    goals: Mapped[list] = mapped_column(JSON, default=list)
    preferred_formats: Mapped[list] = mapped_column(JSON, default=list)
    max_matches: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), index=True)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorMatch(Base):
    __tablename__ = "accelerator_matches"
    __table_args__ = (
        UniqueConstraint(
            "resident_membership_id", "counterpart_profile_id",
            name="uq_accelerator_match_resident_counterpart",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    resident_membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    counterpart_profile_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_match_profiles.id", ondelete="CASCADE"), index=True
    )
    counterpart_role: Mapped[str] = mapped_column(String(20), index=True)
    score: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active", index=True)
    tracker_assignment_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_tracker_assignments.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    ended_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorTeam(Base):
    __tablename__ = "accelerator_teams"
    __table_args__ = (
        CheckConstraint(
            "owner_membership_id IS NOT NULL OR (NOT recruiting_open AND project_id IS NULL)",
            name="ck_accelerator_team_unassigned_owner",
        ),
        Index(
            "uq_accelerator_team_active_project",
            "cohort_id",
            "project_id",
            unique=True,
            postgresql_where=text("status = 'active' AND project_id IS NOT NULL"),
            sqlite_where=text("status = 'active' AND project_id IS NOT NULL"),
        ),
        Index(
            "uq_accelerator_team_active_owner",
            "cohort_id",
            "owner_membership_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    owner_membership_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    attendance_team_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_teams.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(500))
    track: Mapped[str | None] = mapped_column(String(100), nullable=True)
    max_members: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    recruiting_open: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", index=True
    )
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorProjectMember(Base):
    """Explicit access to an imported shared passport, including secondary ideas."""
    __tablename__ = "accelerator_project_members"
    __table_args__ = (UniqueConstraint("membership_id", "project_id", name="uq_accelerator_project_member"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("accelerator_teams.id", ondelete="CASCADE"), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorTeamTrackerAssignment(Base):
    """One tracker responsible for the whole active team."""

    __tablename__ = "accelerator_team_tracker_assignments"
    __table_args__ = (
        UniqueConstraint("team_id", name="uq_accelerator_team_tracker_team"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    team_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_teams.id", ondelete="CASCADE"), index=True
    )
    tracker_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    assigned_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorTeamMember(Base):
    __tablename__ = "accelerator_team_members"
    __table_args__ = (
        Index(
            "uq_accelerator_team_member_active_membership",
            "membership_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    team_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_teams.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(
        String(20), default="member", server_default="member", index=True
    )
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    share_contact: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", index=True
    )
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    left_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorTeamInvitation(Base):
    __tablename__ = "accelerator_team_invitations"
    __table_args__ = (
        Index(
            "uq_accelerator_team_invitation_pending_invitee",
            "team_id",
            "invitee_membership_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    team_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_teams.id", ondelete="CASCADE"), index=True
    )
    invitee_membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    source_match_profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_match_profiles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    invited_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending", index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorTeamApplication(Base):
    """A resident's request to join an existing cohort team."""

    __tablename__ = "accelerator_team_applications"
    __table_args__ = (
        Index(
            "uq_accelerator_team_application_pending_membership",
            "membership_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    team_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_teams.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    desired_role: Mapped[str | None] = mapped_column(String(120), nullable=True)
    transfer_context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending", index=True
    )
    responded_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorCohortClosure(Base):
    """Explicit, auditable closing operation for one cohort."""

    __tablename__ = "accelerator_cohort_closures"
    __table_args__ = (
        UniqueConstraint("cohort_id", name="uq_accelerator_cohort_closure_cohort"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), default="preparing", server_default="preparing", index=True
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    completed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorClosureException(Base):
    """An organizer's explicit, reasoned acceptance of one closure blocker."""

    __tablename__ = "accelerator_closure_exceptions"
    __table_args__ = (
        UniqueConstraint("closure_id", "blocker_key", name="uq_accelerator_closure_exception_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    closure_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohort_closures.id", ondelete="CASCADE"), index=True
    )
    blocker_key: Mapped[str] = mapped_column(String(80), index=True)
    reason: Mapped[str] = mapped_column(Text)
    created_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorMembershipClosureDecision(Base):
    __tablename__ = "accelerator_membership_closure_decisions"
    __table_args__ = (
        UniqueConstraint(
            "closure_id", "membership_id",
            name="uq_accelerator_closure_membership_decision",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    closure_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohort_closures.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    outcome: Mapped[str] = mapped_column(String(20), index=True)
    reason: Mapped[str] = mapped_column(Text)
    decided_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorResidentSnapshot(Base):
    """Immutable resident result captured before lifecycle fields are closed."""

    __tablename__ = "accelerator_resident_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "closure_id", "membership_id",
            name="uq_accelerator_closure_membership_snapshot",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    closure_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_cohort_closures.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    checksum: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorAlumniProfile(Base):
    """Resident-controlled opt-in profile; absence/inactive means private."""

    __tablename__ = "accelerator_alumni_profiles"
    __table_args__ = (
        UniqueConstraint("membership_id", name="uq_accelerator_alumni_profile_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), index=True
    )
    headline: Mapped[str | None] = mapped_column(String(200), nullable=True)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    achievements: Mapped[list] = mapped_column(JSON, default=list)
    expertise: Mapped[list] = mapped_column(JSON, default=list)
    interests: Mapped[list] = mapped_column(JSON, default=list)
    contact_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    consented_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    opted_out_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorAlumniCheckin(Base):
    __tablename__ = "accelerator_alumni_checkins"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "period_date", name="uq_accelerator_alumni_checkin_period"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_alumni_profiles.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    period_date: Mapped[date] = mapped_column(Date, index=True)
    summary: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorModuleRuntimeOverride(Base):
    """Operational kill switch, independent from the cohort's saved config."""

    __tablename__ = "accelerator_module_runtime_overrides"
    __table_args__ = (
        UniqueConstraint(
            "scope_key", "module_key", name="uq_accelerator_runtime_scope_module"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(20), index=True)
    scope_key: Mapped[str] = mapped_column(String(80), index=True)
    accelerator_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerators.id", ondelete="CASCADE"), nullable=True, index=True
    )
    cohort_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), nullable=True, index=True
    )
    module_key: Mapped[str] = mapped_column(String(50), index=True)
    reason: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    updated_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorApplicationEvent(Base):
    __tablename__ = "accelerator_application_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("accelerator_applications.id", ondelete="CASCADE"), index=True)
    from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30), index=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorParticipantProfile(Base):
    __tablename__ = "accelerator_participant_profiles"
    __table_args__ = (
        UniqueConstraint("membership_id", name="uq_accelerator_participant_profile_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    profile: Mapped[dict] = mapped_column(JSON, default=dict)
    visibility: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorProgramStage(Base):
    __tablename__ = "accelerator_program_stages"
    __table_args__ = (
        UniqueConstraint("cohort_id", "position", name="uq_accelerator_program_stage_position"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer)
    unlock_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    required: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    completion_policy: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default=text("'{}'")
    )
    status: Mapped[str] = mapped_column(String(30), default="draft", server_default="draft", index=True)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorProgramMaterial(Base):
    __tablename__ = "accelerator_program_materials"
    __table_args__ = (
        UniqueConstraint("stage_id", "position", name="uq_accelerator_program_material_position"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stage_id: Mapped[int] = mapped_column(ForeignKey("accelerator_program_stages.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(30), default="link", server_default="link")
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer)
    required: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorProgramMaterialProgress(Base):
    __tablename__ = "accelerator_program_material_progress"
    __table_args__ = (
        UniqueConstraint("material_id", "membership_id", name="uq_accelerator_material_progress_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("accelerator_program_materials.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorProgramStageProgress(Base):
    __tablename__ = "accelerator_program_stage_progress"
    __table_args__ = (
        UniqueConstraint("stage_id", "membership_id", name="uq_accelerator_stage_progress_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stage_id: Mapped[int] = mapped_column(ForeignKey("accelerator_program_stages.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    completion_source: Mapped[str] = mapped_column(
        String(20), default="manual", server_default="manual", index=True
    )
    waiver_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    last_evaluated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AcceleratorProgramAction(Base):
    """A contextual hand-off from a program stage into an existing Pitchy tool."""

    __tablename__ = "accelerator_program_actions"
    __table_args__ = (
        UniqueConstraint("stage_id", "position", name="uq_accelerator_program_action_position"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stage_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_program_stages.id", ondelete="CASCADE"), index=True
    )
    action_type: Mapped[str] = mapped_column(String(30), index=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer)
    required: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorArtifact(Base):
    """A permissioned reference to a result owned by the main Pitchy domain."""

    __tablename__ = "accelerator_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "action_id", "membership_id", name="uq_accelerator_artifact_action_membership"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_program_actions.id", ondelete="CASCADE"), index=True
    )
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(
        String(20), default="started", server_default="started", index=True
    )
    title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_type: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    source_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    visibility: Mapped[dict] = mapped_column(JSON, default=dict)
    shared_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorHomeworkAssignment(Base):
    __tablename__ = "accelerator_homework_assignments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True)
    stage_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_program_stages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text)
    assignment_type: Mapped[str] = mapped_column(
        String(30), default="text_files", server_default="text_files", index=True
    )
    min_participants: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    require_project: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    submission_mode: Mapped[str] = mapped_column(
        String(20), default="individual", server_default="individual", index=True
    )
    quiz_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    passing_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_attempts: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    pitchy_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    pitchy_tools: Mapped[list] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(30), default="draft", server_default="draft", index=True)
    audience: Mapped[str] = mapped_column(String(30), default="cohort", server_default="cohort")
    allow_resubmit: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorHomeworkTarget(Base):
    __tablename__ = "accelerator_homework_targets"
    __table_args__ = (
        UniqueConstraint("assignment_id", "membership_id", name="uq_accelerator_homework_target_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("accelerator_homework_assignments.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorHomeworkSubmission(Base):
    __tablename__ = "accelerator_homework_submissions"
    __table_args__ = (
        Index("uq_accelerator_homework_solo", "assignment_id", "membership_id", unique=True,
              postgresql_where=text("team_id IS NULL"), sqlite_where=text("team_id IS NULL")),
        Index(
            "uq_accelerator_homework_submission_team",
            "assignment_id",
            "team_id",
            unique=True,
            postgresql_where=text("team_id IS NOT NULL"),
            sqlite_where=text("team_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("accelerator_homework_assignments.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    team_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_teams.id", ondelete="SET NULL"), nullable=True, index=True
    )
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    quiz_answers: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="submitted", server_default="submitted", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorTrackingSignalState(Base):
    __tablename__ = "accelerator_tracking_signal_states"
    __table_args__ = (
        UniqueConstraint(
            "membership_id", "fingerprint",
            name="uq_accelerator_tracking_signal_membership_fingerprint",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(
        String(20), default="open", server_default="open", index=True
    )
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorHomeworkAttempt(Base):
    __tablename__ = "accelerator_homework_attempts"
    __table_args__ = (
        UniqueConstraint("submission_id", "attempt_number", name="uq_accelerator_homework_attempt_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    submission_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_homework_submissions.id", ondelete="CASCADE"), index=True
    )
    attempt_number: Mapped[int] = mapped_column(Integer)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    quiz_answers: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    review_status: Mapped[str | None] = mapped_column(
        String(30), nullable=True, index=True
    )
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorHomeworkParticipant(Base):
    """An immutable attribution of one submitted version to a resident."""
    __tablename__ = "accelerator_homework_participants"
    __table_args__ = (UniqueConstraint("attempt_id", "membership_id", name="uq_homework_attempt_participant"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("accelerator_homework_attempts.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    granted_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class AcceleratorHomeworkException(Base):
    __tablename__ = "accelerator_homework_exceptions"
    __table_args__ = (UniqueConstraint("assignment_id", "membership_id", name="uq_homework_exception"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    assignment_id: Mapped[int] = mapped_column(ForeignKey("accelerator_homework_assignments.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    allow_individual: Mapped[bool] = mapped_column(Boolean, default=False)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reason: Mapped[str] = mapped_column(Text)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))


class AcceleratorEvent(Base):
    __tablename__ = "accelerator_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), index=True)
    stage_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_program_stages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    preview_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_type: Mapped[str] = mapped_column(
        String(30), default="webinar", server_default="webinar", index=True
    )
    host_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    event_format: Mapped[str] = mapped_column(String(20), default="online", server_default="online")
    location: Mapped[str | None] = mapped_column(String(500), nullable=True)
    meeting_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    online_platform: Mapped[str | None] = mapped_column(String(120), nullable=True)
    recording_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    venue_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    map_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_step: Mapped[str | None] = mapped_column(Text, nullable=True)
    post_materials: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="draft", server_default="draft", index=True)
    checkin_code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    checkin_opens_minutes: Mapped[int] = mapped_column(Integer, default=120, server_default="120")
    checkin_closes_minutes: Mapped[int] = mapped_column(Integer, default=180, server_default="180")
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorEventChange(Base):
    __tablename__ = "accelerator_event_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_events.id", ondelete="CASCADE"), index=True
    )
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(30), index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    before: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorEventHomeworkLink(Base):
    __tablename__ = "accelerator_event_homework_links"
    __table_args__ = (
        UniqueConstraint("event_id", "assignment_id", name="uq_accelerator_event_homework_assignment"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_events.id", ondelete="CASCADE"), index=True
    )
    assignment_id: Mapped[int] = mapped_column(
        ForeignKey("accelerator_homework_assignments.id", ondelete="CASCADE"), index=True
    )
    relation: Mapped[str] = mapped_column(
        String(20), default="after", server_default="after", index=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorAttendanceRecord(Base):
    __tablename__ = "accelerator_attendance_records"
    __table_args__ = (
        UniqueConstraint("event_id", "membership_id", name="uq_accelerator_attendance_event_membership"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("accelerator_events.id", ondelete="CASCADE"), index=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="present", server_default="present", index=True)
    checkin_method: Mapped[str] = mapped_column(String(20), default="qr", server_default="qr")
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    marked_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AcceleratorInvitation(Base):
    __tablename__ = "accelerator_invitations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("accelerator_applications.id", ondelete="CASCADE"), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorNotificationOutbox(Base):
    __tablename__ = "accelerator_notification_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    accelerator_id: Mapped[int] = mapped_column(ForeignKey("accelerators.id", ondelete="CASCADE"), index=True)
    cohort_id: Mapped[int | None] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), nullable=True, index=True)
    recipient_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    recipient_email: Mapped[str] = mapped_column(String(255), index=True)
    event_type: Mapped[str] = mapped_column(String(50), index=True)
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    available_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorNotification(Base):
    """Private in-app delivery created alongside an accelerator email event."""

    __tablename__ = "accelerator_notifications"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name="uq_accelerator_notification_idempotency"
        ),
        Index(
            "ix_accelerator_notifications_user_read_id",
            "user_id",
            "read_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    accelerator_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerators.id", ondelete="SET NULL"), nullable=True, index=True
    )
    cohort_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_cohorts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    membership_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="SET NULL"), nullable=True, index=True
    )
    event_type: Mapped[str] = mapped_column(String(80), index=True)
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    action_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_metadata: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorNotificationPreference(Base):
    __tablename__ = "accelerator_notification_preferences"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_accelerator_notification_preference_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    email_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class AcceleratorResidentQuotaOverride(Base):
    """An immutable quota assignment; newer active rows supersede older rows."""

    __tablename__ = "accelerator_resident_quota_overrides"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(20))  # individual | cohort
    limits: Mapped[dict] = mapped_column(JSON)
    starts_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorQuotaUsageEvent(Base):
    __tablename__ = "accelerator_quota_usage_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_accelerator_quota_usage_idempotency"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    quota_override_id: Mapped[int] = mapped_column(ForeignKey("accelerator_resident_quota_overrides.id", ondelete="RESTRICT"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    resource: Mapped[str] = mapped_column(String(30), index=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    idempotency_key: Mapped[str] = mapped_column(String(255))
    reference_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    reference_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AcceleratorAuditLog(Base):
    __tablename__ = "accelerator_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    accelerator_id: Mapped[int] = mapped_column(ForeignKey("accelerators.id", ondelete="CASCADE"), index=True)
    cohort_id: Mapped[int | None] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"), nullable=True, index=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(80), index=True)
    target_type: Mapped[str] = mapped_column(String(50))
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

class PromoCampaign(Base):
    __tablename__ = "promo_campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(150))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft", index=True)
    benefit_type: Mapped[str] = mapped_column(String(30), default="percent_discount")
    discount_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fixed_price: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    target_tier: Mapped[str | None] = mapped_column(String(50), nullable=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    max_redemptions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    per_user_limit: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    first_payment_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    code_mode: Mapped[str] = mapped_column(String(20), default="shared", server_default="shared")
    code_prefix: Mapped[str | None] = mapped_column(String(30), nullable=True)
    post_promo_action: Mapped[str] = mapped_column(String(30), default="none", server_default="none")
    renewal_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    renewal_price_policy: Mapped[str] = mapped_column(String(20), default="current", server_default="current")
    renewal_fixed_price: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    renewal_notice_days: Mapped[int] = mapped_column(Integer, default=3, server_default="3")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    codes: Mapped[list["PromoCode"]] = relationship(back_populates="campaign")
    redemptions: Mapped[list["PromoRedemption"]] = relationship(back_populates="campaign")


class PromoCode(Base):
    __tablename__ = "promocodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    discount_percent: Mapped[int] = mapped_column(Integer)
    target_tier: Mapped[str | None] = mapped_column(String(50), nullable=True)
    fixed_price: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    current_uses: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("promo_campaigns.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    assigned_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    payments: Mapped[list["Payment"]] = relationship(back_populates="promo_code")
    campaign: Mapped["PromoCampaign | None"] = relationship(back_populates="codes")
    redemptions: Mapped[list["PromoRedemption"]] = relationship(back_populates="promo_code")


class PromoRedemption(Base):
    __tablename__ = "promo_redemptions"
    __table_args__ = (
        UniqueConstraint("payment_id", name="uq_promo_redemptions_payment_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("promo_campaigns.id", ondelete="SET NULL"), nullable=True, index=True
    )
    promo_code_id: Mapped[int] = mapped_column(
        ForeignKey("promocodes.id", ondelete="RESTRICT"), index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    payment_id: Mapped[int | None] = mapped_column(
        ForeignKey("payments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), default="reserved", server_default="reserved", index=True)
    original_amount: Mapped[float] = mapped_column(Numeric(10, 2))
    discount_amount: Mapped[float] = mapped_column(Numeric(10, 2))
    final_amount: Mapped[float] = mapped_column(Numeric(10, 2))
    auto_renew_consent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    consent_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    consent_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    campaign: Mapped["PromoCampaign | None"] = relationship(back_populates="redemptions")
    promo_code: Mapped["PromoCode"] = relationship(back_populates="redemptions")


class SocialAccount(Base):
    __tablename__ = "social_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(50))
    provider_id: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="social_accounts")


class Analysis(Base):
    __tablename__ = "analyses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    payload_text: Mapped[str] = mapped_column(Text)
    investment_score: Mapped[int] = mapped_column(Integer)
    strengths: Mapped[list[str]] = mapped_column(JSON)
    weaknesses: Mapped[list[str]] = mapped_column(JSON)
    recommendations: Mapped[list[str]] = mapped_column(JSON)
    market_summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="analyses")


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    analysis_id: Mapped[int | None] = mapped_column(ForeignKey("analyses.id"), nullable=True)
    # Папка проекта, к которой привязан чат. NULL = чат вне проекта
    # (память папки на него не распространяется).
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    # Immutable accelerator launch context. It lets quota accounting debit the
    # exact cohort that opened the chat instead of another active cohort.
    accelerator_membership_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_memberships.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    accelerator_action_id: Mapped[int | None] = mapped_column(
        ForeignKey("accelerator_program_actions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    user: Mapped["User"] = relationship(back_populates="chat_sessions")
    messages: Mapped[list["ChatMessage"]] = relationship(back_populates="session", cascade="all, delete-orphan")
    analysis: Mapped["Analysis"] = relationship()

class RagLog(Base):
    __tablename__ = "rag_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # URLs with #:~:text= fragments routinely exceed 500 bytes (URL-encoded
    # Russian fragments balloon ~6x). Migration a7b1c2d3e4f5 widens this to TEXT.
    source_url: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(50))  # e.g. URL, CRAWL, PDF
    status: Mapped[str] = mapped_column(String(50))       # e.g. SUCCESS, FAILED
    chunks_added: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        Index(
            "uq_chat_messages_session_client_id",
            "session_id",
            "client_id",
            unique=True,
            postgresql_where=text("client_id IS NOT NULL"),
            sqlite_where=text("client_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(30))
    content: Mapped[str] = mapped_column(Text)
    thoughts: Mapped[str | None] = mapped_column(Text, nullable=True)
    sources: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    feedback: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    client_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    research_job_id: Mapped[int | None] = mapped_column(ForeignKey("research_jobs.id", ondelete="SET NULL"), nullable=True, index=True)

    session: Mapped["ChatSession"] = relationship(back_populates="messages")


class ErrorLog(Base):
    __tablename__ = "error_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    path: Mapped[str] = mapped_column(String(255))
    method: Mapped[str] = mapped_column(String(10))
    status_code: Mapped[int] = mapped_column(Integer)
    detail: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ProjectTree(Base):
    __tablename__ = "project_trees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, unique=True, index=True)
    title: Mapped[str] = mapped_column(String(500), default="Новое древо")
    source_type: Mapped[str] = mapped_column(String(50), default="text")  # text, pdf, chat
    source_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    tree_data: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(50), default="generating")  # generating, ready, error
    readiness_index: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="project_trees")
    versions: Mapped[list["ProjectVersion"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    chat_history: Mapped[list["TreeChatHistory"]] = relationship(back_populates="project", cascade="all, delete-orphan")


class ProjectVersion(Base):
    __tablename__ = "project_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project_trees.id"))
    tree_data: Mapped[dict] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(Integer)
    changed_by: Mapped[str] = mapped_column(String(50))  # "claude", "user", "gigachat"
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    project: Mapped["ProjectTree"] = relationship(back_populates="versions")


class TreeChatHistory(Base):
    __tablename__ = "tree_chat_history"
    __table_args__ = (
        Index(
            "uq_tree_chat_history_project_client_id",
            "project_id",
            "client_id",
            unique=True,
            postgresql_where=text("client_id IS NOT NULL"),
            sqlite_where=text("client_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("project_trees.id"))
    message: Mapped[str] = mapped_column(Text)
    thoughts: Mapped[str | None] = mapped_column(Text, nullable=True)
    sources: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    role: Mapped[str] = mapped_column(String(30))  # "user", "assistant"
    model_used: Mapped[str | None] = mapped_column(String(50), nullable=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    client_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    node_id: Mapped[str | None] = mapped_column(String(50), nullable=True)

    project: Mapped["ProjectTree"] = relationship(back_populates="chat_history")


class ToolResult(Base):
    __tablename__ = "tool_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    query: Mapped[str] = mapped_column(Text)
    tool_type: Mapped[str] = mapped_column(String(50))  # "quick-search", "deep-research"
    content: Mapped[str] = mapped_column(Text)
    sources: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="tool_results")


class ResearchJob(Base):
    __tablename__ = "research_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=True, index=True)
    query: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    phase: Mapped[str] = mapped_column(String(50), default="planning")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    blueprint: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    report: Mapped[str | None] = mapped_column(Text, nullable=True)
    sources: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    events: Mapped[list[dict]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped["User"] = relationship(back_populates="research_jobs")
    research_sources: Mapped[list["ResearchSource"]] = relationship(back_populates="job", cascade="all, delete-orphan", passive_deletes=True)
    claims: Mapped[list["ResearchClaim"]] = relationship(back_populates="job", cascade="all, delete-orphan", passive_deletes=True)


class ResearchSource(Base):
    __tablename__ = "research_sources"
    __table_args__ = (UniqueConstraint("job_id", "url", name="uq_research_source_job_url"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("research_jobs.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(30), default="web")
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relevance_score: Mapped[float | None] = mapped_column(Numeric(8, 6), nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    job: Mapped["ResearchJob"] = relationship(back_populates="research_sources")
    evidence: Mapped[list["ResearchEvidence"]] = relationship(back_populates="source", cascade="all, delete-orphan", passive_deletes=True)


class ResearchClaim(Base):
    __tablename__ = "research_claims"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("research_jobs.id", ondelete="CASCADE"), index=True)
    claim: Mapped[str] = mapped_column(Text)
    value_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit: Mapped[str | None] = mapped_column(String(80), nullable=True)
    period: Mapped[str | None] = mapped_column(String(160), nullable=True)
    geography: Mapped[str | None] = mapped_column(String(160), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="unverified")
    confidence: Mapped[float] = mapped_column(Numeric(4, 3), default=0)
    is_estimate: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    job: Mapped["ResearchJob"] = relationship(back_populates="claims")
    evidence: Mapped[list["ResearchEvidence"]] = relationship(back_populates="claim", cascade="all, delete-orphan", passive_deletes=True)


class ResearchEvidence(Base):
    __tablename__ = "research_evidence"
    __table_args__ = (UniqueConstraint("claim_id", "source_id", name="uq_claim_source_evidence"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    claim_id: Mapped[int] = mapped_column(ForeignKey("research_claims.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("research_sources.id", ondelete="CASCADE"), index=True)
    passage: Mapped[str] = mapped_column(Text)
    supports: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    claim: Mapped["ResearchClaim"] = relationship(back_populates="evidence")
    source: Mapped["ResearchSource"] = relationship(back_populates="evidence")

class Grant(Base):
    """Каталог грантовых/акселерационных программ.

    Поля geo/stages/sectors/entity_types — критерии для матчинга с
    паспортом проекта (hard-фильтры). amount/deadline — для карточки и
    блока «сейчас идёт».
    """
    __tablename__ = "grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    organization: Mapped[str | None] = mapped_column(String(300), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Для агрегаторов url остаётся страницей обнаружения (и ключом дедупа),
    # а пользователю показываем внешний первоисточник/регистрацию.
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    registration_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Логотип организации-грантодателя. Заполняется парсером/админкой; если не
    # задан явно — выводится из домена сайта программы (favicon).
    logo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_min: Mapped[float | None] = mapped_column(Numeric(14, 2), nullable=True)
    amount_max: Mapped[float | None] = mapped_column(Numeric(14, 2), nullable=True)
    # Гео-охват: "RF" (вся Россия) или код региона ("MSK", "SPB", ...).
    geo: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Локация программы: точный адрес очного мероприятия или город/формат
    # («Москва», «Онлайн»). Для справочных категорий (мероприятия/питчи).
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_format: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Структурные данные справочной карточки: agenda, speakers,
    # participation_terms. JSON позволяет расширять карточку без потери данных.
    event_details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # JSON-списки критериев. Пустой список = «без ограничений по критерию».
    stages: Mapped[list[str]] = mapped_column(JSON, default=list)          # pre-seed, seed, ...
    sectors: Mapped[list[str]] = mapped_column(JSON, default=list)         # it, biotech, ...
    entity_types: Mapped[list[str]] = mapped_column(JSON, default=list)    # ИП, ООО, самозанятый, физлицо
    requirements: Mapped[dict | None] = mapped_column(JSON, nullable=True) # доп. условия / поля заявки
    # Шаблон заявки под этот грант (структура разделов: static/generated/user_input).
    # NULL → дефолт из grant_templates.select_application_template (по названию/орг).
    application_template: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    opens_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(30), default="open")  # open, upcoming, closed
    # Тип программы для разбивки каталога по категориям:
    # grant / contest / accelerator / event / pitch / support_measure / investor.
    category: Mapped[str] = mapped_column(String(30), default="grant", server_default="grant", index=True)
    source: Mapped[str] = mapped_column(String(50), default="manual")  # manual, parsed
    # Модерация авто-обнаруженных грантов: approved (виден в каталоге),
    # pending (в очереди на проверку), rejected (скрыт). Ручные/старые гранты —
    # approved по умолчанию (server_default в миграции), поэтому не пропадают.
    moderation: Mapped[str] = mapped_column(String(20), default="approved", server_default="approved", index=True)
    # Источник авто-обнаружения, если грант найден краулером (provenance, nullable).
    source_id: Mapped[int | None] = mapped_column(ForeignKey("grant_sources.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    applications: Mapped[list["GrantApplication"]] = relationship(back_populates="grant", cascade="all, delete-orphan", passive_deletes=True)


class GrantApplication(Base):
    """Сгенерированная заявка проекта на грант.

    content — секции заявки (JSON: {"problem": "...", "budget": "..."}).
    Генерируется из паспорта; после генерации часть полей (legal/реквизиты)
    может писаться обратно в паспорт.
    """
    __tablename__ = "grant_applications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    grant_id: Mapped[int] = mapped_column(ForeignKey("grants.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="draft")  # draft, generated, submitted
    # CRM-стадия воронки «Мои гранты», отдельно от content-lifecycle `status`:
    # interested → preparing → submitted → won / rejected.
    stage: Mapped[str] = mapped_column(String(30), default="preparing", server_default="preparing")
    content: Mapped[dict] = mapped_column(JSON, default=dict)
    match_score: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    grant: Mapped["Grant"] = relationship(back_populates="applications")


class GrantMatchCache(Base):
    """Кэш результата матчинга паспорт↔грант, чтобы не пересчитывать на
    каждый рендер списка. Инвалидируется при изменении паспорта."""
    __tablename__ = "grant_match_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    grant_id: Mapped[int] = mapped_column(ForeignKey("grants.id", ondelete="CASCADE"), index=True)
    score: Mapped[int] = mapped_column(Integer, default=0)        # 0..100
    hard_pass: Mapped[bool] = mapped_column(Boolean, default=False)
    reasons: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {"matched": [...], "missing": [...]}
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class GrantSource(Base):
    """Источник для авто-обнаружения грантов (#20).

    Админ добавляет официальные страницы/каталоги программ в админке.
    Фоновый обходчик раз в сутки парсит включённые источники и кладёт
    найденные программы в очередь модерации (Grant.moderation='pending').
    """
    __tablename__ = "grant_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(Text)
    # listing — страница со списком программ (обходим ссылки внутри);
    # page — одна страница одной программы (парсим как есть).
    kind: Mapped[str] = mapped_column(String(20), default="listing", server_default="listing")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Максимум программ за один проход — защита от взрывного парсинга.
    max_items: Mapped[int] = mapped_column(Integer, default=6, server_default="6")
    last_crawled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AdminAuditLog(Base):
    """Append-only record of admin actions.

    Stores the admin's email and target id as a snapshot so the trail
    survives even if the acting admin (or their target) is deleted later.
    No FK with CASCADE — we want history, not garbage collection.
    """
    __tablename__ = "admin_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    admin_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    target_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class AudienceSimulationCampaign(Base):
    """Time-bounded access policy for a private Pitchy exhibition campaign."""
    __tablename__ = "audience_simulation_campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft", index=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    settings: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AudienceSimulationRun(Base):
    """Persisted run snapshot, event log, and result for a campaign visitor."""
    __tablename__ = "audience_simulation_runs"
    __table_args__ = (
        Index("ix_audience_sim_runs_campaign_created", "campaign_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("audience_simulation_campaigns.id", ondelete="CASCADE"), index=True)
    owner_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    access_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(40), default="preparing", server_default="preparing", index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    idea: Mapped[str] = mapped_column(Text)
    audience: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[str | None] = mapped_column(String(300), nullable=True)
    input_data: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    evidence: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    findings: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    selection: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    responses: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    aggregate: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    events: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    config_snapshot: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AudienceSimulationPersona(Base):
    """Versioned synthetic persona bank used to compose audience panels."""
    __tablename__ = "audience_simulation_personas"
    __table_args__ = (
        UniqueConstraint("dataset_id", "persona_id", name="uq_audience_sim_personas_dataset_persona"),
        Index("ix_audience_sim_personas_dataset_market", "dataset_id", "market"),
        Index("ix_audience_sim_personas_dataset_label", "dataset_id", "profile_label"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String(100), nullable=False)
    persona_id: Mapped[str] = mapped_column(String(40), nullable=False)
    profile_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    market: Mapped[str] = mapped_column(String(30), nullable=False)
    profile_label: Mapped[str] = mapped_column(String(240), nullable=False)
    profile_data: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=text("CURRENT_TIMESTAMP"))


class AudienceSimulationParticipant(Base):
    """Campaign claim, private leaderboard score, consent, and reward state."""
    __tablename__ = "audience_simulation_participants"
    __table_args__ = (
        UniqueConstraint("campaign_id", "user_id", name="uq_audience_sim_campaign_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("audience_simulation_campaigns.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("audience_simulation_runs.id", ondelete="RESTRICT"), unique=True)
    consent_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    consent_version: Mapped[str] = mapped_column(String(40), default="forum-2026-v1", server_default="forum-2026-v1")
    campaign_badge: Mapped[str] = mapped_column(String(200), default="Форум «Цифровые решения»")
    event_score: Mapped[float | None] = mapped_column(Numeric(6, 2), nullable=True)
    score_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reward_status: Mapped[str] = mapped_column(String(30), default="not_issued", server_default="not_issued")
    reward_issued_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reward_issued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AudienceSimulationAccessToken(Base):
    """Hashed, expiring one-use token for viewing or claiming a saved run."""
    __tablename__ = "audience_simulation_access_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("audience_simulation_runs.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    purpose: Mapped[str] = mapped_column(String(20), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    claimed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AcceleratorAttendanceCorrection(Base):
    __tablename__ = "accelerator_attendance_corrections"
    __table_args__ = (
        Index("ix_attendance_corrections_queue", "cohort_id", "status", "created_at"),
        Index("uq_attendance_correction_pending", "membership_id", "event_id", unique=True,
              postgresql_where=text("status = 'pending'"), sqlite_where=text("status = 'pending'")),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cohort_id: Mapped[int] = mapped_column(ForeignKey("accelerator_cohorts.id", ondelete="CASCADE"))
    membership_id: Mapped[int] = mapped_column(ForeignKey("accelerator_memberships.id", ondelete="CASCADE"), index=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("accelerator_events.id", ondelete="CASCADE"), index=True)
    full_name: Mapped[str] = mapped_column(String(200))
    was_present: Mapped[bool] = mapped_column(Boolean)
    description: Mapped[str] = mapped_column(Text)
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
