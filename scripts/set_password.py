"""后台账号工具：修改密码、新增账号、设置角色。高级管理员只能用这个脚本授予或撤销。

用法（项目根目录）：
  uv run --locked python scripts/set_password.py admin                          修改已有账号的密码
  uv run --locked python scripts/set_password.py zhangsan --name 张三             新增普通员工账号并设密码
  uv run --locked python scripts/set_password.py lisi --name 李四 --role super    新增高级管理员账号并设密码
  uv run --locked python scripts/set_password.py zhangsan --role super           把已有账号设为高级管理员（不改密码）
  uv run --locked python scripts/set_password.py zhangsan --role employee        撤销为普通员工（不改密码）
角色：super 高级管理员（可管理用户），manager 管理员（管理工作台、经验审核、回答反馈），
employee 普通员工。管理员也可由高级管理员在网页“用户管理”里授予。
新密码输入两次，不回显；后端运行中也可执行。这里设的是初始密码：
该账号已登录的浏览器需重新登录，登录后须先在网页上改成自己的密码。
"""

import argparse
import getpass
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from backend.auth import ROLES, password_problem
from backend.config import Settings
from backend.db import now, password_hash, uid

# 命令行角色名 → 库里的取值（高级管理员沿用原来的 admin）。
ROLE_ARGS = {"super": "admin", "manager": "manager", "employee": "employee"}


def ask_password(username):
    password = getpass.getpass("新密码：")
    if problem := password_problem(username, password):
        sys.exit(f"{problem}，未修改。")
    if getpass.getpass("再输入一次：") != password:
        sys.exit("两次输入不一致，未修改。")
    return password_hash(password)


def set_role(db, user_id, username, old, new):
    if old == new:
        print(f"账号 {username} 已是{ROLES[new]}，未修改。")
        return
    if old == "admin" and not db.execute(
            "select count(*) from users where role = 'admin' and disabled = 0 and id != ?",
            (user_id,)).fetchone()[0]:
        sys.exit("这是最后一个启用中的高级管理员，不能撤销。请先设置另一个高级管理员。")
    db.execute("update users set role = ? where id = ?", (new, user_id))
    db.execute("insert into user_events (id, actor_id, target_id, action, detail, created_at)"
               " values (?, ?, ?, 'role', ?, ?)",
               (uid(), user_id, user_id, f"{ROLES[old]} → {ROLES[new]}（后台脚本）", now()))
    print(f"已把 {username} 从{ROLES[old]}改为{ROLES[new]}，刷新网页后生效。")


def main():
    parser = argparse.ArgumentParser(description="修改账号密码、新增账号或设置角色")
    parser.add_argument("username", help="登录账号")
    parser.add_argument("--name", help="新增账号时填写显示姓名；账号已存在时不需要")
    parser.add_argument("--role", choices=ROLE_ARGS,
                        help="super 高级管理员 / manager 管理员 / employee 普通员工。"
                             "新增账号时默认 employee；对已有账号只改角色、不改密码")
    args = parser.parse_args()
    path = Settings().data_dir / "banshi.sqlite3"
    if not path.exists():
        sys.exit(f"找不到数据库 {path}，请先启动一次后端。")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        user = db.execute("select id, role from users where username = ?", (args.username,)).fetchone()
        if not user and not args.name:
            sys.exit(f"没有账号 {args.username}。新增账号请加 --name 姓名。")
        if user and args.name:
            sys.exit(f"账号 {args.username} 已存在，修改密码或角色时去掉 --name。")
        if user and args.role:
            set_role(db, user[0], args.username, user[1], ROLE_ARGS[args.role])
        elif user:
            db.execute("update users set password = ?, must_change_password = 1 where id = ?",
                       (ask_password(args.username), user[0]))
            db.execute("delete from logins where user_id = ?", (user[0],))
            print(f"已修改 {args.username} 的密码，该账号需重新登录，并在首次登录后改成自己的密码。")
        else:
            role = ROLE_ARGS[args.role or "employee"]
            db.execute("insert into users (id, username, name, role, password, must_change_password,"
                       " created_at) values (?, ?, ?, ?, ?, 1, ?)",
                       (uid(), args.username, args.name, role, ask_password(args.username), now()))
            print(f"已新增{ROLES[role]}账号 {args.username}（{args.name}），首次登录后须改成自己的密码。")


if __name__ == "__main__":
    main()
