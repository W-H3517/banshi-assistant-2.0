"""院内 vLLM 模型服务自检：模型列表 → 普通对话 → 工具调用，任一步失败即停止并给出原因分类。

用法（项目根目录）：uv run --locked python scripts/check_llm.py
读取 .env 中的 VLLM_* 配置，不论 MODEL_PROVIDER 当前是什么；不打印密钥。
"""

import asyncio
import json
import os
import ssl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

import openai

from backend.config import Settings
from backend.models import vllm_http_client

TOOL = {"type": "function", "function": {
    "name": "search_documents", "description": "按查询检索制度文件正文。",
    "parameters": {"type": "object", "properties": {
        "queries": {"type": "array", "items": {"type": "string"}, "description": "1至4个检索查询"}},
        "required": ["queries"]}}}


def find_cause(error, kind):
    while error is not None:
        if isinstance(error, kind):
            return error
        error = error.__cause__ or error.__context__
    return None


def diagnose(error):
    """把异常归为证书、密钥、网络、超时或服务端问题，并给出处理建议。"""
    if isinstance(error, FileNotFoundError):
        return "证书问题", "找不到 CA 证书文件；检查 VLLM_CA_CERT 路径（相对项目根目录或绝对路径）"
    if isinstance(error, ssl.SSLError) and not isinstance(error, ssl.SSLCertVerificationError):
        return "证书问题", f"CA 证书文件无法加载（{error}）；确认是 PEM 格式的 CA 证书"
    if isinstance(error, openai.AuthenticationError):
        return "密钥问题", "服务端返回 401：VLLM_API_KEY 未填、填错或已过期"
    if isinstance(error, openai.PermissionDeniedError):
        return "密钥问题", "服务端返回 403：密钥无权访问该接口"
    if isinstance(error, openai.NotFoundError):
        return "地址或模型名问题", "服务端返回 404：检查 VLLM_BASE_URL 是否以 /v1 结尾、VLLM_MODEL 是否为 qwen"
    if isinstance(error, openai.APITimeoutError):
        return "超时", "连接或读取超时：确认 iNode VPN 已连接；若连接正常而读取超时，是服务端繁忙"
    if isinstance(error, openai.APIConnectionError):
        verify = find_cause(error, ssl.SSLCertVerificationError)
        if verify:
            return "证书问题", (f"服务端证书校验失败（{verify.verify_message}）：VLLM_CA_CERT 未配置、"
                             "证书不是签发服务端证书的那张院内 CA，或地址与证书中的 IP 不符")
        if find_cause(error, ssl.SSLError):
            return "证书问题", "TLS 握手失败：确认 VLLM_BASE_URL 以 https:// 开头"
        cause = error.__cause__ or error
        return "网络问题", (f"无法连接服务端（{type(cause).__name__}: {cause}）：确认 iNode VPN 已连接、"
                         "地址与端口正确；若 VLLM_BASE_URL 写成 http:// 会被服务端拒绝")
    if isinstance(error, openai.APIStatusError):
        return "服务端问题", f"HTTP {error.status_code}：{error.message}"
    return "未知问题", repr(error)


async def step(title, action):
    print(f"\n[{title}]", flush=True)
    started = time.perf_counter()
    try:
        detail = await action()
    except RuntimeError as error:
        print(f"  失败 · 返回内容不符合预期：{error}")
        return False
    except Exception as error:  # noqa: BLE001 — 自检要把任何失败归类后报告
        kind, advice = diagnose(error)
        print(f"  失败 · {kind}：{advice}")
        return False
    print(f"  通过（{time.perf_counter() - started:.1f} 秒）{detail}")
    return True


async def main():
    os.environ["MODEL_PROVIDER"] = "vllm"
    settings = Settings.load()
    ca = settings.vllm_ca_cert
    print("配置：")
    print(f"  VLLM_BASE_URL = {settings.vllm_base_url}")
    print(f"  VLLM_MODEL    = {settings.model}")
    print(f"  VLLM_CA_CERT  = {ca or '（未设置，使用系统默认信任库）'}"
          + ("" if ca is None else ("（文件存在）" if ca.exists() else "（文件不存在！）")))
    print(f"  VLLM_API_KEY  = {'已设置' if settings.api_key else '未设置！'}")
    print(f"  VLLM_REASONING_EFFORT = {settings.vllm_reasoning_effort or '（未设置，使用服务端默认值）'}")
    if not settings.api_key:
        print("\n失败 · 密钥问题：.env 中 VLLM_API_KEY 为空")
        return 1
    if not settings.vllm_base_url.startswith("https://"):
        print("\n失败 · 地址问题：服务端只接受 HTTPS，VLLM_BASE_URL 须以 https:// 开头")
        return 1

    try:
        http_client = vllm_http_client(ca)
    except Exception as error:  # noqa: BLE001
        kind, advice = diagnose(error)
        print(f"\n失败 · {kind}：{advice}")
        return 1
    client = openai.AsyncOpenAI(base_url=settings.vllm_base_url, api_key=settings.api_key,
                                http_client=http_client, max_retries=0)
    effort = settings.vllm_reasoning_effort
    extra_body = {"chat_template_kwargs": {"reasoning_effort": effort}} if effort else None

    async def models():
        names = [m.id async for m in client.models.list()]
        if settings.model not in names:
            raise RuntimeError(f"模型列表 {names} 中没有 VLLM_MODEL={settings.model}")
        return f"模型：{names}"

    async def chat():
        response = await client.chat.completions.create(
            model=settings.model, max_tokens=64, extra_body=extra_body,
            messages=[{"role": "user", "content": "请只回复四个字：连接正常"}])
        message = response.choices[0].message
        reasoning = getattr(message, "reasoning", None)
        if not message.content:
            raise RuntimeError(f"回复正文为空（finish_reason={response.choices[0].finish_reason}）")
        return (f"\n  回复：{message.content.strip()!r}；思考内容：{'有' if reasoning else '无'}；"
                f"用量：输入 {response.usage.prompt_tokens} / 输出 {response.usage.completion_tokens} token")

    async def tools():
        response = await client.chat.completions.create(
            model=settings.model, max_tokens=256, extra_body=extra_body, tools=[TOOL], tool_choice="auto",
            messages=[{"role": "user", "content": "请调用 search_documents 工具检索“差旅住宿标准”，不要直接回答。"}])
        message = response.choices[0].message
        if not message.tool_calls:
            raise RuntimeError(
                f"没有返回 tool_calls 字段，正文为：{(message.content or '')[:200]!r}。"
                "若正文里是 <tool_call> 文本，说明服务端未启用工具解析（--enable-auto-tool-choice --tool-call-parser）")
        call = message.tool_calls[0]
        arguments = json.loads(call.function.arguments)
        return f"\n  tool_calls：{call.function.name}({json.dumps(arguments, ensure_ascii=False)})"

    try:
        for title, action in [("1/3 GET /v1/models", models), ("2/3 普通对话", chat), ("3/3 工具调用", tools)]:
            if not await step(title, action):
                return 1
    finally:
        await http_client.aclose()
    print("\n全部通过：证书、密钥、网络与工具调用均正常。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
