"""填表模板：按页标记、模板页片段不参与检索、检索入口、看原页给图、模型识别栏目草稿。"""

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import BinaryContent, ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from backend.app import create_app
from backend.config import Settings
from backend.reindex import rebuild
from tests import test_qwen4
from tests.test_app import delete_selection, login
from tests.test_qwen4 import new_conversation, think_then_answer
from tests.test_read_page import two_page_pdf

FORM = {"first_page": 2, "last_page": 2, "name": "住宿限额申请表", "attachment": " 附件2 ",
        "fields": ["地区", " 限额 ", ""]}


def setup(client):
    login(client)
    document = client.post("/api/documents", files={"file": ("住宿办法.pdf", two_page_pdf())}).json()
    return document["id"], f"/api/documents/{document['id']}"


def preview(client, path):
    return client.get(path + "/chunk-preview").json()


def on_page(chunks, page):
    return [c for c in chunks if c["pages"] == [page]]


def search(client, document_id, query):
    return client.portal.call(client.app.state.db.knowledge.search_bundle, [query], document_id)


def test_template_pages_leave_search_and_become_an_entry(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        document_id, path = setup(client)
        assert on_page(preview(client, path)["chunks"], 2) and "forms" not in search(client, document_id, "甲市")
        saved = client.post(path + "/form-templates", json=FORM)
        assert saved.status_code == 201, saved.text
        template = saved.json()
        assert template["attachment"] == "附件2" and template["fields"] == ["地区", "限额"]
        assert template["updated_by"] == "制度管理员"
        # 模板页的片段不参与检索，预览里标明属于模板页；第 1 页不受影响。
        data = preview(client, path)
        assert all(c["excluded"] and c["form_template"] for c in on_page(data["chunks"], 2))
        assert not any(c["excluded"] or c["form_template"] for c in on_page(data["chunks"], 1))
        assert [t["name"] for t in data["form_templates"]] == ["住宿限额申请表"]
        result = search(client, document_id, "住宿限额申请表 要填什么")
        assert all(2 not in item["pages"] for item in result["items"])
        form, = result["forms"]
        assert form == {"id": document_id, "form_id": template["id"], "title": "住宿办法",
                        "name": "住宿限额申请表", "attachment": "附件2", "fields": ["地区", "限额"],
                        "pages": [2], "citation": f"/api/documents/{document_id}#page=2"}
        # 看原页：模板页给图片。
        info, images = client.portal.call(client.app.state.db.knowledge.read_pages, document_id, [2], False, 5)
        assert info["pages"][0]["reason"] == "填表模板" and len(images) == 1
        # 重建索引后模板页的片段仍不参与检索。
        client.portal.call(rebuild, client.app.state.db, settings)
        assert all(c["excluded"] for c in on_page(preview(client, path)["chunks"], 2))
        # 修改、撤销都有记录；撤销后片段恢复参与检索。
        changed = client.put(f"/api/form-templates/{template['id']}", json={**FORM, "name": "住宿申请表"})
        assert changed.json()["name"] == "住宿申请表"
        assert client.get("/api/form-templates").json()[0]["document_title"] == "住宿办法"
        assert client.delete(f"/api/form-templates/{template['id']}").status_code == 204
        assert not any(c["excluded"] for c in preview(client, path)["chunks"])
        events = client.get(path + "/form-template-events").json()
        assert [(e["action"], e["summary"]) for e in events] == [
            ("撤销模板", "住宿申请表（第 2 页）"), ("修改模板", "住宿申请表（第 2 页）"),
            ("标为填表模板", "住宿限额申请表（第 2 页）")]


def test_template_checks_and_marks_stay(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        _, path = setup(client)
        first = on_page(preview(client, path)["chunks"], 1)[0]
        client.put(f"{path}/chunks/{first['ordinal']}/mark", json={"excluded": True, "problem": False})
        template = client.post(path + "/form-templates", json=FORM).json()
        assert client.post(path + "/form-templates", json={**FORM, "first_page": 1}).status_code == 409
        assert client.post(path + "/form-templates", json={**FORM, "first_page": 3, "last_page": 3}).status_code == 422
        assert client.post(path + "/form-templates", json={**FORM, "first_page": 2, "last_page": 1}).status_code == 422
        assert client.post("/api/documents/missing/form-templates", json=FORM).status_code == 404
        # 撤销模板不影响片段标记设为不参与的片段。
        client.delete(f"/api/form-templates/{template['id']}")
        chunks = preview(client, path)["chunks"]
        assert next(c for c in chunks if c["ordinal"] == first["ordinal"])["excluded"]
        # 员工不能标记；删除文件时模板一并删除。
        login(client, "alice")
        assert client.post(path + "/form-templates", json=FORM).status_code == 403
        assert client.get("/api/form-templates").status_code == 403
        login(client)
        client.post(path + "/form-templates", json=FORM)
        assert delete_selection(client, [path.rsplit("/", 1)[1]]).status_code == 200
        assert client.get("/api/form-templates").json() == []


def test_recognize_drafts_fields_from_page_images(tmp_path, monkeypatch):
    seen = {}

    def reply(messages, info):
        seen["images"] = [item for item in messages[-1].parts[-1].content if isinstance(item, BinaryContent)]
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "name": " 住宿限额申请表 ", "attachment": "附件2", "fields": ["地区", " ", "限额"]})])

    monkeypatch.setattr("backend.forms.create_model", lambda settings: FunctionModel(reply))
    settings = Settings(data_dir=tmp_path, provider="vllm", model="qwen", api_key="key")
    with TestClient(create_app(settings)) as client:
        _, path = setup(client)
        draft = client.post(path + "/form-templates/recognize", json={"first_page": 1, "last_page": 2})
        assert draft.json() == {"name": "住宿限额申请表", "attachment": "附件2", "fields": ["地区", "限额"]}
        assert len(seen["images"]) == 2
        assert client.post(path + "/form-templates/recognize",
                           json={"first_page": 1, "last_page": 6}).status_code == 422


@pytest.mark.parametrize("provider", ["deepseek"])
def test_recognize_needs_image_input(tmp_path, provider):
    with TestClient(create_app(Settings(data_dir=tmp_path, provider=provider, api_key="key"))) as client:
        _, path = setup(client)
        response = client.post(path + "/form-templates/recognize", json={"first_page": 2, "last_page": 2})
        assert response.status_code == 422 and "手动填写" in response.json()["detail"]


qwen = test_qwen4.qwen  # 接到模拟 vLLM 的应用


def test_chat_lists_form_pages_as_sources(qwen):
    qwen["replies"].append(think_then_answer("有模板", "要填住宿限额申请表。"))
    with qwen["start"](opening_search=True) as client:
        document_id, path = setup(client)
        client.post(path + "/form-templates", json=FORM)
        conversation = new_conversation(client)
        response = client.post(conversation + "/turn", json={"prompt": "住宿限额申请表怎么填"})
        assert '"type": "done"' in response.text, response.text
        assert "住宿限额申请表" in qwen["requests"][0]["messages"][-1]["content"]
        sources = client.get(conversation).json()["transcript"][-1]["sources"]
        assert {"id": document_id, "page": 2} in [{"id": s["id"], "page": s["page"]} for s in sources]
