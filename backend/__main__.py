import argparse
import os
import sys

import uvicorn

from . import preflight
from .config import ROOT, Settings


def main():
    parser = argparse.ArgumentParser(description="办事助手本地服务")
    parser.add_argument("--log-mode", choices=("simple", "detailed"), default="simple",
                        help="日志模式：simple 摘要（默认）；detailed 模型和工具输入输出")
    parser.add_argument("--reload", action="store_true", help="开发模式：后端 Python 修改后自动重启")
    parser.add_argument("--host", default=preflight.HOST,
                        help="监听地址：默认 127.0.0.1 只允许本机访问；0.0.0.0 允许局域网其他电脑访问")
    args = parser.parse_args()
    # Uvicorn 重载使用子进程；通过进程环境继承启动参数，不修改本地 .env。
    os.environ["BANSHI_LOG_MODE"] = args.log_mode
    # 启动前自检只在这里做一次；重载子进程不经过本入口。
    problems = preflight.run(Settings.load(), args.host)
    if problems:
        print("启动前自检未通过，已中止启动：\n\n" + "\n\n".join(problems), file=sys.stderr)
        sys.exit(1)
    uvicorn.run(
        "backend.app:create_app", factory=True, host=args.host, port=preflight.PORT,
        reload=args.reload, reload_dirs=[str(ROOT / "backend")] if args.reload else None,
    )


if __name__ == "__main__":
    main()
