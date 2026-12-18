from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app import create_app
from backend.config import Settings
from backend.db import Chunk, ChunkMark, DocumentEvent, DocumentIndex, User
from backend.indexing import INDEX_VERSION
from backend.reindex import rebuild
from tests.test_app import delete_selection, login, wait_uploads


def folder(client, name, parent=None):
    response = client.post("/api/folders", json={"name": name, "parent_id": parent})
    assert response.status_code == 201
    return response.json()["id"]


def move(client, folder_id, document_ids=(), folder_ids=()):
    return client.post("/api/library/moves", json={
        "document_ids": list(document_ids), "folder_ids": list(folder_ids), "folder_id": folder_id})


def tree(client):
    """目录路径 → 其中的制度 ID（根目录为空串）。"""
    folders = {f["id"]: f for f in client.get("/api/folders").json()}

    def path(key):
        f = folders[key]
        return f["name"] if f["parent_id"] is None else f"{path(f['parent_id'])}/{f['name']}"
    result = {path(key): [] for key in folders} | {"": []}
    for doc in client.get("/api/documents").json():
        result[path(doc["folder_id"]) if doc["folder_id"] else ""].append(doc["id"])
    return {key: sorted(value) for key, value in result.items()}


def test_delete_keeps_contents_merging_same_names_or_deletes_everything(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        d0, d1, d2 = sorted(doc["id"] for doc in client.get("/api/documents").json())
        a = folder(client, "A")
        ab = folder(client, "B", a)
        folder(client, "C", ab)
        b = folder(client, "B")
        for target, doc in ((a, d0), (ab, d1), (b, d2)):
            assert move(client, target, [doc]).status_code == 200

        async def add_mark():
            async with client.app.state.db.sessions() as session:
                admin = await session.scalar(select(User.id).where(User.username == "admin"))
                session.add(ChunkMark(document_id=d1, fingerprint="x", content="x", ordinal=0, page=1,
                                      updated_by=admin))
                await session.commit()
        client.portal.call(add_mark)

        keep = delete_selection(client, folder_ids=[a], dry_run=True).json()
        assert keep == {"documents": 0, "folders": 1, "contents": 2, "subfolders": 2, "targets": ["根目录"],
                        "blocked": "", "marked": 0, "templated": 0, "reviewed": 0}
        everything = delete_selection(client, folder_ids=[a], contents="delete", dry_run=True).json()
        assert everything == {**keep, "documents": 2, "folders": 3, "marked": 1, "targets": []}
        # 试删不改任何东西。
        assert tree(client)["A"] == [d0]

        # 保留：A 的内容移到根目录，A/B 与根目录已有的 B 合并，C 跟着进去。
        assert delete_selection(client, folder_ids=[a]).json() == keep
        assert tree(client) == {"": [d0], "B": sorted([d1, d2]), "B/C": []}

        # 一起删除：连同下级目录和单独勾选的根目录制度。
        assert delete_selection(client, [d0], [b], contents="delete").json()["documents"] == 3
        assert tree(client) == {"": []}

        async def records():
            async with client.app.state.db.sessions() as session:
                events = list(await session.scalars(select(DocumentEvent)))
                assert not list(await session.scalars(select(ChunkMark)))
            return sorted((e.document_id, e.title, e.action) for e in events)
        titles = {d0: "", d1: "B/", d2: "B/"}
        assert [(key, action) for key, _, action in client.portal.call(records)] == [
            (key, "delete") for key in sorted(titles)]
        assert all(title.startswith(titles[key]) for key, title, _ in client.portal.call(records))


def test_selection_checks(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        doc = client.get("/api/documents").json()[0]["id"]
        a = folder(client, "A")
        inner = folder(client, "B", a)
        other = folder(client, "B")
        assert delete_selection(client).status_code == 422
        assert delete_selection(client, ["missing"]).status_code == 404
        assert move(client, inner, folder_ids=[a]).json()["detail"] == "不能把目录移到它自己或它的下级目录中"
        assert move(client, a, folder_ids=[other]).json()["detail"] == "“A”下已有“B”"
        assert move(client, None, folder_ids=[inner, other]).json()["detail"] == "“根目录”下已有“B”"
        assert move(client, a, [doc], [other]).status_code == 422
        # 嵌套勾选：A 和 A/B 都删，保留的内容回到根目录。
        assert move(client, inner, [doc]).status_code == 200
        assert delete_selection(client, folder_ids=[inner, a], dry_run=True).json()["targets"] == ["根目录"]
        assert delete_selection(client, folder_ids=[inner, a]).status_code == 200
        assert tree(client)["B"] == [] and doc in tree(client)[""]


async def alter_chunk(db, document_id):
    async with db.sessions.begin() as session:
        chunk = await session.scalar(select(Chunk).where(Chunk.document_id == document_id).order_by(Chunk.ordinal))
        chunk.content += "（旧规则）"


async def set_version(db, document_id, version):
    async with db.sessions.begin() as session:
        (await session.get(DocumentIndex, document_id)).version = version


def test_review_marks_then_goes_stale_after_reindex(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client)
        first, second, _ = sorted(doc["id"] for doc in client.get("/api/documents").json())

        def reviews():
            return {doc["id"]: doc["review"] for doc in client.get("/api/documents").json()}
        assert {r["state"] for r in reviews().values()} == {"none"}
        marked = client.put("/api/library/review", json={"document_ids": [first, second], "reviewed": True})
        assert marked.status_code == 200 and marked.json()[first] == {**marked.json()[first], "state": "done",
                                                                     "by": "制度管理员"}
        assert reviews()[first]["state"] == "done"
        assert client.put("/api/library/review", json={"document_ids": [second], "reviewed": False}).json() == {
            second: {"state": "none"}}
        assert client.put("/api/library/review", json={"document_ids": ["missing"], "reviewed": True}).status_code == 404
        assert delete_selection(client, [first, second], dry_run=True).json()["reviewed"] == 1

        login(client, "alice")
        assert "review" not in client.get("/api/documents").json()[0]
        assert client.put("/api/library/review", json={"document_ids": [first], "reviewed": True}).status_code == 403

        login(client)
        # 切分与原来完全相同：校验记到新索引代号上，仍是已校验。
        client.portal.call(rebuild, client.app.state.db, settings)
        assert reviews()[first]["state"] == "done"
        # 切分变了（这里改掉库里一个片段的文字来模拟旧规则的结果）：变成待复核。
        client.portal.call(alter_chunk, client.app.state.db, first)
        client.portal.call(rebuild, client.app.state.db, settings)
        assert reviews()[first]["state"] == "stale"

        async def actions():
            async with client.app.state.db.sessions() as session:
                return sorted(e.action for e in await session.scalars(select(DocumentEvent)))
        assert client.portal.call(actions) == ["review", "review", "unreview"]


def test_outdated_index_rebuilt_in_app(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client)
        db = client.app.state.db
        first, second, third = sorted(doc["id"] for doc in client.get("/api/documents").json())
        assert client.put("/api/library/review", json={"document_ids": [first, second], "reviewed": True}).status_code == 200
        # 可兼容的旧版：照常使用，列表里标出 outdated。
        client.portal.call(set_version, db, first, "cited-articles-v12")
        client.portal.call(set_version, db, second, "cited-articles-v12")
        client.portal.call(alter_chunk, db, second)
        client.portal.call(db.knowledge.check_index)

        def listed():
            return {doc["id"]: doc for doc in client.get("/api/documents").json()}
        assert {key for key, doc in listed().items() if doc["outdated"]} == {first, second}

        async def chunk_ids():
            async with db.sessions() as session:
                return set(await session.scalars(select(Chunk.id).where(Chunk.document_id.in_([first, second, third]))))
        before = client.portal.call(chunk_ids)

        login(client, "alice")
        assert "outdated" not in client.get("/api/documents").json()[0]
        assert client.post("/api/library/reindex", json={"document_ids": [first]}).status_code == 403
        login(client)
        assert client.post("/api/library/reindex", json={"document_ids": ["missing"]}).status_code == 404

        batch = client.post("/api/library/reindex", json={"document_ids": [first, second, first]})
        assert batch.status_code == 201 and batch.json()["kind"] == "reindex" and batch.json()["total"] == 2
        wait_uploads(client)
        result = client.get(f"/api/document-batches/{batch.json()['id']}").json()
        assert [item["status"] for item in result["items"]] == ["done", "done"]
        assert "切分与原来相同" in result["items"][0]["message"] and "切分有变化" in result["items"][1]["message"]
        docs = listed()
        assert not any(doc["outdated"] for doc in docs.values())
        assert docs[first]["review"]["state"] == "done" and docs[second]["review"]["state"] == "stale"
        after = client.portal.call(chunk_ids)
        # 只换了所选两份的片段，第三份不动。
        third_ids = before & after
        assert third_ids and len(before - after) and len(after - before)

        async def versions():
            async with db.sessions() as session:
                return set(await session.scalars(select(DocumentIndex.version)))
        assert client.portal.call(versions) == {INDEX_VERSION}


def test_reindex_command_only_outdated(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client)
        db = client.app.state.db
        first, *rest = sorted(doc["id"] for doc in client.get("/api/documents").json())

        async def generations():
            async with db.sessions() as session:
                return dict((await session.execute(select(DocumentIndex.document_id, DocumentIndex.generation))).all())
        client.portal.call(set_version, db, first, "short-ids-v10")
        before = client.portal.call(generations)
        client.portal.call(rebuild, db, settings, True)
        after = client.portal.call(generations)
        assert before[first] != after[first] and all(before[key] == after[key] for key in rest)
        client.portal.call(rebuild, db, settings, True)
        assert client.portal.call(generations) == after


def test_catalog_lists_every_document_grouped_by_folder(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        docs = {doc["id"]: doc["title"] for doc in client.get("/api/documents").json()}
        d0, d1, d2 = sorted(docs)
        finance = folder(client, "财务")
        reimburse = folder(client, "报销", finance)
        assert move(client, finance, [d0]).status_code == 200
        assert move(client, reimburse, [d1]).status_code == 200
        lines = client.portal.call(client.app.state.db.knowledge.catalog).splitlines()
        assert lines == ["财务：", f"- {docs[d0]}（id {d0}）",
                         "财务/报销：", f"- {docs[d1]}（id {d1}）",
                         "根目录：", f"- {docs[d2]}（id {d2}）"]
