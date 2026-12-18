import os
import subprocess
import sys

import pytest
from uvicorn.importer import import_from_string

from backend.__main__ import main
from backend.config import ROOT


@pytest.mark.parametrize("mode", ["simple", "detailed"])
def test_reload_uses_importable_factory_and_inherits_log_mode(monkeypatch, mode):
    monkeypatch.setenv("BANSHI_LOG_MODE", "simple")
    monkeypatch.setattr(sys, "argv", ["backend", "--reload", "--log-mode", mode])
    invocation = {}

    def capture(app, **kwargs):
        invocation.update(app=app, **kwargs)

    monkeypatch.setattr("backend.__main__.uvicorn.run", capture)
    # 只验证启动参数；自检（模型、索引、端口）另有测试，不受本机是否已有后端在运行影响。
    monkeypatch.setattr("backend.__main__.preflight.run", lambda settings, host, https, port: ([], []))
    main()
    assert callable(import_from_string(invocation["app"]))
    assert invocation["factory"] is True
    assert invocation["reload"] is True
    assert invocation["reload_dirs"] == [str(ROOT / "backend")]
    assert invocation["port"] == 8000
    # 使用新 Python 进程加载配置，验证重载子进程不会丢失命令行指定的日志模式。
    result = subprocess.check_output([
        sys.executable, "-c",
        "from backend.config import Settings; print(Settings.load().log_mode)",
    ], cwd=ROOT, env=os.environ.copy(), text=True)
    assert result.strip() == mode


def test_http_port_redirects_to_https_same_path():
    import asyncio

    from backend.__main__ import redirect_to_https

    sent = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/chat/1", "query_string": b"a=1",
             "headers": [(b"host", b"10.1.80.49:8000")]}
    asyncio.run(redirect_to_https(scope, None, send))
    assert sent[0]["status"] == 307
    assert dict(sent[0]["headers"])[b"location"] == b"https://10.1.80.49/chat/1?a=1"
