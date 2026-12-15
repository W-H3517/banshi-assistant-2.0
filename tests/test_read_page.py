"""看原页：文字页给文字、扫描页和表格页给当场渲染的图片；每轮图片合计不超过 5 张，页面图不存进历史。"""

import base64
import io
import json
from io import BytesIO

import pytest
from PIL import Image
from pydantic_ai.messages import BinaryContent, ModelRequest, ToolReturnPart, UserPromptPart
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Table, TableStyle

from backend.images import DROPPED_NOTE, MAX_EDGE, limit_images, turn_image_count
from tests import test_qwen4
from tests.test_app import login
from tests.test_qwen4 import data_uri, new_conversation, think_then_answer, think_then_call

qwen = test_qwen4.qwen  # 接到模拟 vLLM 的应用


def two_page_pdf():
    """第 1 页是普通文字，第 2 页是一张有框线的表格。"""
    if "STSong-Light" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    style = ParagraphStyle("body", fontName="STSong-Light", fontSize=12, leading=22)
    table = Table([["地区", "限额"], ["甲市", "500"], ["乙市", "400"]], style=TableStyle([
        ("GRID", (0, 0), (-1, -1), 1, colors.black), ("FONTNAME", (0, 0), (-1, -1), "STSong-Light")]))
    stream = BytesIO()
    SimpleDocTemplate(stream).build([
        Paragraph("第一条 出差住宿按地区限额报销。", style),
        Paragraph("第二条 超出限额部分自理。", style), PageBreak(), table])
    return stream.getvalue()


def upload(client):
    login(client)
    response = client.post("/api/documents", files={"file": ("住宿办法.pdf", two_page_pdf())})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def sent_images(body):
    return [item for message in body["messages"] if message["role"] == "user"
            and isinstance(message["content"], list) for item in message["content"]
            if item["type"] == "image_url"]


def test_text_page_gives_text_and_table_page_gives_rendered_image(qwen):
    with qwen["start"]() as client:
        document_id = upload(client)
        kb = client.app.state.db.knowledge
        info, images = client.portal.call(kb.read_pages, document_id, [1, 2], False, 5)
        text, table = info["pages"]
        assert text["mode"] == "text" and "超出限额部分自理" in text["content"]
        assert text["citation"] == f"/api/documents/{document_id}#page=1"
        assert table == {"page": 2, "citation": f"/api/documents/{document_id}#page=2",
                         "mode": "image", "reason": "含表格"}
        image, = images
        assert image.identifier == f"page-{document_id}-2" and image.media_type == "image/jpeg"
        picture = Image.open(io.BytesIO(image.data))
        assert picture.format == "JPEG" and max(picture.size) == MAX_EDGE
        # 文字页也可以要求看图；名额用完的图片页不渲染。
        info, images = client.portal.call(kb.read_pages, document_id, [1, 2], True, 1)
        assert [page["mode"] for page in info["pages"]] == ["image", "skipped"] and len(images) == 1
        with pytest.raises(ValueError, match="共 2 页"):
            client.portal.call(kb.read_pages, document_id, [3], False, 5)
        with pytest.raises(ValueError, match="1 到 3 页"):
            client.portal.call(kb.read_pages, document_id, [1, 2, 3, 4], False, 5)
        with pytest.raises(ValueError, match="文件不存在"):
            client.portal.call(kb.read_pages, "missing", [1], False, 5)


def test_agent_reads_page_image_within_turn_but_history_keeps_only_a_note(qwen):
    with qwen["start"]() as client:
        document_id = upload(client)
        qwen["replies"] += [
            think_then_call("看表格原页", "read_page", {"document_id": document_id, "pages": [2]}, "call_1"),
            think_then_answer("看到了", f"甲市限额 500 元，见[住宿办法，第 2 页](/api/documents/{document_id}#page=2)。"),
            think_then_answer("追问", "是的。"),
        ]
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "甲市住宿限额？"})
        assert '"type": "done"' in response.text, response.text
        first, second = qwen["requests"][:2]
        assert "read_page" in {tool["function"]["name"] for tool in first["tools"]}
        # 页面图随工具结果之后的用户消息发送，工具消息里只留说明。
        tool_message = next(m for m in second["messages"] if m["role"] == "tool")
        returned = json.loads(tool_message["content"])
        assert json.loads(returned[0])["images_left"] == 4 and returned[1].startswith("See file page-")
        image, = sent_images(second)
        assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")
        detail = client.get(path).json()
        step, = detail["transcript"][-1]["tools"]
        assert step["name"] == "read_page" and step["input"] == {"pages": [2]}
        assert step["result"] == {"title": "住宿办法", "pages": [2], "images": 1}
        assert {"id": document_id, "page": 2} in [
            {key: s[key] for key in ("id", "page")} for s in detail["transcript"][-1]["sources"]]
        # 保存的历史里没有页面图；下一轮请求也不再带它。
        conversation = client.portal.call(stored_history, client, path)
        assert "page-" + document_id not in json.dumps(conversation).replace("See file", "")
        assert "第 2 页的原页图片只在当轮发送" in json.dumps(conversation, ensure_ascii=False)
        client.post(path + "/turn", json={"prompt": "确定吗？"})
        assert sent_images(qwen["requests"][2]) == []


async def stored_history(client, path):
    from sqlalchemy import select

    from backend.db import Conversation
    async with client.app.state.db.sessions() as session:
        return await session.scalar(select(Conversation.history).where(
            Conversation.id == path.rsplit("/", 1)[1]))


def test_user_images_share_the_five_image_quota(qwen):
    small = data_uri(Image.new("RGB", (64, 64), "red"), "JPEG")
    with qwen["start"]() as client:
        document_id = upload(client)
        qwen["replies"] += [
            think_then_call("看两页", "read_page",
                            {"document_id": document_id, "pages": [1, 2], "image": True}, "call_1"),
            think_then_answer("好", "看完了。"),
        ]
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "对照一下", "images": [small] * 4})
        assert '"type": "done"' in response.text, response.text
        tool_message = next(m for m in qwen["requests"][1]["messages"] if m["role"] == "tool")
        info = json.loads(json.loads(tool_message["content"])[0])
        assert [page["mode"] for page in info["pages"]] == ["image", "skipped"]
        assert info["images_left"] == 0
        assert len(sent_images(qwen["requests"][1])) == 5


def jpeg(identifier):
    return BinaryContent(b"\xff\xd8", media_type="image/jpeg", identifier=identifier)


def test_turn_count_and_limit_include_page_images():
    old_turn = ModelRequest(parts=[UserPromptPart(["旧图", jpeg("img-old1"), jpeg("img-old2")])])
    turn = ModelRequest(parts=[UserPromptPart(["新图", jpeg("img-new")])])
    pages = ModelRequest(parts=[ToolReturnPart("read_page", [{"pages": []}, *(jpeg(f"page-d-{n}") for n in (1, 2, 3))],
                                               tool_call_id="call_1")])
    messages = [old_turn, turn, pages]
    assert turn_image_count(messages) == 4
    limited = limit_images(messages)
    # 当轮 4 张（用户 1 + 页面 3）都留着，早前轮次的用户图片只留 1 张。
    assert limited[0].parts[0].content == ["旧图", DROPPED_NOTE, jpeg("img-old2")]
    assert limited[1:] == messages[1:]


def test_saved_history_strips_page_images_only():
    from backend.chat import saved_history

    user = jpeg("img-user")
    messages = [ModelRequest(parts=[UserPromptPart(["问", user])]),
                ModelRequest(parts=[ToolReturnPart("read_page", [{"pages": []}, jpeg("page-doc-7")],
                                                   tool_call_id="call_1")])]
    saved = saved_history(messages, keep_thinking=True)
    assert saved[0]["parts"][0]["content"][1]["identifier"] == "img-user"
    assert saved[1]["parts"][0]["content"][1] == (
        "[第 7 页的原页图片只在当轮发送，未保存；需要时重新调用 read_page]")
    assert base64.b64encode(b"\xff\xd8").decode() not in json.dumps(saved[1])


def test_models_without_image_input_get_text_pages_only(tmp_path):
    import httpx2
    from fastapi.testclient import TestClient
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.deepseek import DeepSeekProvider

    from backend.agent import create_agent
    from backend.app import create_app
    from backend.config import Settings
    from tests.test_app import sse, tool

    state = {"requests": [], "document": None}

    def handler(request):
        body = json.loads(request.content)
        state["requests"].append(body)
        if len(state["requests"]) == 1:
            return tool("read_page", {"document_id": state["document"], "pages": [1, 2]}, "call_1")
        return sse({"role": "assistant", "content": "好的。"})

    def factory(settings, user_id, db):
        transport = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(api_key="test", http_client=transport))
        return create_agent(settings, user_id, db, model=model)

    with TestClient(create_app(Settings(data_dir=tmp_path, api_key="test", opening_search=False),
                               agent_factory=factory)) as client:
        state["document"] = upload(client)
        path = new_conversation(client)
        response = client.post(path + "/turn", json={"prompt": "看看原文"})
        assert '"type": "done"' in response.text, response.text
    tool_message = next(m for m in state["requests"][1]["messages"] if m["role"] == "tool")
    text, table = json.loads(tool_message["content"])[0]["pages"]
    assert text["mode"] == "text"
    assert table["mode"] == "skipped" and "不支持看图片" in table["note"]
    assert sent_images(state["requests"][1]) == []
