"""用户管理（仅管理员）：账号列表、新建与批量导入、改姓名和角色、停用启用、重置密码、强制下线。

账号不提供删除：聊天、经验、反馈都关联账号，停用即可，历史记录保留。
管理员设置的密码都是初始密码，员工首次登录须改成自己的。
保护规则：不能停用或降级自己；至少保留一个启用中的管理员。每次操作记入 user_events。
"""

import asyncio
import re
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.orm import aliased

from .auth import current_user, password_problem
from .db import Login, User, UserEvent, password_hash

router = APIRouter(prefix="/api/admin")
UserDep = Annotated[User, Depends(current_user)]
USERNAME = re.compile(r"[A-Za-z0-9_.\-]{2,40}")
ROLES = {"admin": "管理员", "employee": "普通员工"}
MAX_IMPORT = 200
EVENT_PAGE = 100


def admin_only(user: User):
    if user.role != "admin":
        raise HTTPException(403, "仅管理员可以管理用户")


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Username = Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)]


class NewUser(BaseModel):
    username: Username
    name: Name
    role: Literal["admin", "employee"] = "employee"
    password: str = Field(max_length=200)


class ImportRow(BaseModel):
    username: Username
    name: Name


class ImportBody(BaseModel):
    """批量导入：所有账号共用 password 作为初始密码，首次登录各自修改。"""

    rows: list[ImportRow] = Field(min_length=1, max_length=MAX_IMPORT)
    password: str = Field(max_length=200)


class UserChange(BaseModel):
    name: Name | None = None
    role: Literal["admin", "employee"] | None = None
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


async def other_active_admins(session, user_id):
    return await session.scalar(select(func.count()).select_from(User).where(
        User.role == "admin", User.disabled.is_(False), User.id != user_id))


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
    """全部校验通过才导入；有问题时一条也不建，返回每行的问题。"""
    admin_only(user)
    encoded = await asyncio.to_thread(password_hash, body.password)
    async with request.app.state.db.sessions() as session:
        taken = await taken_usernames(session)
        problems = []
        for number, item in enumerate(body.rows, 1):
            if problem := check_new(item.username, body.password, taken):
                problems.append(f"第 {number} 行 {item.username}：{problem}")
            taken.add(item.username.lower())
        if problems:
            raise HTTPException(422, "；".join(problems[:10]) + ("等" if len(problems) > 10 else ""))
        rows = [User(username=item.username, name=item.name, role="employee", password=encoded,
                     must_change_password=True) for item in body.rows]
        session.add_all(rows)
        await session.flush()
        session.add_all(UserEvent(actor_id=user.id, target_id=row.id, action="create",
                                  detail="批量导入") for row in rows)
        await session.commit()
    return {"created": len(rows)}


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
        losing_admin = (body.role == "employee" and row.role == "admin") or (
            body.disabled and not row.disabled and row.role == "admin")
        if row.id == user.id and (losing_admin or body.disabled):
            raise HTTPException(422, "不能停用或降级自己的账号")
        if losing_admin and not await other_active_admins(session, row.id):
            raise HTTPException(422, "至少要保留一个启用中的管理员")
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
    """管理员重置密码：设为初始密码、须首登修改，并让该账号所有登录失效。"""
    admin_only(user)
    async with request.app.state.db.sessions() as session:
        row = await session.get(User, user_id)
        if row is None:
            raise HTTPException(404, "账号不存在")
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
