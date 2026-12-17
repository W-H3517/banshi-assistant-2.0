import asyncio
import json
from types import SimpleNamespace

import httpx2
import pytest
from pydantic_ai import DeferredToolRequests

from backend.agent import create_agent
from backend.config import ROOT, Settings
from backend.models import VLLM_TIMEOUT, create_model, model_settings, vllm_http_client


async def no_catalog():
    return ""


def test_provider_config_keeps_keys_separate_and_existing_conversations(monkeypatch):
    names = ["MODEL_PROVIDER", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "OPENAI_API_KEY",
             "OPENAI_MODEL", "OPENAI_API", "OPENAI_REASONING_EFFORT"]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("backend.config.dotenv_values", lambda *args, **kwargs: {
        "DEEPSEEK_API_KEY": "deepseek-test", "OPENAI_API_KEY": "openai-test",
        "OPENAI_MODEL": "gpt-6-astra", "OPENAI_REASONING_EFFORT": "low"})
    previous = Settings.load()
    assert previous.api_key == "deepseek-test" and previous.conversation_model == "deepseek-flash"
    monkeypatch.setenv("MODEL_PROVIDER", "openai")
    current = Settings.load()
    assert current.api_key == "openai-test" and current.model == "gpt-6-astra"
    assert current.conversation_model == "openai:responses:gpt-6-astra"
    assert current.reasoning_effort == "low"
    assert "extra_body" not in model_settings(current, "user")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert Settings.load().api_key == ""
    monkeypatch.setenv("OPENAI_MODEL", "")
    with pytest.raises(ValueError, match="OPENAI_MODEL"):
        Settings.load()


def test_ollama_config_needs_no_key(monkeypatch):
    for name in ["MODEL_PROVIDER", "OLLAMA_MODEL", "OLLAMA_BASE_URL"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("backend.config.dotenv_values", lambda *args, **kwargs: {
        "MODEL_PROVIDER": "ollama", "DEEPSEEK_API_KEY": "deepseek-test"})
    settings = Settings.load()
    assert settings.api_key == "" and settings.model_ready
    assert settings.conversation_model == "ollama:qwen3.5:9b-q8_0"
    assert settings.ollama_base_url == "http://localhost:11434/v1"
    monkeypatch.setenv("OLLAMA_MODEL", "other:14b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:9000/v1")
    settings = Settings.load()
    assert settings.conversation_model == "ollama:other:14b"
    assert settings.ollama_base_url == "http://127.0.0.1:9000/v1"
    assert not Settings(api_key="").model_ready and Settings(api_key="k").model_ready


async def test_ollama_tool_roundtrip_uses_local_endpoint_without_thinking():
    settings = Settings(provider="ollama", model="qwen3.5:4b")
    requests, calls = [], []

    async def search(query, document_id, node_id, sent_cards):
        calls.append(query)
        return {"items": [], "experiences": [], "rule_cards": [], "queries": query}

    def handler(request):
        assert request.url.host == "localhost" and request.url.port == 11434
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "qwen3.5:4b" and body["reasoning_effort"] == "none"
        assert "thinking" not in body and "user_id" not in body and "store" not in body
        assert all(t["function"].get("strict", False) is False for t in body["tools"])
        message = {"role": "assistant", "tool_calls": [{"id": "call_1", "type": "function", "function": {
            "name": "search_documents", "arguments": json.dumps({"queries": ["住宿限额"]})}}]} if len(requests) == 1 else {
            "role": "assistant", "content": "完成"}
        return httpx2.Response(200, json={
            "id": f"chat_{len(requests)}", "object": "chat.completion", "created": 1, "model": settings.model,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if len(requests) == 1 else "stop"}]})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = create_model(settings, http_client=client)
        agent = create_agent(settings, "user", SimpleNamespace(knowledge=SimpleNamespace(search_bundle=search, catalog=no_catalog)), model=model)
        result = await agent.run("检查工具流转")
    assert result.output == "完成" and calls == [["住宿限额"]] and len(requests) == 2


def test_vllm_config_reads_key_and_endpoint(monkeypatch):
    for name in ["MODEL_PROVIDER", "VLLM_API_KEY", "VLLM_MODEL", "VLLM_BASE_URL", "VLLM_CA_CERT", "VLLM_PROXY",
                 "VLLM_REASONING_EFFORT"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("backend.config.dotenv_values", lambda *args, **kwargs: {
        "MODEL_PROVIDER": "vllm", "DEEPSEEK_API_KEY": "deepseek-test"})
    settings = Settings.load()
    assert settings.api_key == "" and not settings.model_ready
    assert settings.conversation_model == "vllm:qwen"
    assert settings.vllm_base_url == "https://10.8.58.66:8000/v1"
    assert settings.vllm_ca_cert is None and settings.vllm_reasoning_effort is None and settings.vllm_proxy is None
    assert "extra_body" not in model_settings(settings, "user")
    monkeypatch.setenv("VLLM_API_KEY", "vllm-test")
    monkeypatch.setenv("VLLM_BASE_URL", "https://127.0.0.1:8000/v1")
    monkeypatch.setenv("VLLM_CA_CERT", "certs/vllm-ca.crt")
    monkeypatch.setenv("VLLM_REASONING_EFFORT", "high")
    monkeypatch.setenv("VLLM_PROXY", "socks5h://127.0.0.1:10800")
    settings = Settings.load()
    assert settings.vllm_proxy == "socks5h://127.0.0.1:10800"
    assert settings.api_key == "vllm-test" and settings.model_ready
    assert settings.vllm_base_url == "https://127.0.0.1:8000/v1"
    assert settings.vllm_ca_cert == ROOT / "certs/vllm-ca.crt"
    assert model_settings(settings, "user")["extra_body"] == {"chat_template_kwargs": {"reasoning_effort": "high"}}
    monkeypatch.setenv("VLLM_PROXY", "127.0.0.1:10800")
    with pytest.raises(ValueError, match="VLLM_PROXY"):
        Settings.load()
    monkeypatch.setenv("VLLM_PROXY", "")
    monkeypatch.setenv("VLLM_REASONING_EFFORT", "medium")
    with pytest.raises(ValueError, match="VLLM_REASONING_EFFORT"):
        Settings.load()


def test_vllm_client_trusts_only_given_ca_with_long_read_and_connect_retries(tmp_path):
    client = vllm_http_client(None)
    assert client is vllm_http_client(None)
    assert client.timeout == VLLM_TIMEOUT and VLLM_TIMEOUT.read >= 120 and VLLM_TIMEOUT.connect <= 10
    assert client._transport._pool._retries == 2
    assert client._transport._pool._keepalive_expiry < 75
    with pytest.raises(FileNotFoundError):
        vllm_http_client(tmp_path / "missing.crt")


async def test_vllm_proxy_routes_model_requests_through_socks5h():
    """VLLM_PROXY 生效时模型请求经 SOCKS5 握手转发到目标地址；未设置时不经代理。"""
    targets = []

    async def socks(reader, writer):
        await reader.readexactly(3)  # 版本 + 1 种认证方式
        writer.write(b"\x05\x00")
        header = await reader.readexactly(4)
        size = {1: 4, 4: 16}.get(header[3]) or (await reader.readexactly(1))[0]
        address = await reader.readexactly(size)
        port = int.from_bytes(await reader.readexactly(2), "big")
        targets.append((".".join(map(str, address)) if header[3] == 1 else address.decode(), port))
        writer.write(b"\x05\x00\x00\x01" + bytes(6))
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(socks, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        settings = Settings(provider="vllm", api_key="k", vllm_proxy=f"socks5h://127.0.0.1:{port}")
        client = vllm_http_client(settings.vllm_ca_cert, settings.vllm_proxy)
        assert client is not vllm_http_client(None) and client.timeout == VLLM_TIMEOUT
        response = await client.get("http://10.8.58.66:8000/v1/models")
    assert response.text == "ok" and targets == [("10.8.58.66", 8000)]


async def test_vllm_tool_roundtrip_sends_bearer_and_uses_server_default_thinking():
    settings = Settings(provider="vllm", model="qwen", api_key="vllm-key")
    assert settings.vllm_base_url.startswith("https://")
    requests, calls = [], []

    async def search(query, document_id, node_id, sent_cards):
        calls.append(query)
        return {"items": [], "experiences": [], "rule_cards": [], "queries": query}

    def handler(request):
        assert request.url.host == "10.8.58.66" and request.url.port == 8000
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer vllm-key"
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "qwen"
        assert "chat_template_kwargs" not in body and "reasoning_effort" not in body and "thinking" not in body and "store" not in body
        assert all(t["function"].get("strict", False) is False for t in body["tools"])
        message = {"role": "assistant", "tool_calls": [{"id": "call_1", "type": "function", "function": {
            "name": "search_documents", "arguments": json.dumps({"queries": ["住宿限额"]})}}]} if len(requests) == 1 else {
            "role": "assistant", "content": "完成", "reasoning": None}
        return httpx2.Response(200, json={
            "id": f"chat_{len(requests)}", "object": "chat.completion", "created": 1, "model": settings.model,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if len(requests) == 1 else "stop"}]})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = create_model(settings, http_client=client)
        agent = create_agent(settings, "user", SimpleNamespace(knowledge=SimpleNamespace(search_bundle=search, catalog=no_catalog)), model=model)
        result = await agent.run("检查工具流转")
    assert result.output == "完成" and calls == [["住宿限额"]] and len(requests) == 2
    assert "timeout" not in model_settings(settings, "user")


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
@pytest.mark.parametrize("tool_name", ["search_documents", "ask_question"])
async def test_openai_tool_roundtrip_has_no_deepseek_parameters(api, tool_name):
    settings = Settings(provider="openai", api_key="mock-key", model="gpt-6-astra" if api == "responses" else "gpt-5.6-terra",
                        openai_api=api, reasoning_effort="low" if api == "responses" else "none")
    requests = []
    calls = []

    async def search(query, document_id, node_id, sent_cards):
        calls.append(query)
        return {"items": [], "experiences": [], "rule_cards": [], "queries": query}

    def handler(request):
        assert request.url.host == "api.openai.com"
        assert request.url.path == "/v1/" + ("responses" if api == "responses" else "chat/completions")
        body = json.loads(request.content)
        requests.append(body)
        assert "thinking" not in body and "user_id" not in body and body["store"] is False
        schemas = body["tools"] if api == "responses" else [t["function"] for t in body["tools"]]
        assert {t["name"] for t in schemas} == {
            "search_documents", "ask_question", "query_table", "read_page"}
        assert all(t.get("strict", False) is False for t in schemas)
        arguments = {"queries": ["住宿限额", "凭据报销"]} if tool_name == "search_documents" else {"question": "是否已获审批人同意？"}
        if len(requests) == 2:
            returned = body["input"] if api == "responses" else body["messages"]
            assert "rule_cards" in json.dumps(returned)
        if api == "responses":
            assert body["reasoning"]["effort"] == settings.reasoning_effort
            output = [{"id": "fc_1", "type": "function_call", "status": "completed",
                       "call_id": "call_1", "name": tool_name, "arguments": json.dumps(arguments)}] if len(requests) == 1 else [
                {"id": "msg_1", "type": "message", "status": "completed", "role": "assistant",
                 "content": [{"type": "output_text", "text": "完成", "annotations": []}]}]
            payload = {"id": f"resp_{len(requests)}", "object": "response", "created_at": 1,
                       "status": "completed", "model": settings.model, "output": output,
                       "parallel_tool_calls": True, "tool_choice": "auto", "tools": []}
        else:
            assert body["reasoning_effort"] == settings.reasoning_effort
            message = {"role": "assistant", "tool_calls": [{"id": "call_1", "type": "function",
                       "function": {"name": tool_name, "arguments": json.dumps(arguments)}}]} if len(requests) == 1 else {
                "role": "assistant", "content": "完成"}
            payload = {"id": f"chat_{len(requests)}", "object": "chat.completion", "created": 1, "model": settings.model,
                       "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if len(requests) == 1 else "stop"}]}
        return httpx2.Response(200, json=payload)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = create_model(settings, http_client=client)
        agent = create_agent(settings, "user", SimpleNamespace(knowledge=SimpleNamespace(search_bundle=search, catalog=no_catalog)), model=model)
        result = await agent.run("检查工具流转")
    if tool_name == "search_documents":
        assert result.output == "完成" and calls == [["住宿限额", "凭据报销"]]
        assert len(requests) == 2
    else:
        assert isinstance(result.output, DeferredToolRequests)
        assert result.output.calls[0].args_as_dict()["question"] == "是否已获审批人同意？"
        assert not calls and len(requests) == 1
