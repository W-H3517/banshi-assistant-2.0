"""回答反馈：员工对回答点赞或点踩，管理员查看、筛选、标记处理和导出。

反馈第一次提交时保存当时的问题、前几轮问答、回答、引用和检索步骤，之后会话继续也不影响。
员工可以改评价或撤销；管理员已处理或写过备注的反馈，撤销后只对员工隐藏，后台仍保留。
"""

import csv
import io
import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import Text, cast, func, or_, select

from .auth import current_user
from .chat import owned
from .db import AnswerFeedback, User, now

UserDep = Annotated[User, Depends(current_user)]
# 点踩原因：代码存库，名称只用于导出；界面上的名称在前端 answerFeedback.ts，两处保持一致。
REASONS = {
    "off_topic": "答非所问",
    "wrong_fact": "条款或金额说错",
    "bad_citation": "依据不对或没给依据",
    "incomplete": "回答不完整",
    "missed": "库里有但说没找到",
    "unclear": "太长或看不懂",
    "other": "其他",
}
STATUS = {"new": "待处理", "done": "已处理", "ignored": "不处理"}
RATING = {"up": "赞", "down": "踩"}
CONTEXT_TURNS = 3  # 快照保留本轮之前的几轮问答
PAGE_SIZE = 20

router = APIRouter()


class Rate(BaseModel):
    rating: Literal["up", "down"]
    reasons: list[Literal[tuple(REASONS)]] = Field(default_factory=list, max_length=len(REASONS))
    comment: str = Field(default="", max_length=500)


class Handle(BaseModel):
    status: Literal["new", "done", "ignored"]
    admin_note: str = Field(default="", max_length=1000)


def require_admin(user):
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可以查看回答反馈")


def mine(row):
    return {"rating": row.rating, "reasons": row.reasons, "comment": row.comment}


async def user_feedback(db, conversation_id):
    """会话里员工自己看得到的反馈，按回答位置给出。"""
    async with db.sessions() as session:
        rows = await session.scalars(select(AnswerFeedback).where(
            AnswerFeedback.conversation_id == conversation_id, AnswerFeedback.withdrawn.is_(False),
        ))
        return {row.message_index: mine(row) for row in rows}


def snapshot(transcript, index):
    """反馈对象的快照：本轮问题、之前几轮问答、回答本身和生成时的记录。"""
    message = transcript[index]
    earlier = transcript[max(0, index - 1 - CONTEXT_TURNS * 2):index - 1]
    return {
        "question": transcript[index - 1]["text"] if index else "",
        "context": [{"role": item["role"], "text": item["text"]} for item in earlier],
        "answer": message["text"], "sources": message.get("sources", []),
        "tools": message.get("tools", []), "model": message.get("model", ""),
        "prompt_version": message.get("prompt_version", ""),
        "index_version": message.get("index_version", ""),
    }


@router.put("/api/conversations/{conversation_id}/feedback/{index}")
async def rate(conversation_id: str, index: int, body: Rate, request: Request, user: UserDep):
    db = request.app.state.db
    conversation = await owned(db, conversation_id, user.id)
    transcript = conversation.transcript
    if not 0 <= index < len(transcript) or transcript[index]["role"] != "assistant" \
            or not transcript[index]["text"]:
        raise HTTPException(404, "回答不存在")
    reasons = body.reasons if body.rating == "down" else []
    comment = body.comment.strip() if body.rating == "down" else ""
    async with db.sessions.begin() as session:
        row = await session.scalar(select(AnswerFeedback).where(
            AnswerFeedback.conversation_id == conversation_id, AnswerFeedback.message_index == index,
        ))
        if row is None:
            row = AnswerFeedback(conversation_id=conversation_id, message_index=index,
                                 user_id=user.id, **snapshot(transcript, index))
            session.add(row)
        elif row.withdrawn or (row.rating, row.reasons, row.comment) != (body.rating, reasons, comment):
            # 员工改了评价或撤销后重新评价：管理员需要重新看，回到待处理，备注保留。
            row.status = "new"
        row.rating, row.reasons, row.comment = body.rating, reasons, comment
        row.withdrawn, row.updated_at = False, now()
    return mine(row)


@router.delete("/api/conversations/{conversation_id}/feedback/{index}")
async def withdraw(conversation_id: str, index: int, request: Request, user: UserDep):
    db = request.app.state.db
    await owned(db, conversation_id, user.id)
    async with db.sessions.begin() as session:
        row = await session.scalar(select(AnswerFeedback).where(
            AnswerFeedback.conversation_id == conversation_id, AnswerFeedback.message_index == index,
        ))
        if row is None:
            return {"ok": True}
        if row.status == "new" and not row.admin_note:
            await session.delete(row)
        else:
            row.withdrawn, row.updated_at = True, now()
    return {"ok": True}


class Filters(BaseModel):
    rating: Literal["up", "down"] | None = None
    reason: Literal[tuple(REASONS)] | None = None
    status: Literal["new", "done", "ignored"] | None = None
    model: str | None = None
    prompt_version: str | None = None
    q: str = Field(default="", max_length=200)
    start: datetime | None = None
    end: datetime | None = None


def conditions(filters: Filters):
    where = []
    if filters.rating:
        where.append(AnswerFeedback.rating == filters.rating)
    if filters.reason:
        # reasons 是 JSON 数组，原因代码为 ASCII，按带引号的代码匹配。
        where.append(cast(AnswerFeedback.reasons, Text).contains(f'"{filters.reason}"'))
    if filters.status:
        where.append(AnswerFeedback.status == filters.status)
    if filters.model is not None:
        where.append(AnswerFeedback.model == filters.model)
    if filters.prompt_version is not None:
        where.append(AnswerFeedback.prompt_version == filters.prompt_version)
    if filters.q.strip():
        word = f"%{filters.q.strip()}%"
        where.append(or_(AnswerFeedback.question.like(word), AnswerFeedback.comment.like(word),
                         AnswerFeedback.answer.like(word)))
    if filters.start:
        where.append(AnswerFeedback.created_at >= filters.start.astimezone(UTC).isoformat())
    if filters.end:
        where.append(AnswerFeedback.created_at < filters.end.astimezone(UTC).isoformat())
    return where


def summary(row, name):
    return {"id": row.id, "created_at": row.created_at, "user_name": name, "rating": row.rating,
            "reasons": row.reasons, "question": row.question[:80], "model": row.model,
            "status": row.status, "withdrawn": row.withdrawn}


def full(row, name):
    return {**summary(row, name), **{key: getattr(row, key) for key in (
        "conversation_id", "message_index", "comment", "question", "context", "answer", "sources",
        "tools", "prompt_version", "index_version", "admin_note", "updated_at",
    )}}


def selection(filters):
    return (select(AnswerFeedback, User.name).join(User, User.id == AnswerFeedback.user_id)
            .where(*conditions(filters)).order_by(AnswerFeedback.created_at.desc()))


@router.get("/api/admin/feedback")
async def feedback_list(request: Request, user: UserDep, filters: Annotated[Filters, Query()],
                        page: Annotated[int, Query(ge=1)] = 1):
    require_admin(user)
    async with request.app.state.db.sessions() as session:
        where = conditions(filters)
        counts = dict((await session.execute(
            select(AnswerFeedback.rating, func.count()).where(*where, AnswerFeedback.withdrawn.is_(False))
            .group_by(AnswerFeedback.rating))).all())
        pending = await session.scalar(select(func.count()).select_from(AnswerFeedback).where(
            *where, AnswerFeedback.status == "new", AnswerFeedback.withdrawn.is_(False)))
        total = await session.scalar(select(func.count()).select_from(AnswerFeedback).where(*where))
        rows = await session.execute(selection(filters).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))
        models = await session.scalars(select(AnswerFeedback.model).distinct())
        versions = await session.scalars(select(AnswerFeedback.prompt_version).distinct())
        return {
            "total": total, "page_size": PAGE_SIZE,
            "stats": {"up": counts.get("up", 0), "down": counts.get("down", 0), "pending": pending},
            "items": [summary(row, name) for row, name in rows],
            "models": sorted(models), "prompt_versions": sorted(versions),
        }


EXPORT_COLUMNS = ["时间", "反馈人", "评价", "原因", "补充说明", "问题", "回答", "引用", "模型",
                  "提示词版本", "索引版本", "状态", "管理员备注", "用户已撤销", "会话ID", "回答位置"]


# Excel 会把以这些字符开头的单元格当公式执行，导出时在前面加单引号按文本显示。
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def cell(value):
    return "'" + value if isinstance(value, str) and value.startswith(FORMULA_START) else value


def export_row(item):
    sources = "；".join(
        f"{source['title']} 第{source['page']}页" if source["kind"] == "document" else source["title"]
        for source in item["sources"])
    return [cell(value) for value in [item["created_at"], item["user_name"], RATING[item["rating"]],
            "、".join(REASONS[code] for code in item["reasons"]), item["comment"], item["question"],
            item["answer"], sources, item["model"], item["prompt_version"], item["index_version"],
            STATUS[item["status"]], item["admin_note"], "是" if item["withdrawn"] else "",
            item["conversation_id"], item["message_index"]]]


@router.get("/api/admin/feedback/export")
async def feedback_export(request: Request, user: UserDep, filters: Annotated[Filters, Query()],
                          format: Literal["csv", "jsonl"] = "csv"):
    """按当前筛选导出：CSV 带 BOM 供 Excel 直接打开，JSONL 保留完整快照。"""
    require_admin(user)
    async with request.app.state.db.sessions() as session:
        items = [full(row, name) for row, name in await session.execute(selection(filters))]
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    if format == "jsonl":
        body = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items)
        media = "application/x-ndjson"
    else:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(EXPORT_COLUMNS)
        writer.writerows(export_row(item) for item in items)
        body, media = "﻿" + buffer.getvalue(), "text/csv"
    return Response(body.encode(), media_type=f"{media}; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="feedback-{stamp}.{format}"',
    })


async def admin_row(session, feedback_id):
    found = (await session.execute(select(AnswerFeedback, User.name).join(
        User, User.id == AnswerFeedback.user_id).where(AnswerFeedback.id == feedback_id))).first()
    if found is None:
        raise HTTPException(404, "反馈不存在")
    return found


@router.get("/api/admin/feedback/{feedback_id}")
async def feedback_detail(feedback_id: str, request: Request, user: UserDep):
    require_admin(user)
    async with request.app.state.db.sessions() as session:
        return full(*await admin_row(session, feedback_id))


@router.patch("/api/admin/feedback/{feedback_id}")
async def feedback_handle(feedback_id: str, body: Handle, request: Request, user: UserDep):
    require_admin(user)
    async with request.app.state.db.sessions.begin() as session:
        row, name = await admin_row(session, feedback_id)
        row.status, row.admin_note, row.updated_at = body.status, body.admin_note.strip(), now()
    return full(row, name)
