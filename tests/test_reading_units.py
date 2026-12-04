from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Table, TableStyle
from sqlalchemy import select

from backend.app import create_app
from backend.config import Settings
from backend.db import Chunk, Document, DocumentIndex
from backend.embeddings import LocalEmbeddings
from backend.indexing import prepare_document
from backend.indexing.structure import build_structure
from backend.knowledge import KnowledgeBase
from backend.parsing.ocr import LocalOCR
from backend.parsing.sections import assemble_document
from backend.reindex import rebuild
from tests.pdf_helpers import make_pdf
from tests.test_app import login


def test_toc_appendix_does_not_become_body_heading():
    lines = ["附录一：住宿表................67", "第一篇经费支出管理", "一、差旅费", "1.如何报销？", "凭据报销。"]
    blocks = [{"id": f"p1:b{i}", "page": 1, "kind": "text", "text": line,
               "edge": False, "method": "native", "confidence": None, "boxes": [None]*len(line)}
              for i, line in enumerate(lines)]
    result = assemble_document([{"number": 1, "blocks": blocks}], "测试")
    assert result["removed_lines"][0]["text"] == lines[0]
    assert [s["kind"] for s in result["sections"]] == ["heading", "heading", "article"]
    assert result["sections"][-1]["content"] == "1.如何报销？\n\n凭据报销。"


def test_mixed_pages_keep_tables_and_question_across_footer(tmp_path, monkeypatch):
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    output = BytesIO()
    canvas = Canvas(output, pagesize=(600, 800))
    canvas.setFont("STSong-Light", 12)
    canvas.drawString(60, 730, "示例财务手册")
    canvas.drawString(60, 680, "16.无住宿发票如何处理？")
    canvas.drawString(60, 640, "（1）举办方承担伙食时仅发首尾两天。")
    canvas.drawCentredString(300, 25, "- 1 -")
    canvas.showPage()
    canvas.setFont("STSong-Light", 12)
    canvas.drawString(60, 720, "（2）不承担市内交通费用的，按自然天数发放。")
    canvas.drawString(60, 670, "17.其他情形如何处理？")
    canvas.drawString(60, 630, "请提供相关证明。")
    canvas.drawCentredString(300, 25, "- 2 -")
    canvas.showPage()
    canvas.setFont("STSong-Light", 12)
    canvas.drawString(60, 730, "附录一：差旅住宿费标准明细表")
    canvas.drawString(60, 700, "单位：元/人/天")
    table = Table([["City", "Class III"], ["Dalian", "420"], ["Shanghai", "500"]])
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black)]))
    table.wrapOn(canvas, 400, 400)
    table.drawOn(canvas, 60, 500)
    canvas.showPage()
    canvas.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 0, 0, 600, 800)
    canvas.save()
    calls = []

    def recognize(self, image):
        calls.append(1)
        return [{"text": "扫描页附注。", "confidence": .99, "polygon": [[100, 100], [900, 100],
                 [900, 180], [100, 180]], "words": []}]

    monkeypatch.setattr(LocalOCR, "recognize", recognize)
    monkeypatch.setattr(LocalOCR, "find_tables", lambda *args: [])
    _, snapshot = prepare_document(output.getvalue(), "mixed.pdf", LocalEmbeddings(Settings().model_cache_dir), LocalOCR(tmp_path))
    assert len(calls) == 1 and snapshot["meta"]["ocr_pages"] == [4]
    units = snapshot["units"]
    question = next(u for u in units if "16.无住宿" in u["content"])
    assert "不承担市内交通费用" in question["content"] and "17." not in question["content"]
    assert {s["page"] for s in question["spans"]} == {1, 2}
    assert all("- 1 -" not in c["content"] and "- 2 -" not in c["content"] for c in snapshot["chunks"])
    row = next(u for u in units if u["kind"] == "table_row" and "Dalian" in u["content"])
    assert "420" in row["content"] and "Shanghai" not in row["content"]
    table, = snapshot["tables"]
    assert row["table_ref"] == {"table": table["id"], "row": 2}
    assert table["columns"] == ["City", "Class III"]
    assert table["unit"] == "元/人/天"
    assert table["unit_sources"][0]["page"] == 3
    assert "附录一" in row["content"]
    assert table["rows"][0]["cells"][0]["bbox"] is not None
    # 单位说明已并入表格，不再单独成为检索片段；整表另有一个紧凑阅读单元。
    assert not any(c["content"].startswith("单位") for c in snapshot["chunks"])
    whole = next(u for u in units if u["kind"] == "table")
    assert "Dalian | 420" in whole["content"] and "Shanghai | 500" in whole["content"]
    # 正文只保存在阅读单元中；逐字坐标不入库。
    assert all("content" not in n for n in snapshot["nodes"])
    assert all(set(s) == {"start", "end", "page"} for u in units for s in u["spans"])
    assert all("boxes" not in block for page in snapshot["blocks"] for block in page)


def test_unknown_boundary_is_not_complete_and_raw_page_is_available(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        doc = client.post("/api/documents", files={"file": (
            "未完条款.pdf", make_pdf(["未完条款\n第一条 仅在下列条件下允许："]),
        )}).json()
        kb = client.app.state.db.knowledge
        located = client.portal.call(kb.locate, "第一条", doc["id"])
        target = located["items"][0]["node_id"]
        result = client.portal.call(kb.read, target)
        assert result["pagination_complete"] and not result["reading_complete"]
        assert result["boundary_status"] == "uncertain" and result["missing_or_uncertain_parts"]
        assert result["verification_hint"]["pages"] == [1]
        assert result["items"][0]["boundary_reasons"]
        assert "complete" not in result
        raw = client.portal.call(kb.read, target, "page", 1, None, 1)
        assert raw["pagination_complete"] and not raw["reading_complete"]
        assert "仅在下列条件" in "".join(i["content"] for i in raw["items"])
        with pytest.raises(ValueError, match="页码"):
            client.portal.call(kb.read, target, "page", 1, None, 2)


def test_reindex_rebuilds_from_stored_pdfs_and_rolls_back_on_failure(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "app")
    with TestClient(create_app(settings)) as client:
        login(client)
        db = client.app.state.db
        conversation = client.post("/api/conversations").json()

        async def state():
            async with db.sessions() as session:
                return (list((await session.execute(select(Document.id, Document.original).order_by(Document.id))).all()),
                        set(await session.scalars(select(Chunk.id))),
                        list(await session.scalars(select(DocumentIndex.generation).order_by(
                            DocumentIndex.document_id))))

        before = client.portal.call(state)
        original_store = KnowledgeBase.store_index
        calls = []

        def failing_store(*args):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("simulated write failure after delete")
            return original_store(*args)

        monkeypatch.setattr(KnowledgeBase, "store_index", staticmethod(failing_store))
        with pytest.raises(RuntimeError, match="after delete"):
            client.portal.call(rebuild, db, settings)
        assert client.portal.call(state) == before
        monkeypatch.setattr(KnowledgeBase, "store_index", staticmethod(original_store))
        client.portal.call(rebuild, db, settings)
        after = client.portal.call(state)
        # 原 PDF 与文档 ID 不变，片段与索引代次全部换新。
        assert before[0] == after[0] and not before[1].intersection(after[1]) and before[2] != after[2]
        assert client.get(f"/api/conversations/{conversation['id']}").json() == conversation


def test_reindex_command_clears_running_left_by_a_crash(tmp_path, monkeypatch):
    import asyncio
    import sys

    from backend import reindex
    from backend.db import Conversation

    settings = Settings(data_dir=tmp_path / "app")
    with TestClient(create_app(settings)) as client:
        login(client)
        conversation = client.post("/api/conversations").json()
        db = client.app.state.db

        async def crash():
            async with db.sessions.begin() as session:
                (await session.get(Conversation, conversation["id"])).status = "running"
        client.portal.call(crash)
    monkeypatch.setattr(sys, "argv", ["reindex", "--data-dir", str(settings.data_dir)])
    monkeypatch.setattr(reindex, "check_port", list)
    asyncio.run(reindex.main())
    with TestClient(create_app(settings)) as client:
        login(client)
        assert client.get(f"/api/conversations/{conversation['id']}").json()["status"] == "interrupted"
    monkeypatch.setattr(reindex, "check_port", lambda: ["端口被占用"])
    with pytest.raises(SystemExit, match="后端正在运行"):
        asyncio.run(reindex.main())


def page_blocks(number, lines):
    """lines: (文字, 种类, 是否页边, x1)；x1 为行右端，用于判断排满一行。"""
    return [{"id": f"p{number}:b{i}", "page": number, "kind": kind, "text": text, "edge": edge,
             "method": "ocr", "confidence": None, "boxes": [None] * len(text),
             "bbox": [100 if i else 80, 100 + 20 * i, right, 112 + 20 * i]}
            for i, (text, kind, edge, right) in enumerate(lines)]


def test_footnote_is_written_back_at_its_mark_and_bare_edge_number_is_page_number():
    first = page_blocks(1, [
        ("出差人员应当在职务级别对应的住宿费标准限额内4，凭据报销住宿费。", "text", False, 500),
        ("4 相关差旅住宿费标准详见", "footnote", True, 300),
        ("附录一。", "footnote", True, 200),
        ("8", "text", True, 300)])
    second = page_blocks(2, [("报销时提供发票。", "text", False, 500)])
    result = assemble_document([{"number": 1, "blocks": first}, {"number": 2, "blocks": second}], "")
    text = "".join(section["content"] for section in result["sections"])
    assert "限额内〔注4：相关差旅住宿费标准详见附录一。〕，凭据报销" in text
    assert "8" not in text
    assert {line["reason"] for line in result["removed_lines"]} == {"页边页码", "独立脚注，原页保留用于核验"}
    span = result["sections"][0]["source_spans"][0]
    assert len(span["boxes"]) == span["end"] - span["start"]


def test_wrapped_numbered_line_is_body_text_not_a_heading():
    blocks = page_blocks(1, [
        ("（一）院各部门负责人出差，出", "text", False, 500),
        ("差申请和报销均须经分管院领导审批。", "text", False, 420),
        ("（二）成立谈判小组", "text", False, 260),
        ("谈判小组由采购人代表组成。", "text", False, 420)])
    result = assemble_document([{"number": 1, "blocks": blocks}], "")
    contents = [s["content"] for s in result["sections"]]
    # 排满一行的“（一）……出”是折行，与下一行接成一段；短的“（二）成立谈判小组”仍是小标题。
    assert "（一）院各部门负责人出差，出差申请和报销均须经分管院领导审批。" in contents[0]
    assert [s["kind"] for s in result["sections"]][-2:] == ["heading", "text"]
    assert contents[-2] == "（二）成立谈判小组"


def test_numbered_question_is_a_heading_over_following_items():
    blocks = page_blocks(1, [
        ("三、工会经费支出", "text", False, 200),
        ("4.困难职工帮扶支出。", "text", False, 500),
        ("（二）工会经费支出如何报销？", "text", False, 300),
        ("1.在财务系统填报报销单。", "text", False, 500),
        ("（三）公务卡的使用范围是什么？", "text", False, 300),
        ("三公经费支出均须使用公务卡。", "text", False, 500)])
    sections = assemble_document([{"number": 1, "blocks": blocks}], "")["sections"]
    structure = build_structure(sections, [], "手册", "手册.pdf")
    nodes = {n["id"]: n for n in structure["nodes"]}
    item = next(n for n in structure["nodes"] if n["label"].startswith("1.在财务系统"))
    # 编号问句是小标题：其后的条目挂在它下面，而不是挂到上一条“4.”下。
    assert nodes[item["parent_id"]]["label"] == "（二）工会经费支出如何报销？"
    assert nodes[nodes[item["parent_id"]]["parent_id"]]["label"] == "三、工会经费支出"
    # 紧随其后的正文段落并入该小标题，不单独剩一个问句片段。
    units = [u["content"] for u in structure["units"]]
    assert "（三）公务卡的使用范围是什么？\n三公经费支出均须使用公务卡。" in units
