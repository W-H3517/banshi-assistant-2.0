"""填表模板：管理员在切分预览里把空白申请表、预算表等附件页标为填表模板。

模板页原来切出的片段不参与检索，改由模板名、所属制度、附件号和栏目作检索入口；命中后模型用看原页看模板图片。
栏目可以先让模型看图出草稿，管理员改好再保存。
"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from pydantic_ai import Agent
from pydantic_ai.messages import BinaryContent
from sqlalchemy import select

from .auth import current_user, require_staff
from .db import Document, DocumentIndex, FormTemplate, FormTemplateEvent, User, now
from .images import MAX_IMAGES
from .knowledge.forms import describe, public_template
from .knowledge.pages import render_pages
from .marks import sync_excluded, user_names
from .models import create_model

UserDep = Annotated[User, Depends(current_user)]
ACTIONS = {"create": "标为填表模板", "update": "修改模板", "delete": "撤销模板"}
MAX_FIELDS = 80
RECOGNIZE_PROMPT = (
    "下面是制度附件里的空白表格（填表模板），共 {count} 页。请给出：name 表格名称（按表头原文）；"
    "attachment 附件编号（如“附件2”，看不到就留空）；fields 需要填写的栏目名，按表中从上到下、从左到右的顺序，"
    "每个栏目一项，只写栏目名，不写示例和说明文字，不编造表中没有的栏目。")

router = APIRouter()


class PageRange(BaseModel):
    first_page: int = Field(ge=1)
    last_page: int = Field(ge=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.last_page < self.first_page:
            raise ValueError("结束页不能在开始页之前")
        return self


class TemplateBody(PageRange):
    name: str = Field(min_length=1, max_length=100)
    attachment: str = Field(default="", max_length=50)
    fields: list[Annotated[str, Field(max_length=60)]] = Field(default=[], max_length=MAX_FIELDS)


class FormDraft(BaseModel):
    """模型看图给出的模板草稿。"""

    name: str
    attachment: str = ""
    fields: list[str]


async def check_pages(session, document_id, body, template_id=None):
    """页码要在文件范围内，且不和同一文件的其他模板重叠；返回文件标题。"""
    row = (await session.execute(select(Document.title, DocumentIndex.meta).join(
        DocumentIndex, DocumentIndex.document_id == Document.id).where(Document.id == document_id))).first()
    if row is None:
        raise HTTPException(404, "制度不存在")
    total = len(row.meta["pages"])
    if body.last_page > total:
        raise HTTPException(422, f"该文件共 {total} 页")
    others = await session.scalars(select(FormTemplate).where(
        FormTemplate.document_id == document_id, FormTemplate.id != template_id,
        FormTemplate.first_page <= body.last_page, FormTemplate.last_page >= body.first_page))
    if other := others.first():
        raise HTTPException(409, f"页码和已有模板“{describe(other)}”重叠")
    return row.title


def clean(body):
    return body.name.strip(), body.attachment.strip(), [field.strip() for field in body.fields if field.strip()]


@router.get("/api/form-templates")
async def list_templates(request: Request, user: UserDep, document_id: str | None = None):
    """全部填表模板（或一份文件的），新改动的在前。"""
    require_staff(user, "查看填表模板")
    statement = select(FormTemplate, Document.title).join(Document).order_by(FormTemplate.updated_at.desc())
    if document_id:
        statement = statement.where(FormTemplate.document_id == document_id)
    async with request.app.state.db.sessions() as session:
        rows = (await session.execute(statement)).all()
        names = await user_names(session, [template.updated_by for template, _ in rows])
    return [public_template(template, names, title) for template, title in rows]


@router.post("/api/documents/{document_id}/form-templates", status_code=201)
async def create_template(document_id: str, body: TemplateBody, request: Request, user: UserDep):
    require_staff(user, "标记填表模板")
    db = request.app.state.db
    name, attachment, fields = clean(body)
    async with db.sessions() as session:
        title = await check_pages(session, document_id, body)
    vector = await db.knowledge.form_vector(title, name, attachment, fields)
    async with db.sessions.begin() as session:
        await check_pages(session, document_id, body)
        template = FormTemplate(document_id=document_id, first_page=body.first_page, last_page=body.last_page,
                                name=name, attachment=attachment, fields=fields, vector=vector, updated_by=user.id)
        session.add(template)
        await session.flush()
        session.add(FormTemplateEvent(template_id=template.id, document_id=document_id, actor_id=user.id,
                                      action="create", summary=describe(template)))
        await sync_excluded(session, document_id)
    return public_template(template, {user.id: user.name})


@router.put("/api/form-templates/{template_id}")
async def update_template(template_id: str, body: TemplateBody, request: Request, user: UserDep):
    require_staff(user, "修改填表模板")
    db = request.app.state.db
    name, attachment, fields = clean(body)
    async with db.sessions() as session:
        template = await session.get(FormTemplate, template_id)
        if template is None:
            raise HTTPException(404, "模板不存在，请刷新")
        title = await check_pages(session, template.document_id, body, template_id)
    vector = await db.knowledge.form_vector(title, name, attachment, fields)
    async with db.sessions.begin() as session:
        template = await session.get(FormTemplate, template_id)
        if template is None:
            raise HTTPException(404, "模板不存在，请刷新")
        await check_pages(session, template.document_id, body, template_id)
        template.first_page, template.last_page = body.first_page, body.last_page
        template.name, template.attachment, template.fields, template.vector = name, attachment, fields, vector
        template.updated_at, template.updated_by = now(), user.id
        session.add(FormTemplateEvent(template_id=template.id, document_id=template.document_id,
                                      actor_id=user.id, action="update", summary=describe(template)))
        await sync_excluded(session, template.document_id)
    return public_template(template, {user.id: user.name})


@router.delete("/api/form-templates/{template_id}", status_code=204)
async def delete_template(template_id: str, request: Request, user: UserDep):
    """撤销模板：这几页的片段恢复参与检索（片段标记设为不参与的除外），操作记录保留。"""
    require_staff(user, "撤销填表模板")
    async with request.app.state.db.sessions.begin() as session:
        template = await session.get(FormTemplate, template_id)
        if template is None:
            raise HTTPException(404, "模板不存在，请刷新")
        session.add(FormTemplateEvent(template_id=template.id, document_id=template.document_id,
                                      actor_id=user.id, action="delete", summary=describe(template)))
        await session.delete(template)
        await sync_excluded(session, template.document_id)


@router.get("/api/documents/{document_id}/form-template-events")
async def template_events(document_id: str, request: Request, user: UserDep):
    require_staff(user, "查看填表模板")
    async with request.app.state.db.sessions() as session:
        events = list(await session.scalars(select(FormTemplateEvent).where(
            FormTemplateEvent.document_id == document_id).order_by(FormTemplateEvent.created_at.desc())))
        names = await user_names(session, [event.actor_id for event in events])
    return [{"action": ACTIONS[event.action], "summary": event.summary, "created_at": event.created_at,
             "actor": names.get(event.actor_id, "")} for event in events]


@router.post("/api/documents/{document_id}/form-templates/recognize")
async def recognize(document_id: str, body: PageRange, request: Request, user: UserDep):
    """让模型看模板页图片，给出名称、附件号和栏目草稿；不保存。"""
    require_staff(user, "识别填表模板")
    settings = request.app.state.settings
    if not settings.image_input:
        raise HTTPException(422, "当前模型不支持看图片，请手动填写栏目")
    count = body.last_page - body.first_page + 1
    if count > MAX_IMAGES:
        raise HTTPException(422, f"一次最多识别 {MAX_IMAGES} 页")
    async with request.app.state.db.sessions() as session:
        await check_pages(session, document_id, body)
        raw = await session.scalar(select(Document.original).where(Document.id == document_id))
    pages = range(body.first_page, body.last_page + 1)
    rendered = await asyncio.to_thread(render_pages, raw, list(pages))
    images = [BinaryContent(rendered[page], media_type="image/jpeg") for page in pages]
    agent = Agent(create_model(settings), output_type=FormDraft)
    result = await agent.run([RECOGNIZE_PROMPT.format(count=count), *images])
    draft = result.output
    return {"name": draft.name.strip()[:100], "attachment": draft.attachment.strip()[:50],
            "fields": [field.strip()[:60] for field in draft.fields if field.strip()][:MAX_FIELDS]}

