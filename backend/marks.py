"""片段标记：管理员把检索片段标为不参与检索或有问题，记录操作，重建索引后按正文重新挂上。

不参与检索只影响搜索（含命中后顺带补读的后续片段）；模型看原页时仍能看到这段原文。
片段的不参与检索列由两处决定：片段标记设为不参与，或片段整个落在填表模板页上（见 forms.py）。
"""

import hashlib
import re
from difflib import SequenceMatcher
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update

from .auth import current_user, require_staff
from .db import Chunk, ChunkMark, ChunkMarkEvent, Document, FormTemplate, User, now

UserDep = Annotated[User, Depends(current_user)]
SIMILAR = 0.8  # 正文有变化时，同页片段文字相似度达到此值才重新挂上
ACTIONS = {
    "exclude": "设为不参与检索", "include": "恢复参与检索", "flag": "标记有问题",
    "unflag": "取消有问题", "note": "修改说明", "relinked": "重建索引后按相似文字重新挂上",
    "lost": "重建索引后找不到对应片段，标记失效",
}

router = APIRouter()


class MarkChange(BaseModel):
    excluded: bool
    problem: bool
    note: str = Field(default="", max_length=500)


def fingerprint(content):
    return hashlib.sha256(re.sub(r"\s+", "", content).encode()).hexdigest()


def public_mark(mark, names):
    return {"id": mark.id, "excluded": mark.excluded, "problem": mark.problem, "note": mark.note,
            "lost": mark.lost, "updated_at": mark.updated_at, "updated_by": names.get(mark.updated_by, "")}


async def user_names(session, ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict((await session.execute(select(User.id, User.name).where(User.id.in_(ids)))).all())


async def document_marks(session, document_id):
    """某份文档当前挂在片段上的标记：{片段 ID: 标记}。"""
    marks = list(await session.scalars(select(ChunkMark).where(
        ChunkMark.document_id == document_id, ChunkMark.chunk_id.is_not(None))))
    names = await user_names(session, [m.updated_by for m in marks])
    return {mark.chunk_id: public_mark(mark, names) for mark in marks}


async def change_mark(session, mark, body, user):
    """按请求改标记并逐项记录；同步片段的不参与检索列。"""
    events = []
    if body.excluded != mark.excluded:
        events.append(("exclude" if body.excluded else "include", ""))
    if body.problem != mark.problem:
        events.append(("flag" if body.problem else "unflag", ""))
    if body.note.strip() != mark.note:
        events.append(("note", body.note.strip()))
    if not events:
        return
    mark.excluded, mark.problem, mark.note = body.excluded, body.problem, body.note.strip()
    mark.updated_at, mark.updated_by = now(), user.id
    session.add_all([ChunkMarkEvent(mark_id=mark.id, actor_id=user.id, action=action, note=note)
                     for action, note in events])
    await sync_excluded(session, mark.document_id)


def on_template(pages, ranges):
    """片段的页全部落在某个填表模板的页码范围内。"""
    return any(first <= min(pages) and max(pages) <= last for first, last in ranges)


async def sync_excluded(session, document_id):
    """按片段标记和填表模板重算一份文档各片段的不参与检索列。"""
    await session.flush()
    marked = set(await session.scalars(select(ChunkMark.chunk_id).where(
        ChunkMark.document_id == document_id, ChunkMark.excluded, ChunkMark.chunk_id.is_not(None))))
    ranges = (await session.execute(select(FormTemplate.first_page, FormTemplate.last_page).where(
        FormTemplate.document_id == document_id))).all()
    chunks = (await session.execute(select(Chunk.id, Chunk.detail).where(
        Chunk.document_id == document_id))).all()
    excluded = [chunk.id for chunk in chunks
                if chunk.id in marked or on_template(chunk.detail["pages"], ranges)]
    await session.execute(update(Chunk).where(Chunk.document_id == document_id).values(
        excluded=Chunk.id.in_(excluded)))


@router.put("/api/documents/{document_id}/chunks/{ordinal}/mark")
async def mark_chunk(document_id: str, ordinal: int, body: MarkChange, request: Request, user: UserDep):
    require_staff(user, "标记片段")
    db = request.app.state.db
    async with db.sessions() as session:
        chunk = (await session.execute(select(Chunk.id, Chunk.content, Chunk.page).where(
            Chunk.document_id == document_id, Chunk.ordinal == ordinal))).one_or_none()
        if chunk is None:
            raise HTTPException(404, "片段不存在，请刷新预览")
        mark = await session.scalar(select(ChunkMark).where(ChunkMark.chunk_id == chunk.id))
        if mark is None:
            mark = ChunkMark(document_id=document_id, chunk_id=chunk.id, fingerprint=fingerprint(chunk.content),
                             content=chunk.content, ordinal=ordinal, page=chunk.page, updated_by=user.id)
            session.add(mark)
            await session.flush()
        await change_mark(session, mark, body, user)
        await session.commit()
        return public_mark(mark, await user_names(session, [mark.updated_by]))


@router.put("/api/chunk-marks/{mark_id}")
async def update_mark(mark_id: str, body: MarkChange, request: Request, user: UserDep):
    """在问题列表里处理标记，包括重建后失效的标记（清掉两项状态即不再列出）。"""
    require_staff(user, "标记片段")
    async with request.app.state.db.sessions() as session:
        mark = await session.get(ChunkMark, mark_id)
        if mark is None:
            raise HTTPException(404, "标记不存在")
        await change_mark(session, mark, body, user)
        await session.commit()
        return public_mark(mark, await user_names(session, [mark.updated_by]))


@router.get("/api/chunk-marks")
async def list_marks(request: Request, user: UserDep,
                     status: Literal["problem", "excluded", "lost", "all"] = "all"):
    """标记列表：只列仍有状态（不参与或有问题）的标记，新改动的在前。"""
    require_staff(user, "查看片段标记")
    statement = select(ChunkMark, Document.title).join(Document).where(
        ChunkMark.excluded | ChunkMark.problem).order_by(ChunkMark.updated_at.desc())
    if status == "problem":
        statement = statement.where(ChunkMark.problem)
    elif status == "excluded":
        statement = statement.where(ChunkMark.excluded)
    elif status == "lost":
        statement = statement.where(ChunkMark.lost)
    async with request.app.state.db.sessions() as session:
        rows = (await session.execute(statement)).all()
        names = await user_names(session, [mark.updated_by for mark, _ in rows])
    # 失效的标记没有对应片段，ordinal 为空，只能看快照。
    return [{**public_mark(mark, names), "document_id": mark.document_id, "document_title": title,
             "ordinal": None if mark.lost else mark.ordinal, "page": mark.page, "content": mark.content}
            for mark, title in rows]


@router.get("/api/chunk-marks/{mark_id}/events")
async def mark_events(mark_id: str, request: Request, user: UserDep):
    require_staff(user, "查看片段标记")
    async with request.app.state.db.sessions() as session:
        events = list(await session.scalars(select(ChunkMarkEvent).where(
            ChunkMarkEvent.mark_id == mark_id).order_by(ChunkMarkEvent.created_at.desc())))
        names = await user_names(session, [e.actor_id for e in events])
    return [{"action": ACTIONS[e.action], "note": e.note, "created_at": e.created_at,
             "actor": names.get(e.actor_id, "系统")} for e in events]


async def delete_marks(session, document_ids):
    """删除文档时一并删除它们的标记和记录。"""
    ids = select(ChunkMark.id).where(ChunkMark.document_id.in_(document_ids))
    await session.execute(delete(ChunkMarkEvent).where(ChunkMarkEvent.mark_id.in_(ids)))
    await session.execute(delete(ChunkMark).where(ChunkMark.document_id.in_(document_ids)))


async def relink(session, document_id):
    """重建索引后把标记挂到新片段上，并重算片段的不参与检索列（含填表模板页）；须在同一事务内、片段已 flush 后调用。

    先找正文指纹相同的片段（同文多处取序号最接近的），再在同一页找文字相似度最高且不低于
    SIMILAR 的片段；都找不到则标为失效，保留快照等管理员复核。
    """
    marks = list(await session.scalars(select(ChunkMark).where(
        ChunkMark.document_id == document_id).order_by(ChunkMark.ordinal)))
    chunks = (await session.execute(select(Chunk.id, Chunk.ordinal, Chunk.page, Chunk.content).where(
        Chunk.document_id == document_id))).all()
    prints = {}
    for chunk in chunks:
        prints.setdefault(fingerprint(chunk.content), []).append(chunk)
    taken = set()
    for mark in marks:
        candidates = [c for c in prints.get(mark.fingerprint, []) if c.id not in taken]
        relinked = False
        if not candidates:
            scored = [(SequenceMatcher(None, mark.content, c.content).ratio(), c)
                      for c in chunks if c.page == mark.page and c.id not in taken]
            score, best = max(scored, key=lambda item: item[0], default=(0, None))
            candidates, relinked = ([best], True) if score >= SIMILAR else ([], False)
        target = min(candidates, key=lambda c: abs(c.ordinal - mark.ordinal), default=None)
        if target is None:
            if not mark.lost:
                mark.lost, mark.chunk_id = True, None
                session.add(ChunkMarkEvent(mark_id=mark.id, actor_id=None, action="lost"))
            continue
        taken.add(target.id)
        if relinked or mark.lost:
            session.add(ChunkMarkEvent(mark_id=mark.id, actor_id=None, action="relinked"))
        mark.chunk_id, mark.ordinal, mark.page, mark.lost = target.id, target.ordinal, target.page, False
        mark.content, mark.fingerprint = target.content, fingerprint(target.content)
    await sync_excluded(session, document_id)
