"""修改账号密码，或新增员工账号（没有网页改密入口时使用）。

用法（项目根目录）：
  uv run --locked python scripts/set_password.py admin              修改已有账号的密码
  uv run --locked python scripts/set_password.py zhangsan --name 张三  新增员工账号并设密码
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

from backend.auth import password_problem
from backend.config import Settings
from backend.db import password_hash, uid


def main():
    parser = argparse.ArgumentParser(description="修改账号密码或新增员工账号")
    parser.add_argument("username", help="登录账号")
    parser.add_argument("--name", help="新增账号时填写显示姓名；账号已存在时不需要")
    args = parser.parse_args()
    path = Settings().data_dir / "banshi.sqlite3"
    if not path.exists():
        sys.exit(f"找不到数据库 {path}，请先启动一次后端。")
    with closing(sqlite3.connect(path)) as db, db:
        user = db.execute("select id from users where username = ?", (args.username,)).fetchone()
        if not user and not args.name:
            sys.exit(f"没有账号 {args.username}。新增员工账号请加 --name 姓名。")
        if user and args.name:
            sys.exit(f"账号 {args.username} 已存在，修改密码时去掉 --name。")
        password = getpass.getpass("新密码：")
        if problem := password_problem(args.username, password):
            sys.exit(f"{problem}，未修改。")
        if getpass.getpass("再输入一次：") != password:
            sys.exit("两次输入不一致，未修改。")
        if user:
            db.execute("update users set password = ?, must_change_password = 1 where id = ?",
                       (password_hash(password), user[0]))
            db.execute("delete from logins where user_id = ?", (user[0],))
            print(f"已修改 {args.username} 的密码，该账号需重新登录，并在首次登录后改成自己的密码。")
        else:
            db.execute("insert into users (id, username, name, role, password, must_change_password)"
                       " values (?, ?, ?, ?, ?, 1)",
                       (uid(), args.username, args.name, "employee", password_hash(password)))
            print(f"已新增员工账号 {args.username}（{args.name}），首次登录后须改成自己的密码。")


if __name__ == "__main__":
    main()
