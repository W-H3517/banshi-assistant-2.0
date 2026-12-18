"""术语词典：单位里的专有叫法（公务卡、公务之家、三公经费等），加进检索分词，避免被切碎。

关键词检索在每次查询时现算，改词典保存即生效，不需要重建索引；向量检索不受影响。
只有高级管理员可改，和推荐问题一样存在 app_settings。
"""

import asyncio
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import select

from .auth import current_user, require_staff
from .db import AppSetting, User, now
from .knowledge.search import load_glossary

UserDep = Annotated[User, Depends(current_user)]
KEY = "term_glossary"
MAX_TERMS = 500

router = APIRouter()


def clean(words: list[str]):
    """去掉首尾空白、空行和重复；词里不能有空白和标点，至少两个字。"""
    words = list(dict.fromkeys(word.strip() for word in words if word.strip()))
    for word in words:
        if len(word) < 2 or not re.fullmatch(r"[\w（）()·]+", word):
            raise ValueError(f"“{word}”不是一个词：至少两个字，不能含空格或标点")
    return words


class Glossary(BaseModel):
    words: Annotated[list[Annotated[str, Field(max_length=30)]], AfterValidator(clean),
                     Field(max_length=MAX_TERMS)]


async def saved_words(db):
    async with db.sessions() as session:
        return await session.scalar(select(AppSetting.value).where(AppSetting.key == KEY)) or []


async def apply_glossary(db, words):
    """换用带这些术语的分词器，并清掉按旧分词缓存的片段检索词。"""
    await asyncio.to_thread(load_glossary, words)
    db.knowledge.term_cache.clear()


@router.get("/api/glossary")
async def get_glossary(request: Request, user: UserDep):
    require_staff(user, "查看术语词典")
    return {"words": await saved_words(request.app.state.db)}


@router.put("/api/glossary")
async def set_glossary(body: Glossary, request: Request, user: UserDep):
    if user.role != "admin":
        raise HTTPException(403, "仅高级管理员可以修改术语词典")
    db = request.app.state.db
    async with db.sessions() as session:
        row = await session.get(AppSetting, KEY)
        if row is None:
            row = AppSetting(key=KEY, value=body.words)
            session.add(row)
        row.value, row.updated_at, row.updated_by = body.words, now(), user.id
        await session.commit()
    await apply_glossary(db, body.words)
    return {"words": body.words}
