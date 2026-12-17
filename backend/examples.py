"""新对话页的推荐问题：所有人可读，目前只有高级管理员可改（以后可能放给管理员）；保存为空列表时页面不显示推荐问题。

管理员从未改过时用 DEFAULT_QUESTIONS（即原来写在前端的几条）。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, Field

from .auth import current_user
from .db import AppSetting, User, now

UserDep = Annotated[User, Depends(current_user)]
KEY = "example_questions"
MAX_QUESTIONS = 8
DEFAULT_QUESTIONS = [
    "我要去厦门出差，我是普通员工，和张所一起。要怎么申请，有啥限制，我们能买什么规格的机票和住宿。有没有补助？",
    "外地培训回来，报销需要准备什么材料？",
    "出差住宿的报销限额是多少？",
    "购买办公用品需要走哪些流程？",
]

router = APIRouter()


def clean(questions: list[str]):
    """去掉首尾空白和空行。"""
    return [q.strip() for q in questions if q.strip()]


class Questions(BaseModel):
    questions: Annotated[list[Annotated[str, Field(max_length=300)]], AfterValidator(clean),
                         Field(max_length=MAX_QUESTIONS)]


@router.get("/api/example-questions")
async def get_questions(request: Request, user: UserDep):
    async with request.app.state.db.sessions() as session:
        row = await session.get(AppSetting, KEY)
    return {"questions": DEFAULT_QUESTIONS if row is None else row.value}


@router.put("/api/example-questions")
async def set_questions(body: Questions, request: Request, user: UserDep):
    if user.role != "admin":
        raise HTTPException(403, "仅高级管理员可以修改推荐问题")
    async with request.app.state.db.sessions() as session:
        row = await session.get(AppSetting, KEY)
        if row is None:
            row = AppSetting(key=KEY, value=body.questions)
            session.add(row)
        row.value, row.updated_at, row.updated_by = body.questions, now(), user.id
        await session.commit()
    return {"questions": body.questions}
