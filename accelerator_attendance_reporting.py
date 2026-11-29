"""Shared attendance totals for residents, staff reports and cohort analytics."""
from collections import defaultdict
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import select

from accelerator_team_roster import attendance_team_roster, separate_teams_for_event
from models import (
    AcceleratorAttendanceRecord, AcceleratorCohort, AcceleratorEvent,
    AcceleratorMembership, AcceleratorTeam,
)


async def validate_attendance_policy(db, cohort_id, policy):
    if policy is None or not policy.event_ids:
        return
    ids = set((await db.execute(select(AcceleratorEvent.id).where(
        AcceleratorEvent.cohort_id == cohort_id,
        AcceleratorEvent.id.in_(policy.event_ids),
    ))).scalars())
    if ids != set(policy.event_ids):
        raise HTTPException(422, "Все мероприятия расчёта должны принадлежать этому потоку")
    if policy.excluded_events_by_team:
        team_ids = set((await db.execute(select(AcceleratorTeam.id).where(
            AcceleratorTeam.cohort_id == cohort_id,
            AcceleratorTeam.id.in_(policy.excluded_events_by_team),
        ))).scalars())
        if team_ids != set(policy.excluded_events_by_team):
            raise HTTPException(422, "Все команды с исключениями должны принадлежать этому потоку")
    if policy.separate_events_by_team:
        linked_ids = set(await db.scalars(select(AcceleratorTeam.id).where(
            AcceleratorTeam.cohort_id == cohort_id,
            AcceleratorTeam.id.in_(policy.separate_events_by_team),
            AcceleratorTeam.attendance_team_id.is_not(None),
        )))
        if linked_ids != set(policy.separate_events_by_team):
            raise HTTPException(422, "Раздельный зачёт доступен связанным командам этого потока")
    if policy.ignored_record_versions:
        if await db.scalar(select(AcceleratorAttendanceRecord.id).where(
            AcceleratorAttendanceRecord.id.in_(policy.ignored_record_versions),
            AcceleratorAttendanceRecord.event_id.not_in(policy.event_ids),
        ).limit(1)):
            raise HTTPException(422, "Исключённые отметки должны принадлежать мероприятиям плана")


def attendance_percent(present, total, policy):
    if not total:
        return None
    decimals = (policy or {}).get("percent_decimals", 0)
    return round(present * 100 / total, decimals) if decimals else round(present * 100 / total)


async def _attendance_teams(db, cohorts):
    team_cohorts = [cohort.id for cohort in cohorts.values() if cohort.attendance_scope == "team"]
    if not team_cohorts:
        return {}
    roster = attendance_team_roster()
    links = (await db.execute(select(AcceleratorMembership.id, roster.c.team_id).join(
        AcceleratorMembership, AcceleratorMembership.id == roster.c.membership_id,
    ).where(
        roster.c.cohort_id.in_(team_cohorts),
        AcceleratorMembership.cohort_id == roster.c.cohort_id,
        AcceleratorMembership.role == "resident",
        AcceleratorMembership.status.in_(("enrolled", "completed")),
    ))).all()
    return dict(links)


async def effective_attendance_records(db, memberships, event_ids, *, cohorts=None, team_by_member=None):
    if not memberships or not event_ids:
        return {}
    if cohorts is None:
        cohorts = {cohort.id: cohort for cohort in (await db.execute(select(AcceleratorCohort).where(
            AcceleratorCohort.id.in_({member.cohort_id for member in memberships}),
        ))).scalars()}
    if team_by_member is None:
        team_by_member = await _attendance_teams(db, cohorts)
    member_ids = {member.id for member in memberships} | set(team_by_member)
    records = (await db.execute(select(AcceleratorAttendanceRecord).where(
        AcceleratorAttendanceRecord.membership_id.in_(member_ids),
        AcceleratorAttendanceRecord.event_id.in_(event_ids),
    ).order_by(AcceleratorAttendanceRecord.updated_at, AcceleratorAttendanceRecord.id))).scalars().all()
    independent = defaultdict(set)
    ignored_versions = {}
    for cohort in cohorts.values():
        policy = cohort.attendance_policy or {}
        ignored_versions.update({int(record_id): stamp for record_id, stamp in policy.get("ignored_record_versions", {}).items()})
        if cohort.attendance_scope == "team" and policy.get("separate_events_by_team"):
            for event_id in event_ids:
                independent[event_id].update(separate_teams_for_event(policy, event_id))
    independent = {event_id: teams for event_id, teams in independent.items() if teams}
    direct_teams = {}
    if independent:
        roster = attendance_team_roster()
        direct_teams = dict((await db.execute(select(roster.c.membership_id, roster.c.direct_team_id).where(
            roster.c.membership_id.in_(team_by_member),
        ))).all())

    def group_key(member_id, event_id=None):
        direct_team = direct_teams.get(member_id)
        if direct_team in independent.get(event_id, ()):
            return "team", direct_team
        if member_id in team_by_member:
            return "team", team_by_member[member_id]
        return "member", member_id

    grouped = defaultdict(dict)
    for record in records:
        if record.id in ignored_versions and record.updated_at and record.updated_at.isoformat() == ignored_versions[record.id]:
            continue
        marks = grouped[group_key(record.membership_id, record.event_id)]
        previous = marks.get(record.event_id)
        if previous is None or record.status == "present" or previous.status != "present":
            marks[record.event_id] = record
    if not independent:
        return {member.id: grouped[group_key(member.id)] for member in memberships}
    result = {}
    for member in memberships:
        marks = {eid: record for eid, record in grouped[group_key(member.id)].items() if eid not in independent}
        for event_id in independent:
            record = grouped[group_key(member.id, event_id)].get(event_id)
            if record is not None:
                marks[event_id] = record
        result[member.id] = marks
    return result


async def attendance_summaries(db, memberships, *, now=None, context=None):
    if not memberships:
        return {}
    now = now or datetime.utcnow()
    cohorts = {cohort.id: cohort for cohort in (await db.execute(select(AcceleratorCohort).where(
        AcceleratorCohort.id.in_({member.cohort_id for member in memberships}),
    ))).scalars()}
    events = (await db.execute(select(AcceleratorEvent).where(
        AcceleratorEvent.cohort_id.in_(cohorts),
        AcceleratorEvent.status.in_(("published", "completed")),
        AcceleratorEvent.ends_at <= now,
    ))).scalars().all()
    event_ids = defaultdict(set)
    for event in events:
        policy = cohorts[event.cohort_id].attendance_policy
        if not policy or event.id in policy["event_ids"]:
            event_ids[event.cohort_id].add(event.id)
    selected_events = set().union(*event_ids.values()) if event_ids else set()
    team_by_member = await _attendance_teams(db, cohorts)
    records = await effective_attendance_records(db, memberships, selected_events, cohorts=cohorts, team_by_member=team_by_member)
    if context is not None:
        context.update(events=events, records=records, team_by_member=team_by_member)
    summaries = {}
    for member in memberships:
        cohort = cohorts[member.cohort_id]
        policy = cohort.attendance_policy
        exclusions = policy.get("excluded_events_by_team", {}) if policy else {}
        team_id = team_by_member.get(member.id)
        excluded = set(exclusions.get(str(team_id), exclusions.get(team_id, []))) if team_id else set()
        selected = event_ids[cohort.id] - excluded
        member_records = records.get(member.id, {})
        weights = {int(event_id): weight for event_id, weight in (policy or {}).get("event_weights", {}).items()}
        attended = sum(weights.get(event_id, 1) for event_id, record in member_records.items() if event_id in selected and record.status == "present")
        marked_count = sum(weights.get(event_id, 1) for event_id in member_records if event_id in selected)
        total = policy["planned_events"] - sum(weights.get(event_id, 1) for event_id in excluded) if policy else len(selected)
        summaries[member.id] = {
            "present": attended, "marked": marked_count, "total": total,
            "unmarked": total - marked_count,
            "percent": attendance_percent(attended, total, policy),
            "past_events": sum(weights.get(event_id, 1) for event_id in selected), "basis": "planned" if policy else "past",
        }
    return summaries
