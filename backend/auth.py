"""登录会话、初始密码强制修改与登录试错限制。

会话：令牌只把 SHA-256 存库；7 天不用才过期，访问时距上次续期超过 1 天就顺延并重发 Cookie，
每个会话每天最多写一次库。初始密码（demo12345 或管理员设定的密码）登录后只能改密码。
试错：同一账号连续输错 LOCK_FAILURES 次锁定 LOCK_SECONDS；同一 IP 每分钟最多 IP_ATTEMPTS 次。
计数只在内存里，重启清零，单进程部署足够。
"""

import hashlib
import time
from collections import deque

from fastapi import HTTPException, Request
from sqlalchemy import select

from .db import DEMO_PASSWORD, Login, User

# 角色：admin 为高级管理员（沿用原 admin 取值，旧库无需迁移），只能用 scripts/set_password.py 授予或撤销；
# manager 为管理员，管理制度库、审核经验、查看回答反馈，由高级管理员在网页上授予；employee 为普通员工。
ROLES = {"admin": "高级管理员", "manager": "管理员", "employee": "普通员工"}
STAFF_ROLES = {"admin", "manager"}

COOKIE = "banshi_session"
SESSION_SECONDS = 7 * 86400
RENEW_AFTER = 86400
LOCK_FAILURES = 8
LOCK_SECONDS = 15 * 60
IP_ATTEMPTS = 20
IP_WINDOW = 60


def digest(token: str):
    return hashlib.sha256(token.encode()).hexdigest()


def set_session_cookie(response, request: Request, token: str):
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=SESSION_SECONDS,
                        secure=request.url.scheme == "https")


def password_problem(username: str, password: str):
    """新密码不合规时返回原因；网页改密和 scripts/set_password.py 共用。"""
    if len(password) < 8:
        return "密码至少 8 位"
    if password == DEMO_PASSWORD:
        return "不能使用初始测试密码"
    if password.strip().lower() == username.strip().lower():
        return "密码不能与账号相同"
    return None


async def session_user(request: Request):
    """已登录的账号，含尚未修改初始密码的；只供查看身份、改密码和退出使用。"""
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "请先登录")
    now = time.time()
    async with request.app.state.db.sessions() as session:
        row = (await session.execute(select(User, Login).join(Login).where(
            Login.token_hash == digest(token), Login.expires > now, User.disabled.is_(False),
        ))).first()
        if row is None:
            raise HTTPException(401, "登录已过期，请重新登录")
        user, login = row
        if login.expires < now + SESSION_SECONDS - RENEW_AFTER:
            login.expires = now + SESSION_SECONDS
            await session.commit()
            request.state.renewed_token = token
    request.state.session_hash = login.token_hash
    return user


async def current_user(request: Request):
    user = await session_user(request)
    if user.must_change_password:
        raise HTTPException(403, "请先修改初始密码")
    return user


def is_staff(user: User):
    """管理员或高级管理员：可进管理工作台（制度库、经验审核、回答反馈）。"""
    return user.role in STAFF_ROLES


def require_staff(user: User, action: str):
    if not is_staff(user):
        raise HTTPException(403, f"仅管理员可以{action}")


def public_user(user: User):
    return {"id": user.id, "username": user.username, "name": user.name, "role": user.role,
            "must_change_password": user.must_change_password}


class LoginGuard:
    """登录试错计数。check 在校验密码前调用，被限制时抛 429。"""

    def __init__(self):
        self.failures = {}
        self.attempts = {}

    def check(self, username: str, ip: str):
        now = time.time()
        recent = self.attempts.setdefault(ip, deque())
        while recent and recent[0] <= now - IP_WINDOW:
            recent.popleft()
        if len(recent) >= IP_ATTEMPTS:
            raise HTTPException(429, "登录尝试太频繁，请 1 分钟后再试")
        recent.append(now)
        _, locked_until = self.failures.get(username, (0, 0))
        if locked_until > now:
            minutes = int((locked_until - now) // 60) + 1
            raise HTTPException(429, f"密码连续输错 {LOCK_FAILURES} 次，账号已锁定，请 {minutes} 分钟后再试")
        if locked_until:
            self.failures.pop(username)

    def failed(self, username: str):
        count, _ = self.failures.get(username, (0, 0))
        count += 1
        self.failures[username] = (count, time.time() + LOCK_SECONDS if count >= LOCK_FAILURES else 0)
        return LOCK_FAILURES - count

    def succeeded(self, username: str):
        self.failures.pop(username, None)
