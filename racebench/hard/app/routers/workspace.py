from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import documents, pages, projects, quotas, teams

router = APIRouter()


class TeamMemberIn(BaseModel):
    team_id: int
    email: str


class ProjectMemberIn(BaseModel):
    project_id: int
    email: str


class DocumentIn(BaseModel):
    document_id: int
    version: int
    body: str


class PageIn(BaseModel):
    page_id: int
    version: int
    body: str


class QuotaIn(BaseModel):
    quota_id: int


@router.post("/teams/members")
async def add_team_member(body: TeamMemberIn, session: AsyncSession = Depends(get_session)):
    await teams.add_member(session, body.team_id, body.email)
    return {"email": body.email}


@router.post("/projects/members")
async def add_project_member(body: ProjectMemberIn, session: AsyncSession = Depends(get_session)):
    await projects.add_member(session, body.project_id, body.email)
    return {"email": body.email}


@router.post("/documents/save")
async def save_document(body: DocumentIn, session: AsyncSession = Depends(get_session)):
    return {"version": await documents.save(session, body.document_id, body.version, body.body)}


@router.post("/pages/save")
async def save_page(body: PageIn, session: AsyncSession = Depends(get_session)):
    return {"version": await pages.save(session, body.page_id, body.version, body.body)}


@router.post("/quotas/use")
async def use_quota(body: QuotaIn, session: AsyncSession = Depends(get_session)):
    return {"used": await quotas.use(session, body.quota_id)}
