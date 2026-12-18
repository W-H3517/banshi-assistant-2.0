import asyncio
import hashlib
import json
import re
from types import SimpleNamespace

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from sqlalchemy import select, update

from backend.agent import create_agent
from backend.app import create_app
from backend.auth import password_problem
from backend.chat import ChatService, owned
from backend.config import Settings
from backend.knowledge.outline import load_outlines
from backend.db import (
    ADDED_COLUMNS,
    Chunk,
    Conversation,
    Database,
    Login,
    SeedImport,
    User,
    check_password,
    password_hash,
)
from tests.pdf_helpers import make_pdf

TEST_PASSWORD = "test-pass-2026"
TEST_USERS = {"admin": ("制度管理员", "admin"), "alice": ("员工小林", "employee"),
              "bob": ("员工小陈", "employee"), "carol": ("管理员小王", "manager")}


async def db_user(session, username):
    """取测试账号，没有就按 TEST_USERS 新建（新库只有 admin）。"""
    user = await session.scalar(select(User).where(User.username == username))
    if user is None:
        name, role = TEST_USERS[username]
        user = User(username=username, name=name, role=role, password=password_hash(TEST_PASSWORD))
        session.add(user)
        await session.flush()
    return user


def ensure_user(client, username):
    """测试账号：新库只有 admin；用固定的非初始密码，免去首次改密。"""
    async def upsert():
        async with client.app.state.db.sessions() as session:
            user = await session.scalar(select(User).where(User.username == username))
            if user is None:
                name, role = TEST_USERS[username]
                user = User(username=username, name=name, role=role, password="")
                session.add(user)
            if not check_password(TEST_PASSWORD, user.password or "x:"):
                user.password = password_hash(TEST_PASSWORD)
            user.must_change_password = False
            await session.commit()
    client.portal.call(upsert)


def login(client, username="admin"):
    ensure_user(client, username)
    response = client.post("/api/login", json={"username": username, "password": TEST_PASSWORD})
    assert response.status_code == 200
    return response.json()


def delete_selection(client, document_ids=(), folder_ids=(), contents="keep", dry_run=False):
    return client.post("/api/library/deletions", json={
        "document_ids": list(document_ids), "folder_ids": list(folder_ids),
        "contents": contents, "dry_run": dry_run})


def sse(delta, reason="stop"):
    body = {"id": "completion-test", "object": "chat.completion.chunk", "created": 1,
            "model": "deepseek-flash",
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           content=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n".encode())


def tool(name, arguments, call_id):
    return sse({"role": "assistant", "tool_calls": [{"index": 0, "id": call_id,
                "type": "function", "function": {"name": name,
                                                  "arguments": json.dumps(arguments)}}]},
               "tool_calls")


def test_login_isolation_upload_and_persistence(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/documents").status_code == 401
        assert client.post("/api/login", json={"username": "admin", "password": "bad"}).status_code == 401
        login(client)
        assert len(client.get("/api/documents").json()) == 3
        document = client.post("/api/documents", files={
            "file": ("测试制度.pdf", make_pdf(["测试制度\n\nA1\n打印凭证必须签名。"]), "application/pdf"),
        }).json()
        assert client.get(f"/api/documents/{document['id']}").json()["filename"] == "测试制度.pdf"
        assert len(client.get("/api/documents?q=凭证 签名").json()) >= 1
        assert client.post("/api/documents", files={"file": ("a.pdf", b"pdf")}).status_code == 422
        assert client.post("/api/documents", files={"file": ("a.md", b"# legacy")}).status_code == 422
        assert client.post("/api/documents", files={"file": ("a.pdf", b"")}).status_code == 422
        assert client.post("/api/documents", files={
            "file": ("a.pdf", b"x" * (20 * 1024 * 1024 + 1)),
        }).status_code == 413
        assert client.post("/api/conversations", headers={"Origin": "https://evil.test"}).status_code == 403
        login(client, "alice")
        conversation = client.post("/api/conversations").json()
        login(client, "bob")
        assert client.get("/api/conversations").json() == []
        path = f"/api/conversations/{conversation['id']}"
        assert client.get(path).status_code == 404
        assert client.post(path + "/turn", json={"prompt": "你好"}).status_code == 404
        assert client.post(path + "/stop").status_code == 404
        assert client.post("/api/documents", files={"file": ("a.md", b"# a")}).status_code == 403
        assert client.get(f"/api/documents/{document['id']}").status_code == 200
        client.post("/api/logout")
        assert client.get("/api/me").status_code == 401
    with TestClient(create_app(settings)) as client:
        login(client, "alice")
        assert client.get(path).status_code == 200
        assert len(client.get("/api/documents").json()) == 4
        assert client.post(path + "/turn", json={"prompt": "你好"}).status_code == 503


def test_delete_documents_permissions_indexes_and_restart(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client)
        initial = client.get("/api/documents").json()
        conversation = client.post("/api/conversations").json()
        transcript = [{"role": "assistant", "text": (
            f"历史回答 [制度，第 1 页](/api/documents/{initial[0]['id']}#page=1)"
        ), "sources": [{"kind": "document", "id": initial[0]["id"], "title": initial[0]["title"],
                       "page": 1, "nodes": []}]}]

        async def save_history():
            async with client.app.state.db.sessions() as session:
                row = await session.get(Conversation, conversation["id"])
                row.transcript = transcript
                await session.commit()
        client.portal.call(save_history)
        uploaded = client.post("/api/documents", files={
            "file": ("保留.pdf", make_pdf(["真实测试制度\n保留这份资料。"]), "application/pdf"),
        }).json()
        path = f"/api/documents/{initial[0]['id']}"
        client.post("/api/logout")
        assert delete_selection(client, [initial[0]["id"]]).status_code == 401
        login(client, "alice")
        assert delete_selection(client, [initial[0]["id"]]).status_code == 403
        login(client)
        assert delete_selection(client, [doc["id"] for doc in initial]).status_code == 200
        assert delete_selection(client, [initial[0]["id"]]).status_code == 404
        assert client.get(path).status_code == 404
        assert client.get(path + "/file").status_code == 404
        assert client.get(f"/api/conversations/{conversation['id']}").json()["transcript"] == transcript

        async def check_indexes():
            async with client.app.state.db.sessions() as session:
                assert not list(await session.scalars(select(Chunk).where(
                    Chunk.document_id.in_([doc['id'] for doc in initial]),
                )))
            assert await client.app.state.db.knowledge.search("报销") == []
        client.portal.call(check_indexes)
    with TestClient(create_app(settings)) as client:
        login(client)
        assert [d["id"] for d in client.get("/api/documents").json()] == [uploaded["id"]]
        assert client.get(f"/api/documents/{uploaded['id']}/file").status_code == 200


def test_new_database_has_only_admin_who_must_change_initial_password(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        assert client.post("/api/login", json={"username": "alice", "password": "demo12345"}).status_code == 401
        me = client.post("/api/login", json={"username": " admin ", "password": "demo12345"}).json()
        assert me["must_change_password"] is True
        assert client.get("/api/me").json()["must_change_password"] is True
        refused = client.get("/api/documents")
        assert refused.status_code == 403 and refused.json()["detail"] == "请先修改初始密码"
        change = {"old_password": "demo12345", "new_password": "admin"}
        assert password_problem("zhangsan", " ZhangSan") == "密码不能与账号相同"
        for new, detail in [("short", "密码至少 8 位"), ("demo12345", "不能使用初始测试密码")]:
            response = client.post("/api/password", json={**change, "new_password": new})
            assert response.json()["detail"] == detail
        assert client.post("/api/password", json={"old_password": "wrong", "new_password": "admin-2026"}
                           ).json()["detail"] == "原密码不正确"
        assert client.post("/api/password", json={**change, "new_password": "admin-2026"}
                           ).json()["must_change_password"] is False
        assert client.get("/api/documents").status_code == 200


def test_old_database_gets_column_and_demo_password_forces_change(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        async def old_schema():
            async with client.app.state.db.engine.begin() as connection:
                for table, columns in ADDED_COLUMNS.items():
                    for column in columns:
                        await connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
                await connection.exec_driver_sql(
                    "INSERT INTO users (id, username, name, role, password) VALUES (?, ?, ?, ?, ?)",
                    ("bob-id", "bob", "员工小陈", "employee", password_hash("demo12345")))
        client.portal.call(old_schema)
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/login", json={"username": "bob", "password": "demo12345"}
                           ).json()["must_change_password"] is True
        assert client.get("/api/conversations").status_code == 403
        # 旧库的检索片段补上“不参与检索”列后照常可搜。
        assert client.portal.call(client.app.state.db.knowledge.search, "差旅")


def test_password_change_signs_out_other_browsers_only(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "alice")
        other = client.cookies["banshi_session"]
        login(client, "alice")
        assert client.post("/api/password", json={
            "old_password": TEST_PASSWORD, "new_password": "alice-new-pass"}).status_code == 200
        assert client.get("/api/me").json()["username"] == "alice"
        current = client.cookies["banshi_session"]
        client.cookies.clear()
        client.cookies.set("banshi_session", other)
        assert client.get("/api/me").status_code == 401
        client.cookies.clear()
        client.cookies.set("banshi_session", current)
        assert client.get("/api/me").status_code == 200


def test_login_lockout_after_repeated_failures(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        ensure_user(client, "alice")
        bad = {"username": "alice", "password": "wrong-pass"}
        details = [client.post("/api/login", json=bad).json()["detail"] for _ in range(7)]
        assert details[0] == "账号或密码错误" and details[-1] == "账号或密码错误，再错 1 次将锁定 15 分钟"
        assert client.post("/api/login", json=bad).status_code == 401
        locked = client.post("/api/login", json={"username": "alice", "password": TEST_PASSWORD})
        assert locked.status_code == 429 and "账号已锁定" in locked.json()["detail"]
        # 锁定只针对该账号。
        ensure_user(client, "bob")
        assert client.post("/api/login", json={"username": "bob", "password": TEST_PASSWORD}).status_code == 200
        guard = client.app.state.login_guard
        guard.failures["alice"] = (8, 1)
        assert client.post("/api/login", json={"username": "alice", "password": TEST_PASSWORD}).status_code == 200
        guard.attempts.clear()
        for _ in range(20):
            client.post("/api/login", json=bad | {"username": "nobody"})
        assert client.post("/api/login", json=bad | {"username": "other"}).status_code == 429


def test_session_renews_after_a_day_and_expired_logins_are_cleaned(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        first = client.get("/api/me")
        assert "banshi_session" not in first.headers.get("set-cookie", "")
        assert first.headers["X-Frame-Options"] == "SAMEORIGIN"

        async def age(seconds):
            async with client.app.state.db.sessions() as session:
                rows = list(await session.scalars(select(Login)))
                for row in rows:
                    row.expires -= seconds
                await session.commit()
                return [row.expires for row in rows]

        old = client.portal.call(age, 2 * 86400)
        renewed = client.get("/api/conversations")
        assert "banshi_session=" in renewed.headers["set-cookie"]
        assert client.portal.call(age, 0)[0] > old[0] + 86400
        client.portal.call(age, 8 * 86400)
        assert client.get("/api/me").status_code == 401
        login(client)
        assert len(client.portal.call(age, 0)) == 1


def test_existing_database_records_seed_imports_without_duplicates(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client)
        initial = client.get("/api/documents").json()

        async def remove_new_table():
            async with client.app.state.db.engine.begin() as connection:
                await connection.run_sync(SeedImport.__table__.drop)
        client.portal.call(remove_new_table)
    with TestClient(create_app(settings)) as client:
        login(client)
        assert client.get("/api/documents").json() == initial
        assert delete_selection(client, [initial[0]["id"]]).status_code == 200
    with TestClient(create_app(settings)) as client:
        login(client)
        assert len(client.get("/api/documents").json()) == 2


@pytest.mark.parametrize("log_mode", ["simple", "detailed"])
def test_agent_tools_question_resume_and_failure(tmp_path, log_mode, capsys):
    requests = []
    state = {"fail": False}

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["thinking"] == {"type": "disabled"}
        assert body["stream"] is True
        assert {item["function"]["name"] for item in body["tools"]} == {
            "search_documents", "ask_question", "query_table", "read_page",
        }
        if state["fail"]:
            return httpx2.Response(401, json={"error": {"message": "private-key-body"}})
        if len(requests) == 1:
            # 模型把查询写成单个字符串时按单元素数组接受。
            return tool("search_documents", {"queries": "培训"}, "search1")
        if len(requests) == 2:
            return tool("ask_question", {"question": "是否外地培训？", "options": ["是", "否"]}, "ask1")
        if len(requests) == 4:
            return tool("search_documents", {"queries": ["外地培训报销材料"]}, "search2")
        return sse({"role": "assistant", "content": "请准备培训通知和发票。"})

    clients = []

    def factory(settings, user_id, db):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        clients.append(client)
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=client,
        ))
        return create_agent(settings, user_id, db, model=model)

    settings = Settings(data_dir=tmp_path, api_key="test-key", opening_search=True, log_mode=log_mode)
    with TestClient(create_app(settings, agent_factory=factory)) as client:
        user = login(client, "alice")
        conversation = client.post("/api/conversations").json()
        path = f"/api/conversations/{conversation['id']}"
        response = client.post(path + "/turn", json={"prompt": "培训报销？test-key"})
        assert response.status_code == 200
        assert '"type": "done"' in response.text, response.text
        paused = client.get(path).json()
        assert paused["status"] == "waiting"
        assert paused["pending"][0]["id"] == "ask1"
        assert paused["transcript"][-1]["sources"]
        assert all(item["user_id"] == user["id"] for item in requests)
        assert "培训" in requests[1]["messages"][-1]["content"]
        # 首次请求模型前已用用户原话检索；之后同样片段标 reused，正文看这一次。
        tool_content = json.loads(requests[0]["messages"][-1]["content"])["items"]
        assert all("content" in doc and "preview" not in doc for doc in tool_content)
        assert any("450" in doc["content"] for doc in tool_content)
        assert all(doc["pages"][0] >= 1 and doc["citation"].endswith(f"#page={doc['pages'][0]}")
                   for doc in tool_content)
        # 交给模型的条目只保留定位、引用和正文。
        assert all("chunk_id" not in doc and "source" not in doc and "title" not in doc
                   for doc in tool_content)
        assert all(source["page"] >= 1 for source in paused["transcript"][-1]["sources"])
        assert client.post(path + "/turn", json={"answers": {"fake": "是"}}).status_code == 422
        assert client.post(path + "/turn", json={"prompt": "绕过问题"}).status_code == 422
        login(client, "bob")
        assert client.post(path + "/turn", json={"answers": {"ask1": "是"}}).status_code == 404
        login(client, "alice")
    # 等待问题可跨服务重启恢复。
    with TestClient(create_app(settings, agent_factory=factory)) as client:
        login(client, "alice")
        state["fail"] = True
        failure = client.post(path + "/turn", json={"answers": {"ask1": "是"}})
        assert '"type": "error"' in failure.text
        assert "private-key-body" not in failure.text
        assert client.get(path).json()["pending"] == paused["pending"]
        assert client.get(path).json()["transcript"] == paused["transcript"]
        state["fail"] = False
        result = client.post(path + "/turn", json={"answers": {"ask1": "是"}})
        assert '"type": "done"' in result.text, result.text
        restored = client.get(path).json()
        assert restored["status"] == "idle" and not restored["pending"]
        assert restored["transcript"][-1]["text"] == "请准备培训通知和发票。"
        assert restored["transcript"][-1]["sources"]
        assert any(item.get("tool_call_id") == "search2" for item in requests[-1]["messages"])
        assert any(item.get("tool_call_id") == "ask1" and item["content"] == "是"
                   for item in requests[-1]["messages"])
        client.post(path + "/turn", json={"prompt": "再说一遍"})
        assert len(client.get(path).json()["transcript"]) == 6

    log_text = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "logs").glob("*.txt"))
    assert "test-key" not in log_text
    assert "test-key" not in capsys.readouterr().err
    if log_mode == "simple":
        assert "培训报销？" not in log_text
        assert "是否外地培训" not in log_text
        assert "private-key-body" not in log_text
        assert "gen_ai.input.messages" not in log_text
    else:
        spans = [json.JSONDecoder().raw_decode(part)[0] for part in re.split(
            r"(?m)^.* INFO backend.trace \n", log_text,
        )[1:]]
        model_spans = [span for span in spans
                       if span["attributes"].get("gen_ai.operation.name") == "chat"]
        assert len(model_spans) == len(requests)
        assert all("gen_ai.input.messages" in span["attributes"] for span in model_spans)
        assert any("gen_ai.output.messages" in span["attributes"] for span in model_spans)
        # 当前框架把 API 认证异常记录在同一 trace 的 Agent span 上。
        failed = [span for span in spans if span["status"]["status_code"] == "ERROR"]
        assert failed and "401" in failed[0]["status"]["description"]
        assert any(span["context"]["trace_id"] == failed[0]["context"]["trace_id"]
                   for span in model_spans)
        assert "培训报销？[REDACTED]" in log_text
        assert "450" in log_text
        assert "是否外地培训" in log_text
        assert '"conversation_id"' in log_text
        assert conversation["id"] in log_text
        assert "tool_arguments" in log_text or "gen_ai.tool.call.arguments" in log_text
        assert "tool_response" in log_text or "gen_ai.tool.call.result" in log_text
        assert any(
            part.get("id") == "ask1" and part.get("result") == "是"
            for span in model_spans
            for message in span["attributes"]["gen_ai.input.messages"]
            for part in message["parts"]
        )


async def test_stop_and_concurrent_turn_protect_history(tmp_path):
    settings = Settings(data_dir=tmp_path, api_key="test-key", opening_search=True)
    db = Database(settings)
    await db.initialize()
    entered = asyncio.Event()

    async def slow_run(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    service = ChatService(db, settings, lambda *args: SimpleNamespace(run=slow_run))
    async with db.sessions() as session:
        user = await db_user(session, "alice")
        conversation = Conversation(user_id=user.id, model=settings.model,
                                    transcript=[{"role": "assistant", "text": "已保存"}])
        session.add(conversation)
        await session.commit()
    stream = await service.start(user, conversation.id, "新消息", {})
    await entered.wait()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await service.start(user, conversation.id, "重复发送", {})
    assert exc.value.status_code == 409
    await service.stop(conversation.id)
    frames = [frame async for frame in stream]
    assert any('"type": "error"' in frame for frame in frames)
    saved = await owned(db, conversation.id, user.id)
    assert saved.status == "interrupted"
    assert saved.transcript == [{"role": "assistant", "text": "已保存"}]
    assert saved.history == []
    await db.engine.dispose()


def wait_uploads(client):
    async def wait():
        uploads = client.app.state.uploads
        # 队列取空后，最后一份还要先标成 parsing；在此之前它仍是 queued，只看 parsing 会提前结束。
        while not uploads.pending.empty() or not all(
                b["finished"] for b in await uploads.batches()):
            await asyncio.sleep(0.05)
    client.portal.call(wait)


def test_folder_batch_builds_tree_parses_each_and_survives_restart(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client, "alice")
        assert client.post("/api/document-batches", json={"paths": ["a.pdf"]}).status_code == 403
        assert client.post("/api/documents/existing", json={"sha256": []}).status_code == 403
        assert client.get("/api/document-batches").status_code == 403
        assert client.post("/api/folders", json={"name": "人事"}).status_code == 403
        login(client)
        assert client.get("/api/upload-settings").json()["max_pages"] == 100
        target = client.post("/api/folders", json={"name": "制度库"}).json()
        good = make_pdf(["批量制度甲\n\n一、差旅住宿须凭发票报销。"])
        paths = ["汇编/人事/考勤/甲.pdf", "汇编/人事/重复.pdf", "汇编/损坏.pdf",
                 "汇编/说明.docx", "汇编/财务/乙.pdf", "汇编/未上传.pdf"]
        batch = client.post("/api/document-batches", json={"folder_id": target["id"], "paths": paths})
        assert batch.status_code == 201
        batch = batch.json()
        assert [item["status"] for item in batch["items"]] == [
            "waiting", "waiting", "waiting", "failed", "waiting", "waiting"]
        folders = {f["name"]: f for f in client.get("/api/folders").json()}
        assert folders["汇编"]["parent_id"] == target["id"]
        assert folders["考勤"]["parent_id"] == folders["人事"]["id"]
        assert folders["财务"]["parent_id"] == folders["汇编"]["id"]
        url = f"/api/document-batches/{batch['id']}/items/"
        files = [good, good, b"not a pdf", None, make_pdf(["批量制度乙\n\n二、会议费按标准列支。"])]
        for item, raw in zip(batch["items"], files, strict=False):
            if raw is not None:
                assert client.put(url + item["id"], files={"file": ("x.pdf", raw)}).status_code == 200
        assert client.put(url + batch["items"][0]["id"], files={"file": ("x.pdf", good)}).status_code == 409
        wait_uploads(client)
        result = client.get(f"/api/document-batches/{batch['id']}").json()
        assert [item["status"] for item in result["items"]] == [
            "done", "skipped", "failed", "failed", "done", "waiting"]
        assert result["items"][1]["message"] == "该 PDF 已在知识库中（制度库/汇编/人事/考勤/甲），无需重复上传"
        digest = hashlib.sha256(good).hexdigest()
        assert client.post("/api/documents/existing", json={"sha256": [digest, "0" * 64]}).json() == {
            digest: "制度库/汇编/人事/考勤/甲"}
        assert result["items"][2]["message"] == "文件不是有效的 PDF"
        documents = {doc["id"]: doc for doc in client.get("/api/documents").json()}
        assert documents[result["items"][0]["document_id"]]["folder_id"] == folders["考勤"]["id"]
        assert documents[result["items"][4]["document_id"]]["folder_id"] == folders["财务"]["id"]
        assert (tmp_path / "uploads" / f"{result['items'][2]['id']}.pdf").exists()
        assert not (tmp_path / "uploads" / f"{result['items'][0]['id']}.pdf").exists()
        assert client.post(f"/api/document-batches/{batch['id']}/retry").json() == {"count": 1}
        wait_uploads(client)
        refused = delete_selection(client, folder_ids=[folders["汇编"]["id"]], contents="delete")
        assert refused.status_code == 422 and refused.json()["detail"] == "有文件正在上传到“制度库/汇编”，请等上传和解析结束后再删除"
    with TestClient(create_app(settings)) as client:
        login(client)
        result = client.get(f"/api/document-batches/{batch['id']}").json()
        assert result["items"][5] == {**result["items"][5], "status": "failed",
                                      "message": "上传中断，服务器没有收到文件，请重新选择文件夹上传"}
        assert [b["id"] for b in client.get("/api/document-batches").json()] == [batch["id"]]
        assert client.get("/api/document-batches/missing").status_code == 404


def test_folders_rename_move_and_delete_rules(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        a = client.post("/api/folders", json={"name": " 人事 "}).json()
        assert a["name"] == "人事"
        assert client.post("/api/folders", json={"name": "人事"}).status_code == 422
        assert client.post("/api/folders", json={"name": "a/b"}).status_code == 422
        b = client.post("/api/folders", json={"name": "考勤", "parent_id": a["id"]}).json()
        assert client.patch(f"/api/folders/{a['id']}", json={"name": "人事", "parent_id": b["id"]}).status_code == 422
        assert client.patch(f"/api/folders/{b['id']}", json={"name": "假期"}).json() == {
            "id": b["id"], "parent_id": None, "name": "假期"}
        doc = client.get("/api/documents").json()[0]
        move = {"document_ids": [doc["id"]], "folder_id": b["id"]}
        assert client.post("/api/library/moves", json=move).status_code == 200
        assert client.get(f"/api/documents/{doc['id']}").json()["folder_id"] == b["id"]
        assert client.post("/api/library/moves", json={**move, "folder_id": "missing"}).status_code == 404
        assert delete_selection(client, folder_ids=[b["id"]]).status_code == 200
        assert client.get(f"/api/documents/{doc['id']}").json()["folder_id"] is None
        uploaded = client.post("/api/documents", data={"folder_id": a["id"]}, files={
            "file": ("单份.pdf", make_pdf(["单份制度\n\n一、按目录上传。"]), "application/pdf")}).json()
        assert uploaded["folder_id"] == a["id"]
        login(client, "alice")
        assert [f["name"] for f in client.get("/api/folders").json()] == ["人事"]
        assert delete_selection(client, folder_ids=[a["id"]]).status_code == 403
        assert client.post("/api/library/moves", json={"folder_ids": [a["id"]]}).status_code == 403


def test_document_display_title_keeps_original_filename(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        for name in ("关于印发《差旅管理办法》的通知.pdf", "考勤办法.pdf"):
            client.post("/api/documents", files={
                "file": (name, make_pdf([f"{name}\n\n一、按规定执行。"]), "application/pdf")})
        doc = next(d for d in client.get("/api/documents").json() if d["filename"].startswith("关于"))
        renamed = client.put(f"/api/documents/{doc['id']}/title", json={"title": "  差旅管理办法 "})
        assert renamed.json() == {"title": "差旅管理办法"}
        stored = client.get(f"/api/documents/{doc['id']}").json()
        assert (stored["title"], stored["filename"]) == ("差旅管理办法", "关于印发《差旅管理办法》的通知.pdf")
        # 显示名和原始文件名都能搜到。
        for query in ("差旅管理办法", "关于印发"):
            assert doc["id"] in [d["id"] for d in client.get("/api/documents", params={"q": query}).json()]
        clash = client.put(f"/api/documents/{doc['id']}/title", json={"title": "考勤办法"})
        assert clash.status_code == 422
        assert clash.json()["detail"] == "该目录下已有显示名为“考勤办法”的制度"
        assert client.put(f"/api/documents/{doc['id']}/title", json={"title": "a/b"}).status_code == 422
        assert client.put(f"/api/documents/missing/title", json={"title": "x"}).status_code == 404
        assert client.put(f"/api/documents/{doc['id']}/title", json={"title": " "}).json() == {
            "title": "关于印发《差旅管理办法》的通知"}
        login(client, "alice")
        assert client.put(f"/api/documents/{doc['id']}/title", json={"title": "x"}).status_code == 403


def test_outline_root_uses_current_display_title(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        doc = client.get("/api/documents").json()[0]
        client.put(f"/api/documents/{doc['id']}/title", json={"title": "新显示名"})
        outlines = client.portal.call(load_outlines, client.app.state.db, [doc["id"]])
        assert outlines[doc["id"]].root["label"] == "新显示名"


def test_turn_without_opening_search_sends_prompt_to_model(tmp_path):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return sse({"role": "assistant", "content": "直接回答"})

    def factory(settings, user_id, db):
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))))
        return create_agent(settings, user_id, db, model=model)

    with TestClient(create_app(Settings(data_dir=tmp_path, api_key="test-key"), agent_factory=factory)) as client:
        login(client, "alice")
        path = f"/api/conversations/{client.post('/api/conversations').json()['id']}"
        response = client.post(path + "/turn", json={"prompt": "你好"})
        assert '"type": "done"' in response.text, response.text
    # 开场检索关闭：第一次请求就是用户提问，没有系统代发的检索，提示词也不再说已检索。
    messages = requests[0]["messages"]
    assert messages[-1] == {"role": "user", "content": "你好"}
    assert not any(message.get("tool_calls") or message["role"] == "tool" for message in messages)
    assert "原话" not in messages[0]["content"]


def test_upload_rejects_pdf_over_configured_page_limit(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path, upload_max_pages=1))) as client:
        login(client)
        response = client.post("/api/documents", files={
            "file": ("两页.pdf", make_pdf(["两页制度\n\n第一页。", "第二页。"]), "application/pdf")})
        assert response.status_code == 422
        assert response.json()["detail"] == "PDF 页数必须在 1 至 1 页之间，本文件 2 页"


def test_archive_conversation_and_continue_unarchives(tmp_path):
    seen = []

    async def handler(request):
        seen.append(request)
        return sse({"role": "assistant", "content": "直接回答"})

    def factory(settings, user_id, db):
        model = OpenAIChatModel(settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))))
        return create_agent(settings, user_id, db, model=model)

    with TestClient(create_app(Settings(data_dir=tmp_path, api_key="test-key"), agent_factory=factory)) as client:
        login(client, "alice")
        conversation = client.post("/api/conversations").json()
        assert conversation["archived"] is False
        path = f"/api/conversations/{conversation['id']}"
        assert client.post(path + "/archive", json={"archived": True}).json() == {"ok": True}
        assert client.get("/api/conversations").json()[0]["archived"] is True
        assert client.get(path).json()["archived"] is True
        # 别人不能归档
        login(client, "bob")
        assert client.post(path + "/archive", json={"archived": False}).status_code == 404
        login(client, "alice")
        # 在归档的对话里继续提问，自动回到正常列表
        assert '"type": "done"' in client.post(path + "/turn", json={"prompt": "你好"}).text
        assert client.get(path).json()["archived"] is False
        client.post(path + "/archive", json={"archived": True})
        assert client.post(path + "/archive", json={"archived": False}).json() == {"ok": True}
        assert client.get(path).json()["archived"] is False


def test_running_conversation_cannot_be_archived(tmp_path):
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings)) as client:
        login(client, "alice")
        conversation = client.post("/api/conversations").json()
        db = client.app.state.db

        async def mark_running():
            async with db.sessions.begin() as session:
                await session.execute(update(Conversation).where(
                    Conversation.id == conversation["id"]).values(status="running"))
        client.portal.call(mark_running)
        response = client.post(f"/api/conversations/{conversation['id']}/archive", json={"archived": True})
        assert response.status_code == 409


def test_original_pdf_is_watermarked_except_for_super_admin(tmp_path):
    from io import BytesIO

    from pypdf import PdfReader

    def page_texts(raw):
        return [page.extract_text() for page in PdfReader(BytesIO(raw)).pages]

    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        document_id = client.get("/api/documents").json()[0]["id"]
        original = client.get(f"/api/documents/{document_id}/file").content
        assert "员工小林" not in "".join(page_texts(original))
        for username, name in (("alice", "员工小林"), ("carol", "管理员小王")):
            login(client, username)
            stamped = client.get(f"/api/documents/{document_id}/file").content
            texts = page_texts(stamped)
            assert len(texts) == len(page_texts(original))
            assert all(re.search(rf"{name} {username} \d{{4}}-\d\d-\d\d \d\d:\d\d", text) for text in texts)
