from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class AcceleratorTeamCreate(BaseModel):
    name: str = Field(min_length=2, max_length=500)
    max_members: int = Field(default=5, ge=1, le=20)


class AcceleratorTeamProjectAttach(BaseModel):
    project_id: int = Field(gt=0)


class AcceleratorTeamCandidateLookup(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class AcceleratorTeamUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=500)
    max_members: int | None = Field(default=None, ge=1, le=20)
    recruiting_open: bool | None = None
    status: Literal["archived"] | None = None
    reason: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def require_change(self):
        if not ({"name", "max_members", "recruiting_open", "status"} & self.model_fields_set):
            raise ValueError("Укажите изменение команды")
        return self


class AcceleratorTeamInvitationCreate(BaseModel):
    counterpart_profile_id: int | None = Field(default=None, gt=0)
    membership_id: int | None = Field(default=None, gt=0)
    message: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def require_candidate(self):
        if self.counterpart_profile_id is None and self.membership_id is None:
            raise ValueError("Укажите участника для приглашения")
        return self


class TeamTransferConsent(BaseModel):
    leave_current_team: bool = False
    expected_current_team_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def require_source_team(self):
        if self.leave_current_team and self.expected_current_team_id is None:
            raise ValueError("Укажите текущую команду для подтверждения перехода")
        return self


class AcceleratorTeamInvitationUpdate(TeamTransferConsent):
    status: Literal["accepted", "declined"]


class AcceleratorTeamApplicationCreate(TeamTransferConsent):
    message: str | None = Field(default=None, max_length=1000)
    desired_role: str | None = Field(default=None, max_length=120)


class AcceleratorTeamApplicationUpdate(BaseModel):
    status: Literal["accepted", "declined", "cancelled"]


class AcceleratorTeamCaptainTransfer(BaseModel):
    membership_id: int = Field(gt=0)


class AcceleratorTeamTrackerAssign(BaseModel):
    tracker_user_id: int = Field(gt=0)


class AcceleratorTeamMemberUpdate(BaseModel):
    role: Literal["cofounder", "member"] | None = None
    title: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def require_change(self):
        if not ({"role", "title"} & self.model_fields_set):
            raise ValueError("Укажите роль или зону ответственности")
        return self


class AcceleratorTeamContactUpdate(BaseModel):
    share_contact: bool


class AcceleratorTeamPerson(BaseModel):
    id: int
    name: str
    email: str | None = None


class AcceleratorTeamProject(BaseModel):
    id: int
    name: str


class AcceleratorTeamMemberResponse(BaseModel):
    id: int
    membership_id: int
    role: Literal["owner", "cofounder", "member"]
    title: str | None = None
    status: Literal["active", "left"]
    share_contact: bool
    person: AcceleratorTeamPerson


class AcceleratorTeamBrief(BaseModel):
    id: int
    name: str
    project: AcceleratorTeamProject | None = None


class AcceleratorTeamInvitee(BaseModel):
    membership_id: int
    name: str
    email: str | None = None


class AcceleratorTeamInvitationResponse(BaseModel):
    id: int
    team_id: int
    status: Literal["pending", "accepted", "declined", "cancelled", "expired"]
    message: str | None = None
    expires_at: datetime
    created_at: datetime
    team: AcceleratorTeamBrief
    invitee: AcceleratorTeamInvitee
    invited_by: AcceleratorTeamPerson
    counterpart_profile_id: int | None = None
    can_respond: bool
    can_cancel: bool


class AcceleratorTeamResponse(BaseModel):
    id: int
    name: str
    status: Literal["active", "archived"]
    max_members: int
    attendance_percent: int | float | None = None
    recruiting_open: bool = True
    owner_membership_id: int | None = None
    track: str | None = None
    project: AcceleratorTeamProject | None = None
    project_attached: bool = False
    project_state: Literal["project_pending", "active"] = "project_pending"
    tracker: AcceleratorTeamPerson | None = None
    can_manage: bool
    can_attach_project: bool = False
    members: list[AcceleratorTeamMemberResponse]
    pending_invitations: list[AcceleratorTeamInvitationResponse]


class AcceleratorMembershipTeamResponse(BaseModel):
    team: AcceleratorTeamResponse | None = None
    additional_teams: list[AcceleratorTeamResponse] = Field(default_factory=list)
    invitations: list[AcceleratorTeamInvitationResponse]
    can_create: bool = False
    transfer: dict | None = None


class AcceleratorTeamListResponse(BaseModel):
    teams: list[AcceleratorTeamResponse]


class AcceleratorTeamInvitationListResponse(BaseModel):
    invitations: list[AcceleratorTeamInvitationResponse]
