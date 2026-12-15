"""院内 vLLM 模型服务自检：模型列表 → 普通对话 → 工具调用 → 图片输入 → 思考回传的两轮工具调用
→ 一页原页图片占多少 token，任一步失败即停止并给出原因分类。

用法（项目根目录）：uv run --locked python scripts/check_llm.py
读取 .env 中的 VLLM_* 配置，不论 MODEL_PROVIDER 当前是什么；不打印密钥。
"""

import asyncio
import base64
import io
import json
import os
import ssl
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

import openai
from PIL import Image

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


def diagnose(error, proxy=None):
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
        if proxy:
            return "网络问题", (f"经代理 {proxy} 无法连接服务端（{type(cause).__name__}: {cause}）：确认 SSH 隧道"
                             "（ssh -N -D）仍在运行、端口与 VLLM_PROXY 一致，笔记本的 iNode VPN 已连接")
        return "网络问题", (f"无法连接服务端（{type(cause).__name__}: {cause}）：确认 iNode VPN 已连接、"
                         "地址与端口正确；若 VLLM_BASE_URL 写成 http:// 会被服务端拒绝")
    if isinstance(error, openai.APIStatusError):
        return "服务端问题", f"HTTP {error.status_code}：{error.message}"
    return "未知问题", repr(error)


PROXY = None  # main() 读取配置后填入，供 diagnose 给出代理相关建议


async def step(title, action):
    print(f"\n[{title}]", flush=True)
    started = time.perf_counter()
    try:
        detail = await action()
    except RuntimeError as error:
        print(f"  失败 · 返回内容不符合预期：{error}")
        return False
    except Exception as error:  # noqa: BLE001 — 自检要把任何失败归类后报告
        kind, advice = diagnose(error, PROXY)
        print(f"  失败 · {kind}：{advice}")
        return False
    print(f"  通过（{time.perf_counter() - started:.1f} 秒）{detail}")
    return True


async def main():
    os.environ["MODEL_PROVIDER"] = "vllm"
    settings = Settings.load()
    ca = settings.vllm_ca_cert
    global PROXY
    PROXY = settings.vllm_proxy
    print("配置：")
    print(f"  VLLM_BASE_URL = {settings.vllm_base_url}")
    print(f"  VLLM_MODEL    = {settings.model}")
    print(f"  VLLM_CA_CERT  = {ca or '（未设置，使用系统默认信任库）'}"
          + ("" if ca is None else ("（文件存在）" if ca.exists() else "（文件不存在！）")))
    print(f"  VLLM_PROXY    = {settings.vllm_proxy or '（未设置，直连）'}")
    print(f"  VLLM_API_KEY  = {'已设置' if settings.api_key else '未设置！'}")
    print(f"  VLLM_REASONING_EFFORT = {settings.vllm_reasoning_effort or '（未设置，使用服务端默认值）'}")
    if not settings.api_key:
        print("\n失败 · 密钥问题：.env 中 VLLM_API_KEY 为空")
        return 1
    if not settings.vllm_base_url.startswith("https://"):
        print("\n失败 · 地址问题：服务端只接受 HTTPS，VLLM_BASE_URL 须以 https:// 开头")
        return 1

    try:
        http_client = vllm_http_client(ca, settings.vllm_proxy)
    except Exception as error:  # noqa: BLE001
        kind, advice = diagnose(error, PROXY)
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

    # 思考强度 high 时思考也计入 max_tokens，额度要留足，否则正文为空。
    async def chat():
        response = await client.chat.completions.create(
            model=settings.model, max_tokens=4096, extra_body=extra_body,
            messages=[{"role": "user", "content": "请只回复四个字：连接正常"}])
        message = response.choices[0].message
        reasoning = getattr(message, "reasoning", None)
        if not message.content:
            raise RuntimeError(f"回复正文为空（finish_reason={response.choices[0].finish_reason}）")
        return (f"\n  回复：{message.content.strip()!r}；思考内容：{'有' if reasoning else '无'}；"
                f"用量：输入 {response.usage.prompt_tokens} / 输出 {response.usage.completion_tokens} token")

    async def tools():
        response = await client.chat.completions.create(
            model=settings.model, max_tokens=4096, extra_body=extra_body, tools=[TOOL], tool_choice="auto",
            messages=[{"role": "user", "content": "请调用 search_documents 工具检索“差旅住宿标准”，不要直接回答。"}])
        message = response.choices[0].message
        if not message.tool_calls:
            raise RuntimeError(
                f"没有返回 tool_calls 字段，正文为：{(message.content or '')[:200]!r}。"
                "若正文里是 <tool_call> 文本，说明服务端未启用工具解析（--enable-auto-tool-choice --tool-call-parser）")
        call = message.tool_calls[0]
        arguments = json.loads(call.function.arguments)
        return f"\n  tool_calls：{call.function.name}({json.dumps(arguments, ensure_ascii=False)})"

    async def image():
        # 左红右蓝的图片，按应用的做法以 base64 data URI 放进 content 的 image_url。
        picture = Image.new("RGB", (400, 200), "red")
        picture.paste((0, 0, 255), (200, 0, 400, 200))
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG")
        uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
        response = await client.chat.completions.create(
            model=settings.model, max_tokens=4096, extra_body=extra_body,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "图片左半边和右半边分别是什么颜色？只回答两个颜色。"},
                {"type": "image_url", "image_url": {"url": uri}}]}])
        content = response.choices[0].message.content or ""
        if "红" not in content or "蓝" not in content:
            raise RuntimeError(f"没有认出图片颜色，回复为：{content[:200]!r}。确认服务端已开启图片输入")
        return f"\n  回复：{content.strip()!r}；输入 {response.usage.prompt_tokens} token"

    async def reasoning_roundtrip():
        # 第一轮让模型调用工具，第二轮把它的思考内容放在 reasoning 字段里随 tool_calls 一起回传。
        messages = [{"role": "user", "content": "请调用 search_documents 检索“出差住宿标准”，拿到结果后用一句话回答。"}]
        first = await client.chat.completions.create(
            model=settings.model, max_tokens=4096, extra_body=extra_body, tools=[TOOL], tool_choice="auto",
            messages=messages)
        message = first.choices[0].message
        if not message.tool_calls:
            raise RuntimeError(f"第一轮没有调用工具，正文为：{(message.content or '')[:200]!r}")
        reasoning = getattr(message, "reasoning", None) or ""
        call = message.tool_calls[0]
        messages += [
            {"role": "assistant", "content": message.content or "", "reasoning": reasoning,
             "tool_calls": [{"id": call.id, "type": "function",
                             "function": {"name": call.function.name, "arguments": call.function.arguments}}]},
            {"role": "tool", "tool_call_id": call.id,
             "content": json.dumps({"items": [{"content": "一般地区住宿费每人每天不超过 400 元。"}]}, ensure_ascii=False)},
        ]
        second = await client.chat.completions.create(
            model=settings.model, max_tokens=4096, extra_body=extra_body, tools=[TOOL], messages=messages)
        answer = second.choices[0].message.content or ""
        if not answer:
            raise RuntimeError(f"第二轮回复正文为空（finish_reason={second.choices[0].finish_reason}）")
        cached = getattr(getattr(second.usage, "prompt_tokens_details", None), "cached_tokens", None)
        return (f"\n  第一轮思考：{len(reasoning)} 字，已随 tool_calls 回传；第二轮回复：{answer.strip()[:80]!r}"
                + (f"；前缀缓存命中 {cached} token" if cached is not None else ""))

    async def page_tokens():
        # 看原页按长边 2048 渲染，A4 页为 1449×2048；同一句提问带图和不带图的输入 token 之差就是一页图片的占用。
        picture = Image.new("RGB", (1449, 2048), "white")
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG")
        uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
        question = {"type": "text", "text": "这是一张空白页吗？只回答是或不是。"}
        counts = []
        for content in ([question], [question, {"type": "image_url", "image_url": {"url": uri}}]):
            response = await client.chat.completions.create(
                model=settings.model, max_tokens=4096, extra_body=extra_body,
                messages=[{"role": "user", "content": content}])
            counts.append(response.usage.prompt_tokens)
        return f"\n  一页 A4 原页图片（1449×2048）约占 {counts[1] - counts[0]} token"

    try:
        for title, action in [("1/6 GET /v1/models", models), ("2/6 普通对话", chat), ("3/6 工具调用", tools),
                              ("4/6 图片输入", image), ("5/6 思考回传的两轮工具调用", reasoning_roundtrip),
                              ("6/6 原页图片的 token 占用", page_tokens)]:
            if not await step(title, action):
                return 1
    finally:
        await http_client.aclose()
    print("\n全部通过：证书、密钥、网络、工具调用、图片输入与思考回传均正常，原页图片占用见第 6 步。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
