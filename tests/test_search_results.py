import json
from io import BytesIO
from unittest.mock import AsyncMock

import httpx2
from fastapi.testclient import TestClient
from PIL import Image
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend.agent import cards_in_history, create_agent
from backend.app import create_app
from backend.config import Settings
from backend.knowledge.search import Search, compact, shared_paths
from tests.pdf_helpers import make_pdf
from tests.test_app import login, sse, tool
from tests.test_ocr import fake_recognizer


def upload(client, name, raw):
    response = client.post("/api/documents", files={"file": (name, raw)})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_agent_batch_budget_shares_slots_between_queries():
    def hits(query):
        return [{"id": query, "title": query, "node_id": f"{query}:{rank}", "pages": [1],
                 "citation": f"/api/documents/{query}#page=1",
                 "source": {"chapter": "", "article": ""}, "article_id": None,
                 "kind": "paragraph", "excerpt_complete": True, "boundary_status": "confirmed",
                 "warnings": [], "also_in": [], "content": f"{query}第{rank}段"}
                for rank in range(6)]

    kb = Search()
    kb.search = AsyncMock(side_effect=lambda query, *_: hits(query))
    kb.search_experiences = AsyncMock(return_value=[])
    kb.search_forms = AsyncMock(return_value=[])
    kb.rule_cards = AsyncMock(return_value=[])
    single = await kb.search_bundle(["住宿"])
    assert len(single["items"]) == 6
    queries = ["住宿", "订票", "补助", "审批"]
    batch = await kb.search_bundle(queries)
    assert len(batch["items"]) == 20
    assert [item["id"] for item in batch["items"][:4]] == queries
    assert [result["returned"] for result in batch["query_results"]] == [5, 5, 5, 5]


def test_same_content_in_two_files_is_one_hit_and_rule_cards_are_sent_once(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        kb = client.app.state.db.knowledge
        shared = "第一条 会议室借用须提前三个工作日登记。"
        one = upload(client, "甲办法.pdf", make_pdf([f"甲办法\n{shared}\n本办法自发布之日起施行。"]))
        two = upload(client, "乙手册.pdf", make_pdf([f"乙手册\n{shared}\n第二条 钥匙用后归还前台。"]))

        hits = client.portal.call(kb.search, "会议室借用提前几天登记")
        same = [h for h in hits if "提前三个工作日" in h["content"]]
        assert len(same) == 1 and {same[0]["id"], same[0]["also_in"][0]["id"]} == {one, two}
        other = same[0]["also_in"][0]
        assert other["citation"] == f"/api/documents/{other['id']}#page=1" and other["node_id"]
        # 重复内容并入 also_in，不在命中里重复出现。
        assert len({h["node_id"] for h in hits}) == len(hits)

        sent = set()
        first = client.portal.call(kb.search_bundle, ["会议室借用提前几天登记"], None, None, sent)
        item = next(i for i in first["items"] if "提前三个工作日" in i["content"])
        assert item["also_in"] and first["documents"][one] == "甲办法" and first["documents"][two] == "乙手册"
        # 交给模型的条目不带模型用不到的 ID 和重复的来源字段，默认状态不输出。
        assert not {"chunk_id", "matched_chunk_ids", "unit_id", "source", "title", "page",
                    "boundary_status", "matched_queries"} & set(item)
        assert "path" not in item and item["content"].startswith("第一条")
        assert item["citation"].endswith("#page=1")
        assert {c["id"] for c in first["rule_cards"]} == {i["id"] for i in first["items"]} == sent
        assert "rule_cards_sent_before" not in first
        # 同一段对话再次命中这些文件时不再重发规则卡，只说明前文已提供。
        again = client.portal.call(kb.search_bundle, ["会议室钥匙归还", "借用登记"], None, None, sent)
        assert again["rule_cards"] == [] and again["rule_cards_sent_before"]
        assert all("matched_queries" in i for i in again["items"])
        # 不传已发送集合时（如独立调用）每次都附带。
        assert client.portal.call(kb.search_bundle, ["借用登记"])["rule_cards"]


def test_scan_warning_only_follows_content_from_scanned_pages(tmp_path, monkeypatch):
    fake_recognizer(monkeypatch)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        kb = client.app.state.db.knowledge
        # 两页扫描页之后接一页文字页；文字页以新的编号项开头，是独立的阅读单元。
        output = BytesIO()
        canvas = Canvas(output, pagesize=(600, 800))
        for _ in range(2):
            canvas.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 0, 0, 600, 800)
            canvas.showPage()
        canvas.setFont("Helvetica", 12)
        canvas.drawString(60, 700, "3.Native text page stays selectable and is never sent to OCR.")
        canvas.save()
        document = upload(client, "混合.pdf", output.getvalue())
        native = next(h for h in client.portal.call(kb.search, "Native text selectable", document)
                      if "Native text" in h["content"])
        assert native["pages"] == [3] and native["warnings"] == []
        scanned = next(h for h in client.portal.call(kb.search, "完整材料", document)
                       if "完整材料" in h["content"])
        assert any("扫描" in w for w in scanned["warnings"])
        read = client.portal.call(kb.read, native["node_id"])
        assert read["items"][0]["warnings"] == []
        assert any("扫描" in w for w in client.portal.call(kb.read, scanned["node_id"])["items"][0]["warnings"])


def test_history_scan_finds_documents_whose_rule_cards_were_sent():
    history = [ModelRequest(parts=[
        ToolReturnPart(tool_name="search_documents", tool_call_id="a",
                       content={"items": [], "rule_cards": [{"id": "doc-1", "rules": []}]}),
        ToolReturnPart(tool_name="read_document_content", tool_call_id="b",
                       content={"items": [], "rule_cards": [{"id": "ignored"}]}),
        ToolReturnPart(tool_name="search_documents", tool_call_id="c", content="参数错误"),
    ])]
    assert cards_in_history(history) == {"doc-1"}


def test_two_malformed_calls_recover_and_narration_moves_into_process(tmp_path):
    requests, clients = [], []

    def call(arguments, content=None):
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0, "id": f"search{len(requests)}", "type": "function",
            "function": {"name": "search_documents", "arguments": arguments}}]}
        return sse(delta | ({"content": content} if content else {}), "tool_calls")

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) <= 2:
            # 实际出现过的错误：字符串没有加引号。同一轮内连续两次也应能纠正。
            return call('{"queries": [差旅补助标准]}')
        if len(requests) == 3:
            return call(json.dumps({"queries": ["差旅补助标准"]}), "我先查一下相关制度。")
        if len(requests) == 4:
            # 每轮开头用原话的检索已附带规则卡，之后命中同样的文件不再重发。
            opening = json.loads(requests[0]["messages"][-1]["content"])
            assert opening["rule_cards"] and "rule_cards_sent_before" not in opening
            first = json.loads(requests[3]["messages"][-1]["content"])
            assert first["rule_cards"] == [] and first["rule_cards_sent_before"]
            return tool("search_documents", {"queries": ["住宿限额"]}, "search-again")
        second = json.loads(requests[4]["messages"][-1]["content"])
        assert second["rule_cards"] == [] and second["rule_cards_sent_before"]
        return sse({"role": "assistant", "content": "模拟标准为450元。"})

    def factory(settings, user_id, db):
        transport = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        clients.append(transport)
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(api_key="test", http_client=transport))
        return create_agent(settings, user_id, db, model=model)

    with TestClient(create_app(Settings(data_dir=tmp_path, api_key="test", opening_search=True), agent_factory=factory)) as client:
        login(client, "alice")
        conversation = client.post("/api/conversations").json()
        path = f"/api/conversations/{conversation['id']}"
        response = client.post(path + "/turn", json={"prompt": "差旅补助多少"})
        assert '"type": "done"' in response.text, response.text
        saved = client.get(path).json()
        assert saved["status"] == "idle" and len(requests) == 5
        # 调用工具前的说明挂在那一步工具上，正文只留最后的回答，流里也不再补空行。
        message = saved["transcript"][-1]
        assert message["text"] == "模拟标准为450元。"
        assert [t["note"] for t in message["tools"] if "note" in t] == ["我先查一下相关制度。"]
        assert '"text": "模拟标准为450元。"' in response.text
        assert '"note": "我先查一下相关制度。"' in response.text
        # 模型一开始调用工具就通知前端把说明移出正文，早于工具步骤事件。
        moved = response.text.index('{"type": "note", "text": "我先查一下相关制度。"}')
        assert moved < response.text.index('"note": "我先查一下相关制度。"')
        assert saved["transcript"][-1]["sources"]
        for transport in clients:
            client.portal.call(transport.aclose)


async def test_duplicates_across_queries_keep_their_slots():
    def hits(query):
        # 两个查询的前两名内容相同；去重后不再用后面的候选补足。
        return [{"id": query, "title": query, "node_id": f"{query}:{rank}", "pages": [1],
                 "citation": f"/api/documents/{query}#page=1",
                 "source": {"chapter": "", "article": ""}, "article_id": None,
                 "kind": "paragraph", "excerpt_complete": True, "boundary_status": "confirmed",
                 "warnings": [], "also_in": [],
                 "content": f"共同第{rank}段" if rank < 2 else f"{query}第{rank}段"}
                for rank in range(6)]

    kb = Search()
    kb.search = AsyncMock(side_effect=lambda query, *_: hits(query))
    kb.search_experiences = AsyncMock(return_value=[])
    kb.search_forms = AsyncMock(return_value=[])
    kb.rule_cards = AsyncMock(return_value=[])
    batch = await kb.search_bundle(["住宿", "订票"])
    assert [item["node_id"] for item in batch["items"]] == [
        "住宿:0", "住宿:1", "住宿:2", "订票:2", "住宿:3", "订票:3", "住宿:4", "订票:4"]


def path_hit(chapter, article, content, kind="paragraph"):
    return {"id": "doc", "node_id": "a1b2c3d4:1", "pages": [1], "citation": "/api/documents/doc#page=1",
            "source": {"chapter": chapter, "article": article}, "content": content,
            "article_id": None, "kind": kind, "excerpt_complete": True,
            "boundary_status": "confirmed", "warnings": [], "also_in": []}


def test_shared_upper_paths_are_listed_once_and_repeated_last_level_is_dropped():
    travel = "第一篇经费支出管理 / 一、购买商品及服务的支出 / （一）差旅费"
    hits = [path_hit(travel, "", "12.市内交通费每人每天80元"),
            path_hit(travel, "5.报销要素", "表格：证明材料"),
            path_hit("第一篇经费支出管理 / 一、购买商品及服务的支出 / （三）业务接待费", "", "扣除伙食补助"),
            path_hit("第四章出差补助费", "第二十二条", "第二十二条 出差补助费为伙食补助费和市内交通费。"),
            path_hit("第四章出差补助费", "", "另一段"),
            path_hit("附件 1", "", "表格：标准表\n所属：附件 1\n列：类别", kind="table"),
            path_hit("第五章其他规定", "（三）", "三个月内报销")]
    shared, paths = shared_paths(hits)
    assert paths == {"p1": "p2 / （一）差旅费", "p2": "第一篇经费支出管理 / 一、购买商品及服务的支出"}
    items = [compact(hit, False, shared) for hit in hits]
    # 末级“第二十二条”与正文开头相同而省略，只有编号的“（三）”不算；短路径不编号；整表正文已写所属时不再带路径。
    assert [i.get("path") for i in items] == [
        "p1", "p1 / 5.报销要素", "p2 / （三）业务接待费", "第四章出差补助费", "第四章出差补助费", None,
        "第五章其他规定 / （三）"]


def test_lead_in_hit_carries_following_text_within_its_parent(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        kb = client.app.state.db.knowledge
        upload(client, "审批通知.pdf", make_pdf([(
            "关于调整报销审批的通知\n各部门：为优化报销流程，对经费支出审批权限进行调整。具体如下：\n"
            "一、调整金额\n1. 一次性支出不超过1万元的，由部门负责人审批。\n"
            "2. 超过1万元的，由分管领导审批。")]))
        hits = client.portal.call(kb.search, "经费支出审批权限调整")
        lead = next(h for h in hits if "具体如下" in h["content"])
        assert lead["content"].index("【后文】") < lead["content"].index("由部门负责人审批")
        assert "一、调整金额" in lead["content"] and "由分管领导审批" in lead["content"]
        # 后文已完整包含的命中不再单列。
        assert all(h is lead or "由分管领导审批" not in h["content"] for h in hits)
        item = client.portal.call(kb.search_bundle, ["经费支出审批权限调整"])["items"][0]
        assert item.get("followed") is True
