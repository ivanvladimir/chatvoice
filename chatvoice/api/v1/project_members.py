from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db.database import async_get_db
from ...core.dependencies.paths import RuntimeContext, get_default_context
from ...crud.projects import crud_projects
from ...models.project import Project, ProjectMember
from ...models.user import User
from ..dependencies import get_current_user
from .project import _hx_trigger

router = APIRouter(prefix="/projects", tags=["projects"])


@router.get("/{project_uuid}/members/list", response_class=HTMLResponse)
async def get_members_list_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    error: str | None = None,
):
    """HTMX endpoint: Returns the HTML list of members for the modal."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Project not found")

    stmt = (
        select(ProjectMember, User.username)
        .join(User, ProjectMember.user_id == User.id)
        .where(ProjectMember.project_id == project["id"])
    )
    result = await db.execute(stmt)
    members_data = result.all()

    members = [
        {
            "id": m.ProjectMember.id,
            "user_id": m.ProjectMember.user_id,
            "username": m.username,
            "permission": m.ProjectMember.permission,
        }
        for m in members_data
    ]

    return ctx.templates_api.TemplateResponse(
        request=request,
        name="projects/members_list.html",
        context={
            "request": request,
            "project_uuid": project_uuid,
            "members": members,
            "owner_id": project["owner_id"],
            "owner_username": current_user["username"],
            "error": error,
        },
    )


@router.post("/{project_uuid}/members", response_class=HTMLResponse)
async def add_member_htmx(
    request: Request,
    project_uuid: UUID,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    ctx: RuntimeContext = Depends(get_default_context),
    current_user: dict = Depends(get_current_user),
    identifier: str = Form(..., min_length=1),
    permission: str = Form(..., pattern="^(view|edit)$"),
):
    """HTMX endpoint: Adds a member and returns the updated list."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Project not found")

    user_stmt = select(User).where(
        or_(User.username == identifier, User.email == identifier),
        User.is_deleted.is_(False),
    )
    user_result = await db.execute(user_stmt)
    db_user = user_result.scalar_one_or_none()

    async def list_with(error: str) -> HTMLResponse:
        # 200 with the message inline: htmx doesn't swap error responses.
        return await get_members_list_htmx(
            request, project_uuid, db, ctx, current_user, error=error
        )

    if not db_user:
        return await list_with(f"No existe ningún usuario «{identifier}».")

    if db_user.id == project["owner_id"]:
        return await list_with("Eres el propietario; ya tienes acceso completo.")

    existing_stmt = select(ProjectMember).where(
        and_(
            ProjectMember.project_id == project["id"],
            ProjectMember.user_id == db_user.id,
        )
    )
    existing_result = await db.execute(existing_stmt)
    if existing_result.scalar_one_or_none():
        return await list_with(f"«{identifier}» ya es miembro de este proyecto.")

    project_stmt = select(Project).where(Project.uuid == project_uuid)
    project_orm_result = await db.execute(project_stmt)
    db_project = project_orm_result.scalar_one_or_none()

    new_member = ProjectMember(project=db_project, user=db_user, permission=permission)

    db.add(new_member)
    await db.commit()
    await db.refresh(new_member)

    response = await get_members_list_htmx(request, project_uuid, db, ctx, current_user)
    return _hx_trigger(response, memberAdded=None, projectUpdated=None)


@router.delete("/{project_uuid}/members/{user_id}", response_class=Response)
async def remove_member_htmx(
    request: Request,
    project_uuid: UUID,
    user_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_user),
):
    """HTMX endpoint: Removes a member."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Project not found")

    stmt = select(ProjectMember).where(
        and_(
            ProjectMember.project_id == project["id"], ProjectMember.user_id == user_id
        )
    )
    result = await db.execute(stmt)
    member = result.scalar_one_or_none()

    if member:
        await db.delete(member)
        await db.commit()

    return _hx_trigger(
        Response(status_code=204), memberUpdated=None, projectUpdated=None
    )


@router.patch("/{project_uuid}/members/{user_id}", response_class=Response)
async def update_member_permission_htmx(
    project_uuid: UUID,
    user_id: int,
    db: Annotated[AsyncSession, Depends(async_get_db)],
    current_user: dict = Depends(get_current_user),
    permission: str = Form(..., pattern="^(view|edit)$"),
):
    """Change a member's permission in place."""
    project = await crud_projects.get(db, uuid=project_uuid, is_deleted=False)
    if not project or project["owner_id"] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Proyecto no encontrado")

    result = await db.execute(
        update(ProjectMember)
        .where(
            ProjectMember.project_id == project["id"],
            ProjectMember.user_id == user_id,
        )
        .values(permission=permission)
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Esa persona ya no es miembro")
    await db.commit()
    return _hx_trigger(
        Response(status_code=204), memberPermission=None, projectUpdated=None
    )
