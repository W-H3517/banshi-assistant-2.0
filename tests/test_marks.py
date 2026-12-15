from fastapi.testclient import TestClient
from sqlalchemy import select, update

from backend.app import create_app
from backend.config import Settings
from backend.db import ChunkMark
from backend.reindex import rebuild
from tests.pdf_helpers import make_pdf
from tests.test_app import delete_selection, login

RAW = make_pdf([("片段标记测试办法\n第一条 出差住宿标准为每晚四百五十元。\n"
                 "第二条 市内交通费凭票据据实报销。\n第三条 培训期间伙食由主办方统一安排。")])


def setup(client):
    login(client)
    document = client.post("/api/documents", files={"file": ("片段标记测试办法.pdf", RAW)}).json()
    path = f"/api/documents/{document['id']}"
    chunks = client.get(path + "/chunk-preview").json()["chunks"]
    target = next(c for c in chunks if "四百五十元" in c["content"])
    return document["id"], path, target


def hit(client, document_id, query):
    hits = client.portal.call(client.app.state.db.knowledge.search, query, document_id)
    return any("四百五十元" in h["content"] for h in hits)


def mark(client, path, ordinal, **body):
    return client.put(f"{path}/chunks/{ordinal}/mark", json={"excluded": False, "problem": False, **body})


def test_exclude_flag_restore_permissions_and_history(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        document_id, path, target = setup(client)
        assert hit(client, document_id, "住宿标准")
        assert target["excluded"] is False and target["mark"] is None
        saved = mark(client, path, target["ordinal"], excluded=True, problem=True, note="  页眉混入  ").json()
        assert saved["excluded"] and saved["problem"] and saved["note"] == "页眉混入"
        assert saved["updated_by"] == "制度管理员"
        # 不参与检索：搜不到；管理员预览仍有该片段并带标记。
        assert not hit(client, document_id, "住宿标准")
        shown = next(c for c in client.get(path + "/chunk-preview").json()["chunks"]
                     if c["ordinal"] == target["ordinal"])
        assert shown["excluded"] and shown["mark"]["id"] == saved["id"]
        listed = client.get("/api/chunk-marks?status=problem").json()
        assert [m["id"] for m in listed] == [saved["id"]] and listed[0]["document_title"] == "片段标记测试办法"
        assert client.get("/api/chunk-marks?status=lost").json() == []
        history = client.get(f"/api/chunk-marks/{saved['id']}/events").json()
        assert {e["action"] for e in history} == {"设为不参与检索", "标记有问题", "修改说明"}
        # 普通员工：看不到不参与检索的片段，也不能标记或查看标记。
        login(client, "alice")
        employee = client.get(path + "/chunk-preview").json()["chunks"]
        assert target["ordinal"] not in [c["ordinal"] for c in employee]
        assert all("mark" not in c and "excluded" not in c for c in employee)
        assert mark(client, path, target["ordinal"]).status_code == 403
        assert client.get("/api/chunk-marks").status_code == 403
        login(client)
        # 恢复参与检索并取消有问题：重新可搜，列表不再列出，记录保留。
        assert mark(client, path, target["ordinal"], note="页眉混入").json()["excluded"] is False
        assert hit(client, document_id, "住宿标准")
        assert client.get("/api/chunk-marks").json() == []
        assert len(client.get(f"/api/chunk-marks/{saved['id']}/events").json()) == 5
        assert mark(client, path, 999).status_code == 404
        # 删除文档时标记一并删除。
        mark(client, path, target["ordinal"], excluded=True)
        assert delete_selection(client, [path.rsplit("/", 1)[1]]).status_code == 200

        async def remaining():
            async with client.app.state.db.sessions() as session:
                return list(await session.scalars(select(ChunkMark)))
        assert client.portal.call(remaining) == []


def test_marks_survive_reindex_or_become_lost(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        document_id, path, target = setup(client)
        other = next(c for c in client.get(path + "/chunk-preview").json()["chunks"]
                     if "市内交通" in c["content"])
        kept = mark(client, path, target["ordinal"], excluded=True).json()
        gone = mark(client, path, other["ordinal"], problem=True).json()
        db = client.app.state.db

        async def tamper():
            # 模拟解析规则变化后找不到原片段。
            async with db.sessions() as session:
                await session.execute(update(ChunkMark).where(ChunkMark.id == gone["id"]).values(
                    fingerprint="x", content="完全不同的一段文字", page=9))
                await session.commit()
        client.portal.call(tamper)
        client.portal.call(rebuild, db, settings)
        chunks = client.get(path + "/chunk-preview").json()["chunks"]
        relinked = next(c for c in chunks if "四百五十元" in c["content"])
        assert relinked["excluded"] and relinked["mark"]["id"] == kept["id"]
        assert not hit(client, document_id, "住宿标准")
        lost = client.get("/api/chunk-marks?status=lost").json()
        assert [m["id"] for m in lost] == [gone["id"]] and lost[0]["content"] == "完全不同的一段文字"
        assert "重建索引后找不到对应片段，标记失效" in [
            e["action"] for e in client.get(f"/api/chunk-marks/{gone['id']}/events").json()]
        # 失效标记清掉状态后不再列出。
        assert client.put(f"/api/chunk-marks/{gone['id']}", json={
            "excluded": False, "problem": False}).status_code == 200
        assert client.get("/api/chunk-marks").json()[0]["id"] == kept["id"]
        assert len(client.get("/api/chunk-marks").json()) == 1
