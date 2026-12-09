import asyncio
import json

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from sqlalchemy import select

import backend.app
from backend.agent import create_agent, prompt_version
from backend.app import create_app
from backend.config import Settings
from backend.db import Conversation, Database, User
from backend.indexing import INDEX_VERSION
from tests.test_app import login, sse


@pytest.fixture(autouse=True)
def no_knowledge(monkeypatch):
    """反馈不涉及检索：用空知识库启动，不加载本地模型。"""
    async def nothing(*args, **kwargs):
        return None

    async def create(cls, db, settings):
        return cls(db, embeddings=None)

    knowledge = backend.app.KnowledgeBase
    monkeypatch.setattr(knowledge, "create", classmethod(create))
    for name in ("check_index", "seed", "backfill_experiences"):
        monkeypatch.setattr(knowledge, name, nothing)


TRANSCRIPT = [
    {"role": "user", "text": "第一问"},
    {"role": "assistant", "text": "第一答", "tools": [], "sources": []},
    {"role": "user", "text": "住宿标准是多少？"},
    {"role": "assistant", "text": "每晚 450 元。", "model": "deepseek-flash", "prompt_version": "abcd1234",
     "index_version": "v-test",
     "tools": [{"id": "s1", "name": "search_documents", "status": "done", "input": {"queries": ["住宿"]}}],
     "sources": [{"id": "d1", "kind": "document", "title": "差旅办法", "page": 3, "nodes": []}]},
]


async def add_conversation(settings, username):
    db = Database(settings)
    await db.initialize()
    async with db.sessions.begin() as session:
        user = await session.scalar(select(User).where(User.username == username))
        row = Conversation(user_id=user.id, model="deepseek-flash", transcript=TRANSCRIPT)
        session.add(row)
    await db.engine.dispose()
    return row.id


def test_rate_change_withdraw_and_admin_review(tmp_path):
    settings = Settings(data_dir=tmp_path)
    conversation_id = asyncio.run(add_conversation(settings, "alice"))
    with TestClient(create_app(settings)) as client:
        login(client, "alice")
        path = f"/api/conversations/{conversation_id}"
        assert client.get(path).json()["feedback"] == {}
        # 只能给有内容的回答反馈。
        assert client.put(path + "/feedback/2", json={"rating": "up"}).status_code == 404
        assert client.put(path + "/feedback/9", json={"rating": "up"}).status_code == 404
        assert client.put(path + "/feedback/3", json={"rating": "down", "reasons": ["bad"]}).status_code == 422

        saved = client.put(path + "/feedback/3", json={
            "rating": "down", "reasons": ["wrong_fact", "missed"], "comment": " 应为 500 元 ",
        }).json()
        assert saved == {"rating": "down", "reasons": ["wrong_fact", "missed"], "comment": "应为 500 元"}
        assert client.get(path).json()["feedback"] == {"3": saved}
        # 改成点赞：原因和说明清空。
        assert client.put(path + "/feedback/3", json={"rating": "up", "reasons": ["other"]}).json() == {
            "rating": "up", "reasons": [], "comment": ""}
        # 未处理的撤销直接删除。
        assert client.delete(path + "/feedback/3").status_code == 200
        assert client.get(path).json()["feedback"] == {}

        client.put(path + "/feedback/3", json={"rating": "down", "reasons": ["missed"], "comment": "=库里有"})
        client.put(path + "/feedback/1", json={"rating": "up"})
        # 员工不能看后台，也不能给别人的会话反馈。
        assert client.get("/api/admin/feedback").status_code == 403
        login(client, "bob")
        assert client.put(path + "/feedback/3", json={"rating": "up"}).status_code == 404

        login(client, "admin")
        listing = client.get("/api/admin/feedback").json()
        assert listing["total"] == 2 and listing["stats"] == {"up": 1, "down": 1, "pending": 2}
        assert listing["models"] == ["", "deepseek-flash"]
        assert listing["items"][0]["user_name"] == "员工小林"
        assert client.get("/api/admin/feedback?reason=missed").json()["total"] == 1
        assert client.get("/api/admin/feedback?rating=up").json()["total"] == 1
        assert client.get("/api/admin/feedback?q=库里有").json()["total"] == 1
        assert client.get("/api/admin/feedback?prompt_version=abcd1234").json()["total"] == 1
        assert client.get("/api/admin/feedback?start=2000-01-01T00:00:00Z&end=2001-01-01T00:00:00Z").json()["total"] == 0

        down = client.get("/api/admin/feedback?rating=down").json()["items"][0]
        item = client.get(f"/api/admin/feedback/{down['id']}").json()
        # 快照：本轮问题、之前的问答、引用、检索步骤和生成时的版本。
        assert item["question"] == "住宿标准是多少？"
        assert item["context"] == [{"role": "user", "text": "第一问"}, {"role": "assistant", "text": "第一答"}]
        assert item["sources"][0]["page"] == 3 and item["tools"][0]["input"] == {"queries": ["住宿"]}
        assert (item["model"], item["prompt_version"], item["index_version"]) == ("deepseek-flash", "abcd1234", "v-test")

        handled = client.patch(f"/api/admin/feedback/{down['id']}", json={"status": "done", "admin_note": "已补规则"}).json()
        assert handled["status"] == "done" and handled["admin_note"] == "已补规则"

        csv = client.get("/api/admin/feedback/export?rating=down")
        assert csv.headers["content-type"].startswith("text/csv")
        text = csv.content.decode("utf-8")
        assert text.startswith("﻿时间,") and "库里有但说没找到" in text and "差旅办法 第3页" in text
        # 以 = 等开头的内容加单引号，Excel 不会当公式执行。
        assert ",'=库里有," in text
        lines = client.get("/api/admin/feedback/export?format=jsonl").text.splitlines()
        assert len(lines) == 2 and json.loads(lines[0])["question"]

        # 已处理的反馈撤销后只对员工隐藏，后台保留并标记。
        login(client, "alice")
        client.delete(path + "/feedback/3")
        assert client.get(path).json()["feedback"] == {"1": {"rating": "up", "reasons": [], "comment": ""}}
        login(client, "admin")
        kept = client.get(f"/api/admin/feedback/{down['id']}").json()
        assert kept["withdrawn"] and kept["status"] == "done"
        assert client.get("/api/admin/feedback").json()["stats"] == {"up": 1, "down": 0, "pending": 1}
        # 撤销后重新点踩：沿用原记录，回到待处理，备注保留。
        login(client, "alice")
        client.put(path + "/feedback/3", json={"rating": "down"})
        login(client, "admin")
        assert client.get("/api/admin/feedback").json()["total"] == 2
        again = client.get(f"/api/admin/feedback/{down['id']}").json()
        assert not again["withdrawn"] and again["status"] == "new" and again["admin_note"] == "已补规则"
        # 已处理后员工改了原因：回到待处理；原样重复提交不改状态。
        client.patch(f"/api/admin/feedback/{down['id']}", json={"status": "done", "admin_note": "已补规则"})
        login(client, "alice")
        client.put(path + "/feedback/3", json={"rating": "down"})
        login(client, "admin")
        assert client.get(f"/api/admin/feedback/{down['id']}").json()["status"] == "done"
        login(client, "alice")
        client.put(path + "/feedback/3", json={"rating": "down", "reasons": ["incomplete"]})
        login(client, "admin")
        assert client.get(f"/api/admin/feedback/{down['id']}").json()["status"] == "new"


def test_answer_records_model_and_prompt_version(tmp_path):
    def factory(settings, user_id, db):
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(
                lambda request: sse({"role": "assistant", "content": "直接回答"})))))
        return create_agent(settings, user_id, db, model=model)

    settings = Settings(data_dir=tmp_path, api_key="test-key")
    with TestClient(create_app(settings, agent_factory=factory)) as client:
        login(client, "alice")
        path = f"/api/conversations/{client.post('/api/conversations').json()['id']}"
        assert '"type": "done"' in client.post(path + "/turn", json={"prompt": "你好"}).text
        answer = client.get(path).json()["transcript"][-1]
    assert answer["model"] == settings.conversation_model
    assert answer["prompt_version"] == prompt_version(settings) and len(answer["prompt_version"]) == 8
    assert answer["index_version"] == INDEX_VERSION
