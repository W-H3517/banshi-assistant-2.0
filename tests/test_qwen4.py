"""院内 vLLM（Qwen4）：图片提问、思考强度、思考内容按 preserve_thinking 回传。

服务端在内网，这里用模拟的流式接口覆盖纯文字、带图片、多轮工具调用三类问答；真实模型用 scripts/check_llm.py 自检。"""

import base64
import io
import json

import httpx2
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.agent import create_agent
from backend.app import create_app
from backend.config import Settings
from backend.context import compact_turn, estimate
from backend.images import DROPPED_NOTE, MAX_EDGE, limit_images, prepare_images
from backend.models import VLLM_TIMEOUT, create_model
from tests.test_app import login


def chunks(*deltas, reason="stop"):
    """流式响应：每个 delta 一段，最后一段带结束原因。"""
    frames = []
    for index, delta in enumerate(deltas):
        body = {"id": "chat-test", "object": "chat.completion.chunk", "created": 1, "model": "qwen",
                "choices": [{"index": 0, "delta": delta,
                             "finish_reason": reason if index == len(deltas) - 1 else None}]}
        frames.append(f"data: {json.dumps(body, ensure_ascii=False)}\n\n")
    frames.append("data: [DONE]\n\n")
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content="".join(frames).encode())


def think_then_call(thought, name, arguments, call_id):
    return chunks({"role": "assistant", "reasoning": thought},
                  {"tool_calls": [{"index": 0, "id": call_id, "type": "function",
                                   "function": {"name": name, "arguments": json.dumps(arguments)}}]},
                  reason="tool_calls")


def think_then_answer(thought, answer):
    return chunks({"role": "assistant", "reasoning": thought}, {"content": answer})


def data_uri(image, fmt="PNG"):
    buffer = io.BytesIO()
    image.save(buffer, fmt)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(buffer.getvalue()).decode()


def assistants(body):
    return [message for message in body["messages"] if message["role"] == "assistant"]


@pytest.fixture
def qwen(tmp_path):
    """接到模拟 vLLM 的应用；replies 按顺序给出每次请求的响应，requests 记下请求体。"""
    state = {"requests": [], "replies": []}

    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["stream"] is True and body["model"] == "qwen"
        state["requests"].append(body)
        return state["replies"].pop(0)

    def factory(settings, user_id, db):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        return create_agent(settings, user_id, db, model=create_model(settings, http_client=client))

    def start(**options):
        settings = Settings(data_dir=tmp_path, provider="vllm", model="qwen", api_key="vllm-key", **options)
        return TestClient(create_app(settings, agent_factory=factory))

    state["start"] = start
    return state


def new_conversation(client):
    login(client, "alice")
    return "/api/conversations/" + client.post("/api/conversations").json()["id"]


def test_text_turn_uses_server_default_effort_and_keeps_thinking_hidden_but_saved(qwen):
    qwen["replies"] += [think_then_answer("先想想住宿标准", "住宿每晚不超过 400 元。"),
                        think_then_answer("第二轮的思考", "是的。")]
    with qwen["start"]() as client:
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "住宿标准是多少？"})
        assert '"type": "done"' in response.text, response.text
        # 思考内容不推给界面，也不进 transcript。
        assert "先想想" not in response.text
        detail = client.get(path).json()
        assert detail["transcript"][-1]["text"] == "住宿每晚不超过 400 元。"
        assert "先想想" not in json.dumps(detail, ensure_ascii=False)
        # 未配置思考强度：不发送，使用服务端默认值（high）。
        assert "chat_template_kwargs" not in qwen["requests"][0]
        client.post(path + "/turn", json={"prompt": "确定吗？"})
        # 下一轮请求里，上一轮 assistant 消息的思考放在 reasoning 字段回传。
        previous = assistants(qwen["requests"][1])
        assert previous[-1]["reasoning"] == "先想想住宿标准"
        assert previous[-1]["content"] == "住宿每晚不超过 400 元。"
        assert "先想想" not in previous[-1]["content"]


def test_configured_effort_is_sent_per_request(qwen):
    qwen["replies"].append(think_then_answer("想", "好的。"))
    with qwen["start"](vllm_reasoning_effort="xhigh") as client:
        path = new_conversation(client)
        client.post(path + "/turn", json={"prompt": "你好"})
    assert qwen["requests"][0]["chat_template_kwargs"] == {"reasoning_effort": "xhigh"}


def test_multi_tool_turn_sends_back_thinking_with_each_tool_call(qwen):
    qwen["replies"] += [
        think_then_call("思考一：先查住宿", "search_documents", {"queries": ["住宿标准"]}, "call_1"),
        think_then_call("思考二：再查伙食", "search_documents", {"queries": ["伙食补助"]}, "call_2"),
        think_then_answer("思考三：可以回答了", "住宿和伙食标准如下。"),
        think_then_answer("思考四", "补充说明。"),
    ]
    with qwen["start"]() as client:
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "出差住宿和伙食标准？"})
        assert '"type": "done"' in response.text, response.text
        requests = qwen["requests"]
        assert len(requests) == 3
        # 第二次请求：带 tool_calls 的上一步连同思考回传。
        second = assistants(requests[1])
        assert second[-1]["tool_calls"][0]["id"] == "call_1" and second[-1]["reasoning"] == "思考一：先查住宿"
        # 第三次请求：两步工具调用的思考都在。
        third = assistants(requests[2])
        assert [m["reasoning"] for m in third] == ["思考一：先查住宿", "思考二：再查伙食"]
        detail = client.get(path).json()
        assert [tool["name"] for tool in detail["transcript"][-1]["tools"]] == ["search_documents"] * 2
        assert "思考" not in json.dumps(detail, ensure_ascii=False)
        # 跨轮：下一次提问时，上一轮所有步骤（含工具调用轮次）的思考都随历史回传。
        client.post(path + "/turn", json={"prompt": "那交通呢？"})
        fourth = assistants(requests[3])
        assert [m.get("reasoning") for m in fourth] == ["思考一：先查住宿", "思考二：再查伙食", "思考三：可以回答了"]


def test_image_turn_sends_compressed_data_uri_and_can_be_viewed(qwen):
    qwen["replies"] += [think_then_answer("看图", "这是一张报销单。"), think_then_answer("再看", "好的。")]
    picture = Image.new("RGBA", (4000, 1000), (255, 0, 0, 128))
    with qwen["start"]() as client:
        assert client.get("/api/health").json()["image_input"] is True
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "这张单据怎么报？", "images": [data_uri(picture)]})
        assert '"type": "done"' in response.text, response.text
        content = qwen["requests"][0]["messages"][-1]["content"]
        assert content[0] == {"type": "text", "text": "这张单据怎么报？"}
        url = content[1]["image_url"]["url"]
        assert content[1]["type"] == "image_url" and url.startswith("data:image/jpeg;base64,")
        sent = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        assert sent.format == "JPEG" and max(sent.size) == MAX_EDGE
        detail = client.get(path).json()
        user = detail["transcript"][0]
        assert user["text"] == "这张单据怎么报？" and len(user["images"]) == 1
        assert detail["title"] == "这张单据怎么报？"
        image = client.get(f"{path}/images/{user['images'][0]}")
        assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
        assert client.get(f"{path}/images/img-missing").status_code == 404
        # 后续追问时，前面的图片仍在上下文里（不超过 5 张）。
        client.post(path + "/turn", json={"prompt": "金额是多少？"})
        first_user = next(m for m in qwen["requests"][1]["messages"] if m["role"] == "user")
        assert first_user["content"][1]["type"] == "image_url"
        login(client, "bob")
        assert client.get(f"{path}/images/{user['images'][0]}").status_code == 404


def test_image_only_question_and_limits(qwen):
    qwen["replies"].append(think_then_answer("看图", "图里是红色。"))
    small = data_uri(Image.new("RGB", (64, 64), "red"), "JPEG")
    with qwen["start"]() as client:
        path = new_conversation(client)
        assert client.post(path + "/turn", json={"prompt": "看", "images": [small] * 6}).status_code == 422
        assert client.post(path + "/turn", json={"prompt": "看", "images": ["data:image/png;base64,bm90IGFuIGltYWdl"]}).status_code == 422
        assert client.post(path + "/turn", json={"prompt": "看", "images": ["data:text/plain;base64,aGk="]}).status_code == 422
        response = client.post(path + "/turn", json={"prompt": "", "images": [small]})
        assert '"type": "done"' in response.text, response.text
        assert client.get(path).json()["title"] == "图片提问"
        assert qwen["requests"][-1]["messages"][-1]["content"][0]["text"] == "请根据图片回答。"


def test_providers_without_image_input_reject_images(tmp_path):
    small = data_uri(Image.new("RGB", (8, 8), "red"))
    with TestClient(create_app(Settings(data_dir=tmp_path, api_key="test-key"))) as client:
        assert client.get("/api/health").json()["image_input"] is False
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "看图", "images": [small]})
        assert response.status_code == 422 and "不支持图片" in response.json()["detail"]


def test_prepare_images_flattens_transparency_and_strips_to_jpeg():
    [image] = prepare_images([data_uri(Image.new("RGBA", (100, 50), (0, 0, 0, 0)))])
    decoded = Image.open(io.BytesIO(image.data))
    assert image.media_type == "image/jpeg" and decoded.mode == "RGB" and decoded.size == (100, 50)
    assert decoded.getpixel((10, 10))[0] > 240  # 透明背景铺成白色
    with pytest.raises(HTTPException):
        prepare_images(["data:image/png;base64,***"])


def test_only_latest_images_stay_in_context():
    def turn(label, count):
        images = [BinaryContent(b"x", media_type="image/jpeg", identifier=f"{label}{i}") for i in range(count)]
        return [ModelRequest(parts=[UserPromptPart([label, *images])]), ModelResponse(parts=[TextPart("好")])]

    messages = turn("a", 3) + turn("b", 3) + turn("c", 1)
    view = limit_images(messages)
    kept = [item.identifier for message in view if isinstance(message, ModelRequest)
            for item in message.parts[0].content if isinstance(item, BinaryContent)]
    assert kept == ["a2", "b0", "b1", "b2", "c0"]
    assert view[0].parts[0].content[:3] == ["a", DROPPED_NOTE, DROPPED_NOTE]
    few = turn("a", 2)
    assert all(new is old for new, old in zip(limit_images(few), few))
    # 图片按固定 token 计入预算，不按 base64 长度。
    assert 3000 < estimate(turn("d", 1)[:1]) < 5000


def test_compacted_turn_keeps_thinking_of_kept_steps():
    content = {"documents": {"doc": "差旅办法"}, "experiences": [], "items": [
        {"id": "doc", "node_id": "n:1", "pages": [3], "citation": "/api/documents/doc#page=3", "content": "正文"}]}
    turn = [
        ModelRequest(parts=[UserPromptPart("住宿？")]),
        ModelResponse(parts=[ThinkingPart("先查", id="reasoning"), ToolCallPart("search_documents", {"queries": ["住宿"]}, "c1")]),
        ModelRequest(parts=[ToolReturnPart("search_documents", content, "c1")]),
        ModelResponse(parts=[ThinkingPart("可以答了", id="reasoning"), TextPart("见[差旅办法，第 3 页](/api/documents/doc#page=3)")]),
    ]
    compacted = compact_turn(turn)
    assert [type(part).__name__ for part in compacted[1].parts] == ["ThinkingPart", "ToolCallPart"]
    assert [type(part).__name__ for part in compacted[3].parts] == ["ThinkingPart", "TextPart"]


def test_saved_history_round_trips_images_and_thinking():
    from backend.chat import saved_history

    messages = [ModelRequest(parts=[UserPromptPart(["看", BinaryContent(b"\xff", media_type="image/jpeg", identifier="img-1")])]),
                ModelResponse(parts=[ThinkingPart("想", id="reasoning"), TextPart("好")])]
    restored = ModelMessagesTypeAdapter.validate_python(saved_history(messages, keep_thinking=True))
    assert restored[0].parts[0].content[1].identifier == "img-1"
    assert isinstance(restored[1].parts[0], ThinkingPart)
    stripped = ModelMessagesTypeAdapter.validate_python(saved_history(messages, keep_thinking=False))
    assert [type(part) for part in stripped[1].parts] == [TextPart]


def test_read_timeout_covers_long_queue_and_prefill():
    assert VLLM_TIMEOUT.read >= 300 and VLLM_TIMEOUT.connect <= 10
