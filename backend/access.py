"""制度原件和全文的访问记录与频率限制，防止有人用脚本把整个制度库批量拿走。

记录：GET 原件（file）和切分预览全文（text）时写入 document_access，同一人同一份同一种方式
10 分钟内只记一次。限制：普通员工 1 小时内最多查看 ACCESS_LIMIT 份不同的制度，超过时拒绝
并记一条 blocked；已看过的那几份不受影响。管理员和高级管理员管理制度库要逐份打开，只记录不限制。
记录只有高级管理员能看（用户管理页）。
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import case, func, select

from .auth import current_user, is_staff
from .db import DocumentAccess, User

ACCESS_LIMIT = 30
ACCESS_WINDOW = timedelta(hours=1)
REPEAT_WINDOW = timedelta(minutes=10)
PAGE = 200

UserDep = Annotated[User, Depends(current_user)]
router = APIRouter(prefix="/api/admin")


def since(delta):
    return (datetime.now(UTC) - delta).isoformat()


async def record_access(db, user: User, document_id: str, title: str, kind: str):
    """记一次访问；普通员工超过上限时记 blocked 并抛 429。"""
    async with db.sessions.begin() as session:
        recent = set(await session.scalars(select(DocumentAccess.document_id).where(
            DocumentAccess.user_id == user.id, DocumentAccess.kind != "blocked",
            DocumentAccess.created_at >= since(ACCESS_WINDOW)).distinct()))
        if not is_staff(user) and document_id not in recent and len(recent) >= ACCESS_LIMIT:
            session.add(DocumentAccess(user_id=user.id, document_id=document_id, title=title, kind="blocked"))
            blocked = True
        else:
            blocked = False
            repeated = await session.scalar(select(DocumentAccess.id).where(
                DocumentAccess.user_id == user.id, DocumentAccess.document_id == document_id,
                DocumentAccess.kind == kind, DocumentAccess.created_at >= since(REPEAT_WINDOW)).limit(1))
            if repeated is None:
                session.add(DocumentAccess(user_id=user.id, document_id=document_id, title=title, kind=kind))
    if blocked:
        raise HTTPException(429, f"1 小时内查看的制度已超过 {ACCESS_LIMIT} 份，请稍后再试；工作需要请联系管理员")


@router.get("/document-access")
async def access_log(request: Request, user: UserDep):
    """最近的访问记录，以及每人近 24 小时查看的不同制度份数（多的在前）。"""
    if user.role != "admin":
        raise HTTPException(403, "仅高级管理员可以查看制度访问记录")
    async with request.app.state.db.sessions() as session:
        rows = (await session.execute(
            select(DocumentAccess, User.name, User.username).join(User, User.id == DocumentAccess.user_id)
            .order_by(DocumentAccess.created_at.desc()).limit(PAGE))).all()
        viewed = func.count(case((DocumentAccess.kind != "blocked", DocumentAccess.document_id)).distinct())
        totals = (await session.execute(
            select(User.name, User.username, viewed, func.sum(case((DocumentAccess.kind == "blocked", 1), else_=0)))
            .join(User, User.id == DocumentAccess.user_id)
            .where(DocumentAccess.created_at >= since(timedelta(days=1)))
            .group_by(DocumentAccess.user_id).order_by(viewed.desc()))).all()
    return {
        "limit": ACCESS_LIMIT,
        "items": [{"created_at": row.created_at, "user": f"{name}（{username}）", "title": row.title,
                   "document_id": row.document_id, "kind": row.kind} for row, name, username in rows],
        "last_day": [{"user": f"{name}（{username}）", "documents": count, "blocked": blocked or 0}
                     for name, username, count, blocked in totals],
    }
