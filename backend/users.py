"""用户管理（仅高级管理员）：账号列表、新建与批量导入、改姓名、授予或撤销管理员、停用启用、
重置密码、强制下线。

账号不提供删除：聊天、经验、反馈都关联账号，停用即可，历史记录保留。
网页上设置的密码都是初始密码，员工首次登录须改成自己的。批量导入时每人随机生成不同的初始密码，
只在导入结果里显示一次：共用一个初始密码的话，知道它的同事能抢先登录别人还没改密的账号。
保护规则：网页上只能在普通员工和管理员之间切换；高级管理员的授予、撤销、停用和重置密码
只能用 scripts/set_password.py 在后台操作，网页上只能改其姓名、强制下线。每次操作记入 user_events。
"""

import asyncio
import re
import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.orm import aliased

from .auth import ROLES, current_user, password_problem
from .db import Login, User, UserEvent, password_hash

router = APIRouter(prefix="/api/admin")
UserDep = Annotated[User, Depends(current_user)]
USERNAME = re.compile(r"[A-Za-z0-9_.\-]{2,40}")
MAX_IMPORT = 200
EVENT_PAGE = 100


def admin_only(user: User):
    if user.role != "admin":
        raise HTTPException(403, "仅高级管理员可以管理用户")


def not_super(row: User):
    if row.role == "admin":
        raise HTTPException(422, "高级管理员只能通过后台脚本设置")


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Username = Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)]


class NewUser(BaseModel):
    username: Username
    name: Name
    role: Literal["manager", "employee"] = "employee"
    password: str = Field(max_length=200)


class ImportRow(BaseModel):
    username: Username
    name: Name


class ImportBody(BaseModel):
    """批量导入：每个账号随机生成初始密码，首次登录各自修改。"""

    rows: list[ImportRow] = Field(min_length=1, max_length=MAX_IMPORT)


# 去掉 0/O、1/l/I 等易看错的字符，方便抄写或口头转告。
PASSWORD_CHARS = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def random_password():
    return "".join(secrets.choice(PASSWORD_CHARS) for _ in range(10))


class UserChange(BaseModel):
    name: Name | None = None
    role: Literal["manager", "employee"] | None = None
    disabled: bool | None = None


class PasswordReset(BaseModel):
    password: str = Field(max_length=200)


def public(user: User, sessions=0):
    return {"id": user.id, "username": user.username, "name": user.name, "role": user.role,
            "disabled": user.disabled, "must_change_password": user.must_change_password,
            "created_at": user.created_at, "last_login_at": user.last_login_at,
            "sessions": sessions}


def check_new(username, password, taken):
    if not USERNAME.fullmatch(username):
        return "账号只能用 2–40 位字母、数字、下划线、点或连字符"
    if username.lower() in taken:
        return "账号已存在"
    return password_problem(username, password)


async def taken_usernames(session):
    return {name.lower() for name in await session.scalars(select(User.username))}


@router.get("/users")
async def list_users(request: Request, user: UserDep):
    admin_only(user)
    async with request.app.state.db.sessions() as session:
        counts = dict((await session.execute(
            select(Login.user_id, func.count()).where(Login.expires > time.time())
            .group_by(Login.user_id))).all())
        rows = await session.scalars(select(User).order_by(User.disabled, User.username))
        return [public(row, counts.get(row.id, 0)) for row in rows]


@router.post("/users", status_code=201)
async def create_user(body: NewUser, request: Request, user: UserDep):
    admin_only(user)
    encoded = await asyncio.to_thread(password_hash, body.password)
    async with request.app.state.db.sessions() as session:
        if problem := check_new(body.username, body.password, await taken_usernames(session)):
            raise HTTPException(422, problem)
        row = User(username=body.username, name=body.name, role=body.role, password=encoded,
                   must_change_password=True)
        session.add(row)
        await session.flush()
        session.add(UserEvent(actor_id=user.id, target_id=row.id, action="create",
                              detail=ROLES[body.role]))
        await session.commit()
    return public(row)


@router.post("/users/import", status_code=201)
async def import_users(body: ImportBody, request: Request, user: UserDep):
    """全部校验通过才导入；有问题时一条也不建，返回每行的问题。成功时返回每人的初始密码（只此一次）。"""
    admin_only(user)
    passwords = [random_password() for _ in body.rows]
    async with request.app.state.db.sessions() as session:
        taken = await taken_usernames(session)
        problems = []
        for number, (item, password) in enumerate(zip(body.rows, passwords, strict=True), 1):
            if problem := check_new(item.username, password, taken):
                problems.append(f"第 {number} 行 {item.username}：{problem}")
            taken.add(item.username.lower())
        if problems:
            raise HTTPException(422, "；".join(problems[:10]) + ("等" if len(problems) > 10 else ""))
        encoded = await asyncio.gather(*(asyncio.to_thread(password_hash, p) for p in passwords))
        rows = [User(username=item.username, name=item.name, role="employee", password=hashed,
                     must_change_password=True) for item, hashed in zip(body.rows, encoded, strict=True)]
        session.add_all(rows)
        await session.flush()
        session.add_all(UserEvent(actor_id=user.id, target_id=row.id, action="create",
                                  detail="批量导入") for row in rows)
        await session.commit()
    return {"created": len(rows), "accounts": [
        {"username": item.username, "name": item.name, "password": password}
        for item, password in zip(body.rows, passwords, strict=True)]}


@router.patch("/users/{user_id}")
async def update_user(user_id: str, body: UserChange, request: Request, user: UserDep):
    admin_only(user)
    async with request.app.state.db.sessions() as session:
        row = await session.get(User, user_id)
        if row is None:
            raise HTTPException(404, "账号不存在")
        events = []
        if body.name is not None and body.name != row.name:
            events.append(("rename", f"{row.name} → {body.name}"))
            row.name = body.name
        if (body.role is not None and body.role != row.role) or (
                body.disabled is not None and body.disabled != row.disabled):
            not_super(row)
        if body.role is not None and body.role != row.role:
            events.append(("role", f"{ROLES[row.role]} → {ROLES[body.role]}"))
            row.role = body.role
        if body.disabled is not None and body.disabled != row.disabled:
            events.append(("disable" if body.disabled else "enable", ""))
            row.disabled = body.disabled
            if body.disabled:
                await session.execute(delete(Login).where(Login.user_id == row.id))
        session.add_all(UserEvent(actor_id=user.id, target_id=row.id, action=action, detail=detail)
                        for action, detail in events)
        await session.commit()
    return public(row)


@router.post("/users/{user_id}/password")
async def reset_password(user_id: str, body: PasswordReset, request: Request, user: UserDep):
    """重置密码：设为初始密码、须首登修改，并让该账号所有登录失效。"""
    admin_only(user)
    async with request.app.state.db.sessions() as session:
        row = await session.get(User, user_id)
        if row is None:
            raise HTTPException(404, "账号不存在")
        not_super(row)
        if problem := password_problem(row.username, body.password):
            raise HTTPException(422, problem)
        row.password = await asyncio.to_thread(password_hash, body.password)
        row.must_change_password = True
        await session.execute(delete(Login).where(Login.user_id == row.id))
        session.add(UserEvent(actor_id=user.id, target_id=row.id, action="reset_password"))
        await session.commit()
    return public(row)


@router.post("/users/{user_id}/logout")
async def force_logout(user_id: str, request: Request, user: UserDep):
    admin_only(user)
    async with request.app.state.db.sessions() as session:
        row = await session.get(User, user_id)
        if row is None:
            raise HTTPException(404, "账号不存在")
        await session.execute(delete(Login).where(Login.user_id == row.id))
        session.add(UserEvent(actor_id=user.id, target_id=row.id, action="logout"))
        await session.commit()
    return public(row)


@router.get("/user-events")
async def user_events(request: Request, user: UserDep):
    """最近的用户管理操作记录。"""
    admin_only(user)
    actor, target = aliased(User), aliased(User)
    async with request.app.state.db.sessions() as session:
        rows = (await session.execute(
            select(UserEvent, actor.name, target.name, target.username)
            .join(actor, actor.id == UserEvent.actor_id)
            .join(target, target.id == UserEvent.target_id)
            .order_by(UserEvent.created_at.desc()).limit(EVENT_PAGE))).all()
    return [{"id": event.id, "action": event.action, "detail": event.detail,
             "created_at": event.created_at, "actor": actor_name,
             "target": f"{target_name}（{target_username}）"}
            for event, actor_name, target_name, target_username in rows]
