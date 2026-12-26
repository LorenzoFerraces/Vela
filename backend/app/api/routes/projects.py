"""Project and team membership API."""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user,
    get_db,
    get_orchestrator,
    get_traffic_router,
    require_instructor,
)
from app.api.schemas import (
    IncomingProjectInvitationPublic,
    InvitableRoleLiteral,
    MyProjectRolePublic,
    PreviewPublic,
    ProjectComputeQuotaPublic,
    ProjectComputeQuotaUpdate,
    ProjectCreate,
    ProjectInvitationCreate,
    ProjectInvitationPublic,
    ProjectMemberPublic,
    ProjectMemberUpdate,
    ProjectPublic,
    ProjectRoleLiteral,
    ProjectStorageQuotaPublic,
    ProjectStorageQuotaUpdate,
)
from app.core.audit.service import emit_audit_log
from app.core.containers.orchestrator import ContainerOrchestrator
from app.core.exceptions import (
    ProjectAccessDeniedError,
    TeamComputeQuotaError,
    TeamStorageQuotaError,
)
from app.core.previews import teardown_preview
from app.core.projects import (
    ProjectRole,
    accept_invitation,
    cancel_invitation,
    create_invitation,
    create_shared_project,
    get_membership,
    leave_project,
    list_incoming_invitations_for_user,
    list_members,
    list_pending_invitations_for_project,
    list_projects_for_user,
    owner_email_for_project,
    reject_invitation,
    remove_member,
    require_membership,
    require_project,
    update_member_role,
)
from app.core.quotas import (
    TeamStorageQuotaSummary,
    environment_compute_ceilings,
    environment_quota_bytes,
    format_gib,
    team_compute_quota_summary,
    team_storage_quota_summary,
)
from app.core.traffic.traffic_router import TrafficRouter
from app.db.models import PreviewDeploy, User

router = APIRouter()


def _project_public(
    *,
    project_id: uuid.UUID,
    name: str,
    is_personal: bool,
    role: str,
    owner_email: str,
    storage_quota_bytes: int | None,
) -> ProjectPublic:
    return ProjectPublic(
        id=project_id,
        name=name,
        is_personal=is_personal,
        role=cast(ProjectRoleLiteral, role),
        owner_email=owner_email,
        storage_quota_bytes=storage_quota_bytes,
    )


@router.get("/", response_model=list[ProjectPublic])
async def list_user_projects(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[ProjectPublic]:
    rows = await list_projects_for_user(session, current_user.id)
    return [
        _project_public(
            project_id=row.project.id,
            name=row.project.name,
            is_personal=row.project.is_personal,
            role=row.role.value,
            owner_email=row.owner_email,
            storage_quota_bytes=row.project.storage_quota_bytes,
        )
        for row in rows
    ]


@router.post("/", response_model=ProjectPublic, status_code=status.HTTP_201_CREATED)
async def create_user_project(
    body: ProjectCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectPublic:
    row = await create_shared_project(
        session,
        user_id=current_user.id,
        name=body.name,
    )
    return _project_public(
        project_id=row.project.id,
        name=row.project.name,
        is_personal=row.project.is_personal,
        role=row.role.value,
        owner_email=row.owner_email,
        storage_quota_bytes=row.project.storage_quota_bytes,
    )


@router.get("/invitations/incoming", response_model=list[IncomingProjectInvitationPublic])
async def list_incoming_invitations(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[IncomingProjectInvitationPublic]:
    rows = await list_incoming_invitations_for_user(session, current_user.id)
    return [
        IncomingProjectInvitationPublic(
            id=row.invitation_id,
            project_id=row.project_id,
            project_name=row.project_name,
            inviter_email=row.inviter_email,
            role=cast(InvitableRoleLiteral, row.role.value),
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.post(
    "/invitations/{invitation_id}/accept",
    response_model=ProjectPublic,
    status_code=status.HTTP_200_OK,
)
async def accept_project_invitation(
    invitation_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectPublic:
    row = await accept_invitation(
        session, invitation_id=invitation_id, user_id=current_user.id
    )
    return _project_public(
        project_id=row.project.id,
        name=row.project.name,
        is_personal=row.project.is_personal,
        role=row.role.value,
        owner_email=row.owner_email,
        storage_quota_bytes=row.project.storage_quota_bytes,
    )


@router.post("/invitations/{invitation_id}/reject", status_code=status.HTTP_204_NO_CONTENT)
async def reject_project_invitation(
    invitation_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await reject_invitation(
        session, invitation_id=invitation_id, user_id=current_user.id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{project_id}", response_model=ProjectPublic)
async def get_project(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectPublic:
    membership = await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    project = await require_project(session, project_id)
    owner_email = await owner_email_for_project(session, project_id)
    return _project_public(
        project_id=project.id,
        name=project.name,
        is_personal=project.is_personal,
        role=ProjectRole(membership.role).value,
        owner_email=owner_email,
        storage_quota_bytes=project.storage_quota_bytes,
    )


def _storage_quota_public(
    summary: TeamStorageQuotaSummary,
) -> ProjectStorageQuotaPublic:
    """Map a TeamStorageQuotaSummary onto the ProjectStorageQuotaPublic response."""
    return ProjectStorageQuotaPublic(
        quota_bytes=summary.quota_bytes,
        used_bytes=summary.used_bytes,
        container_disk_bytes=summary.container_disk_bytes,
        uploads_bytes=summary.uploads_bytes,
        over_quota=summary.over_quota,
        source=summary.source,
    )


@router.get("/{project_id}/storage-quota", response_model=ProjectStorageQuotaPublic)
async def get_project_storage_quota(
    project_id: uuid.UUID,
    orchestrator: Annotated[ContainerOrchestrator, Depends(get_orchestrator)],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectStorageQuotaPublic:
    """Return the team's storage quota summary (members only)."""
    membership = await get_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    if membership is None:
        raise ProjectAccessDeniedError(
            "You must be a member of this team to view its storage quota."
        )
    project = await require_project(session, project_id)
    summary = await team_storage_quota_summary(session, orchestrator, project)
    return _storage_quota_public(summary)


@router.patch(
    "/{project_id}/storage-quota", response_model=ProjectStorageQuotaPublic
)
async def update_project_storage_quota(
    project_id: uuid.UUID,
    body: ProjectStorageQuotaUpdate,
    orchestrator: Annotated[ContainerOrchestrator, Depends(get_orchestrator)],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectStorageQuotaPublic:
    """Set the team storage quota (owner only) and return the updated summary."""
    membership = await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    if ProjectRole(membership.role) != ProjectRole.OWNER:
        raise ProjectAccessDeniedError(
            "Only the team owner can change the storage quota."
        )
    project = await require_project(session, project_id)
    requested = body.storage_quota_bytes
    if requested is not None:
        platform_quota = environment_quota_bytes()
        if platform_quota is not None and requested > platform_quota:
            raise TeamStorageQuotaError(
                "Team quota cannot exceed the platform limit "
                f"of {format_gib(platform_quota)}."
            )
    project.storage_quota_bytes = requested
    await session.commit()
    await session.refresh(project)
    summary = await team_storage_quota_summary(session, orchestrator, project)
    return _storage_quota_public(summary)


@router.get("/{project_id}/compute-quota", response_model=ProjectComputeQuotaPublic)
async def get_project_compute_quota(
    project_id: uuid.UUID,
    orchestrator: Annotated[ContainerOrchestrator, Depends(get_orchestrator)],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectComputeQuotaPublic:
    """Return the team's compute quota usage and ceilings (members only)."""
    membership = await get_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    if membership is None:
        raise ProjectAccessDeniedError(
            "You must be a member of this team to view its compute quota."
        )
    project = await require_project(session, project_id)
    summary = await team_compute_quota_summary(session, orchestrator, project)
    return ProjectComputeQuotaPublic(
        max_running_containers=project.max_running_containers,
        max_cpu_millicores=project.max_cpu_millicores,
        max_memory_bytes=project.max_memory_bytes,
        max_deploys_per_hour=project.max_deploys_per_hour,
        used_running_containers=summary.usage.running_containers,
        used_cpu_millicores=summary.usage.cpu_millicores,
        used_memory_bytes=summary.usage.memory_bytes,
        used_deploys_per_hour=summary.usage.deploys_per_hour,
        platform_ceiling=summary.ceilings,
    )


@router.patch(
    "/{project_id}/compute-quota", response_model=ProjectComputeQuotaPublic
)
async def update_project_compute_quota(
    project_id: uuid.UUID,
    body: ProjectComputeQuotaUpdate,
    orchestrator: Annotated[ContainerOrchestrator, Depends(get_orchestrator)],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectComputeQuotaPublic:
    """Set team compute quotas (owner only), clamped to the platform ceilings."""
    membership = await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    if ProjectRole(membership.role) != ProjectRole.OWNER:
        raise ProjectAccessDeniedError(
            "Only the team owner can change compute quotas."
        )
    project = await require_project(session, project_id)
    ceilings = environment_compute_ceilings()
    for field, value in body.model_dump(exclude_unset=True).items():
        if value is not None:
            ceiling = ceilings[field.replace("max_", "")]
            if ceiling is not None and value > ceiling:
                raise TeamComputeQuotaError(
                    f"{field} cannot exceed the platform ceiling of {ceiling}"
                )
        setattr(project, field, value)
    await session.commit()
    return await get_project_compute_quota(project_id, orchestrator, current_user, session)


@router.get("/{project_id}/members", response_model=list[ProjectMemberPublic])
async def list_project_members(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[ProjectMemberPublic]:
    await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    rows = await list_members(session, project_id)
    return [
        ProjectMemberPublic(
            user_id=row.user_id,
            email=row.email,
            role=row.role.value,
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.get("/{project_id}/members/me", response_model=MyProjectRolePublic)
async def get_my_project_role(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> MyProjectRolePublic:
    membership = await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    return MyProjectRolePublic(
        project_id=project_id,
        role=ProjectRole(membership.role).value,
    )


@router.get("/{project_id}/previews", response_model=list[PreviewPublic])
async def list_project_previews(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[PreviewPublic]:
    await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    rows = (await session.execute(
        select(PreviewDeploy)
        .where(PreviewDeploy.project_id == project_id)
        .order_by(PreviewDeploy.created_at.desc())
    )).scalars().all()
    return [PreviewPublic.model_validate(row) for row in rows]


@router.delete(
    "/{project_id}/previews/{preview_id}",
    response_model=PreviewPublic,
)
async def revoke_project_preview(
    project_id: uuid.UUID,
    preview_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
    orchestrator: Annotated[ContainerOrchestrator, Depends(get_orchestrator)],
    traffic_router: Annotated[TrafficRouter, Depends(get_traffic_router)],
) -> PreviewPublic:
    await require_membership(
        session, project_id=project_id, user_id=current_user.id
    )
    row = (await session.execute(
        select(PreviewDeploy)
        .where(PreviewDeploy.id == preview_id, PreviewDeploy.project_id == project_id)
        .with_for_update()
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Preview not found.")
    await teardown_preview(session, row, orchestrator, traffic_router, status="closed")
    await session.commit()
    return PreviewPublic.model_validate(row)


@router.patch(
    "/{project_id}/members/{user_id}",
    response_model=ProjectMemberPublic,
)
async def patch_project_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    body: ProjectMemberUpdate,
    current_user: Annotated[User, Depends(require_instructor)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectMemberPublic:
    await emit_audit_log(
        session,
        user_id=current_user.id,
        action="project.member_role_changed",
        target_type="project",
        target_id=str(project_id),
        details={"changed_user_id": str(user_id)},
    )
    row = await update_member_role(
        session,
        project_id=project_id,
        actor_user_id=current_user.id,
        target_user_id=user_id,
        role=ProjectRole(body.role),
    )
    return ProjectMemberPublic(
        user_id=row.user_id,
        email=row.email,
        role=row.role.value,
        created_at=row.created_at,
    )


@router.delete(
    "/{project_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_project_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_instructor)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await emit_audit_log(
        session,
        user_id=current_user.id,
        action="project.member_removed",
        target_type="project",
        target_id=str(project_id),
        details={"removed_user_id": str(user_id)},
    )
    await remove_member(
        session,
        project_id=project_id,
        actor_user_id=current_user.id,
        target_user_id=user_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{project_id}/leave", status_code=status.HTTP_204_NO_CONTENT)
async def leave_user_project(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await leave_project(
        session,
        project_id=project_id,
        user_id=current_user.id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{project_id}/invitations", response_model=list[ProjectInvitationPublic])
async def list_project_invitations(
    project_id: uuid.UUID,
    _current_user: Annotated[User, Depends(require_instructor)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[ProjectInvitationPublic]:
    rows = await list_pending_invitations_for_project(session, project_id)
    return [
        ProjectInvitationPublic(
            id=row.invitation_id,
            invitee_user_id=row.invitee_user_id,
            email=row.email,
            role=cast(InvitableRoleLiteral, row.role.value),
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.post(
    "/{project_id}/invitations",
    response_model=ProjectInvitationPublic,
    status_code=status.HTTP_201_CREATED,
)
async def create_project_invitation(
    project_id: uuid.UUID,
    body: ProjectInvitationCreate,
    current_user: Annotated[User, Depends(require_instructor)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> ProjectInvitationPublic:
    await emit_audit_log(
        session,
        user_id=current_user.id,
        action="project.invitation_created",
        target_type="project",
        target_id=str(project_id),
        details={"invitee_email": body.email},
    )
    row = await create_invitation(
        session,
        project_id=project_id,
        actor_user_id=current_user.id,
        invitee_email=body.email,
        role=ProjectRole(body.role),
    )
    return ProjectInvitationPublic(
        id=row.invitation_id,
        invitee_user_id=row.invitee_user_id,
        email=row.email,
        role=cast(InvitableRoleLiteral, row.role.value),
        created_at=row.created_at,
    )


@router.delete(
    "/{project_id}/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_project_invitation(
    project_id: uuid.UUID,
    invitation_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_instructor)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    await emit_audit_log(
        session,
        user_id=current_user.id,
        action="project.invitation_cancelled",
        target_type="project",
        target_id=str(project_id),
        details={"invitation_id": str(invitation_id)},
    )
    await cancel_invitation(
        session,
        project_id=project_id,
        invitation_id=invitation_id,
        actor_user_id=current_user.id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
