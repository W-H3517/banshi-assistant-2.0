import argparse
import asyncio
import contextlib
import os
import sys

import uvicorn

from . import preflight
from .config import ROOT, Settings


async def redirect_to_https(scope, receive, send):
    """--https 时 8000 端口的全部请求都跳到 https 同一路径，旧书签和链接继续可用。

    用 307 临时跳转：浏览器不会永久记住，以后去掉 --https 时旧地址马上恢复。
    """
    if scope["type"] != "http":
        return
    host = dict(scope["headers"]).get(b"host", b"").decode().rsplit(":", 1)[0]
    query = scope["query_string"].decode()
    location = f"https://{host}{scope['path']}" + (f"?{query}" if query else "")
    await send({"type": "http.response.start", "status": 307,
                "headers": [(b"location", location.encode()), (b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


async def serve_https(host, port, cert_file, key_file):
    """同一进程里跑两个服务：443 提供网页，8000 跳转。Ctrl+C 由网页服务接管，它停下后再停跳转服务。

    浏览器的 HTTPS 空闲连接在停服务时要等对方回应 TLS 关闭握手，不回就卡满 30 秒，
    再按 Ctrl+C 也跳不过；所以最多等 5 秒，到时直接断开剩下的连接。
    """
    https = uvicorn.Server(uvicorn.Config(
        "backend.app:create_app", factory=True, host=host, port=preflight.HTTPS_PORT,
        ssl_certfile=str(cert_file), ssl_keyfile=str(key_file), timeout_graceful_shutdown=5,
    ))
    redirect = uvicorn.Server(uvicorn.Config(
        redirect_to_https, host=host, port=port, log_level="warning",
    ))
    redirect.capture_signals = contextlib.nullcontext
    redirecting = asyncio.create_task(redirect.serve())
    await https.serve()
    redirect.should_exit = True
    await redirecting


def main():
    parser = argparse.ArgumentParser(description="办事助手本地服务")
    parser.add_argument("--log-mode", choices=("simple", "detailed"), default="simple",
                        help="日志模式：simple 摘要（默认）；detailed 模型和工具输入输出")
    parser.add_argument("--reload", action="store_true", help="开发模式：后端 Python 修改后自动重启")
    parser.add_argument("--host", default=preflight.HOST,
                        help="监听地址：默认 127.0.0.1 只允许本机访问；0.0.0.0 允许局域网其他电脑访问")
    parser.add_argument("--port", type=int, default=preflight.PORT,
                        help="网页端口，默认 8000；同一台电脑再开一个后端（如测试副本）时换一个，如 8001。--https 时为跳转端口")
    parser.add_argument("--https", action="store_true",
                        help="用 HTTPS 提供网页（443 端口），8000 端口自动跳转；证书先用 scripts/make_cert.py 生成")
    args = parser.parse_args()
    if args.https and args.reload:
        parser.error("--https 不能和 --reload 同时使用：开发时请用默认的 http")
    # Uvicorn 重载使用子进程；通过进程环境继承启动参数，不修改本地 .env。
    os.environ["BANSHI_LOG_MODE"] = args.log_mode
    settings = Settings.load()
    # 启动前自检只在这里做一次；重载子进程不经过本入口。
    problems, warnings = preflight.run(settings, args.host, args.https, args.port)
    if problems:
        print("启动前自检未通过，已中止启动：\n\n" + "\n\n".join(problems), file=sys.stderr)
        sys.exit(1)
    for warning in warnings:
        print(f"提醒：{warning}", file=sys.stderr)
    if args.https:
        # 与 uvicorn.run 一致：Ctrl+C 退出时不打印 KeyboardInterrupt 堆栈。
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve_https(args.host, args.port, *preflight.cert_paths(settings.data_dir)))
        return
    uvicorn.run(
        "backend.app:create_app", factory=True, host=args.host, port=args.port,
        reload=args.reload, reload_dirs=[str(ROOT / "backend")] if args.reload else None,
    )


if __name__ == "__main__":
    main()
