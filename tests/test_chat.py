import asyncio
import json
from types import SimpleNamespace

import httpx2
import pytest
from fastapi import HTTPException
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse, TextPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from sqlalchemy import event, update

from backend.agent import create_agent
from backend.chat import ChatService, owned
from backend.config import Settings
from backend.db import Conversation, Database
from tests.test_app import db_user, sse, tool


async def no_catalog():
    return ""


async def wait(awaitable):
    return await asyncio.wait_for(awaitable, timeout=10)


async def drain(stream):
    return [frame async for frame in stream]


async def slow_run(*args, **kwargs):
    await asyncio.Event().wait()


async def answer(*args, **kwargs):
    messages = [*kwargs["message_history"], ModelResponse(parts=[TextPart("完成")])]
    return SimpleNamespace(output="完成", all_messages=lambda: messages)


@pytest.fixture
async def chat(tmp_path):
    settings = Settings(data_dir=tmp_path, api_key="test-key", opening_search=True)
    db = Database(settings)
    await db.initialize()
    async with db.sessions.begin() as session:
        user = await db_user(session, "alice")
        conversation = Conversation(user_id=user.id, model=settings.model)
        session.add(conversation)
    service = ChatService(db, settings, lambda *args: SimpleNamespace(run=slow_run))
    try:
        yield SimpleNamespace(db=db, settings=settings, user=user,
                              conversation=conversation, service=service)
    finally:
        await wait(service.close())
        await db.engine.dispose()


async def change(chat, **values):
    async with chat.db.sessions.begin() as session:
        await session.execute(update(Conversation).where(
            Conversation.id == chat.conversation.id,
        ).values(**values))


async def current(chat):
    return await owned(chat.db, chat.conversation.id, chat.user.id)


async def test_atomic_reservation_across_independent_sessions(chat):
    # 不经过本地启动锁，直接用 20 个服务实例争抢同一 SQLite 行。
    contenders = [ChatService(chat.db, chat.settings) for _ in range(20)]
    results = await wait(asyncio.gather(*[
        service.reserve(chat.user, chat.conversation.id, "问题", {})
        for service in contenders
    ], return_exceptions=True))
    assert sum(isinstance(result, Conversation) for result in results) == 1
    assert sum(isinstance(result, HTTPException) and result.status_code == 409
               for result in results) == 19
    assert (await current(chat)).status == "running"


async def test_service_allows_only_one_active_turn_per_conversation(chat):
    results = await wait(asyncio.gather(*[
        chat.service.start(chat.user, chat.conversation.id, "问题", {}) for _ in range(10)
    ], return_exceptions=True))
    streams = [result for result in results if not isinstance(result, Exception)]
    assert len(streams) == 1
    assert all(result.status_code == 409 for result in results if isinstance(result, Exception))
    await wait(chat.service.stop(chat.conversation.id))
    await wait(drain(streams[0]))
    assert (await current(chat)).status == "interrupted"
    assert not chat.service.tasks


async def test_reservation_reads_latest_history_after_update(chat, monkeypatch):
    stale = await current(chat)
    completed = [{"role": "assistant", "text": "另一轮刚保存的回答"}]
    history = json.loads(ModelMessagesTypeAdapter.dump_json([
        ModelResponse(parts=[TextPart(completed[0]["text"])])]))
    await change(chat, transcript=completed, history=history, updated_at=stale.updated_at)

    async def stale_read(*args):
        return stale

    monkeypatch.setattr("backend.chat.owned", stale_read)
    statements = []

    @event.listens_for(chat.db.engine.sync_engine, "before_cursor_execute")
    def capture(connection, cursor, statement, parameters, context, executemany):
        if "conversations" in statement:
            statements.append(statement.lstrip().split()[0])

    async def inspect_history(*args, **kwargs):
        sent = json.loads(ModelMessagesTypeAdapter.dump_json(kwargs["message_history"]))
        assert sent[:-2] == history  # 末尾是本轮提问和开头的检索调用
        return await answer(*args, **kwargs)

    chat.service.agent_factory = lambda *args: SimpleNamespace(run=inspect_history)
    stream = await chat.service.start(chat.user, chat.conversation.id, "继续", {})
    frames = await wait(drain(stream))
    assert any('"type": "done"' in frame for frame in frames)
    saved = await current(chat)
    assert statements[:2] == ["UPDATE", "SELECT"]
    assert saved.transcript[0] == completed[0]
    assert saved.history[0] == history[0]
    assert saved.status == "idle"


@pytest.mark.parametrize("case,expected", [
    ("blank_prompt", 422), ("unexpected_answers", 422), ("missing_answer", 422),
    ("blank_answer", 422), ("extra_answer", 422), ("bypass_question", 422),
    ("wrong_model", 409), ("missing_key", 503),
])
async def test_invalid_input_rolls_back_reservation(chat, case, expected):
    pending = [{"id": "q1", "question": "问题一"}, {"id": "q2", "question": "问题二"}]
    values = {"status": "failed", "error": "保留原错误"}
    prompt, answers = "问题", {}
    if case in {"missing_answer", "blank_answer", "extra_answer", "bypass_question"}:
        values.update(status="waiting", pending=pending, requests=3)
        prompt, answers = "", {"q1": "是", "q2": "否"}
        if case == "missing_answer":
            answers.pop("q2")
        elif case == "blank_answer":
            answers["q2"] = "  "
        elif case == "extra_answer":
            answers["fake"] = "是"
        else:
            prompt = "跳过问题"
    elif case == "blank_prompt":
        prompt = "  "
    elif case == "unexpected_answers":
        answers = {"q1": "是"}
    elif case == "wrong_model":
        values["model"] = "other-model"
    else:
        chat.service.settings = Settings(data_dir=chat.settings.data_dir, api_key="")
    await change(chat, **values)
    with pytest.raises(HTTPException) as caught:
        await chat.service.start(chat.user, chat.conversation.id, prompt, answers)
    assert caught.value.status_code == expected
    saved = await current(chat)
    assert all(getattr(saved, key) == value for key, value in values.items())
    assert not chat.service.tasks


@pytest.mark.parametrize("status", ["idle", "running", "waiting"])
async def test_reservation_preserves_user_isolation(chat, status):
    await change(chat, status=status)
    with pytest.raises(HTTPException) as caught:
        await chat.service.start(SimpleNamespace(id="another-user"),
                                 chat.conversation.id, "问题", {})
    assert caught.value.status_code == 404
    assert (await current(chat)).status == status


@pytest.mark.parametrize("action", ["stop", "disconnect"])
async def test_stop_or_disconnect_during_startup_releases_reservation(chat, monkeypatch, action):
    committed, release = asyncio.Event(), asyncio.Event()
    reserve = chat.service.reserve

    async def delayed_reserve(*args):
        conversation = await reserve(*args)
        committed.set()
        await release.wait()
        return conversation

    monkeypatch.setattr(chat.service, "reserve", delayed_reserve)
    starting = asyncio.create_task(chat.service.start(chat.user, chat.conversation.id, "问题", {}))
    await wait(committed.wait())
    assert (await current(chat)).status == "running"
    if action == "stop":
        stopping = asyncio.create_task(chat.service.stop(chat.conversation.id))
        await asyncio.sleep(0)
        assert not stopping.done()
    else:
        starting.cancel()
    release.set()
    if action == "stop":
        stream = await wait(starting)
        await wait(stopping)
        await wait(drain(stream))
    else:
        with pytest.raises(asyncio.CancelledError):
            await wait(starting)
    assert (await current(chat)).status == "interrupted"
    assert not chat.service.tasks


async def test_worker_creation_failure_releases_reservation(chat, monkeypatch):
    create_task = asyncio.create_task

    def fail_worker(coroutine, **kwargs):
        if coroutine.cr_code.co_name == "run":
            raise RuntimeError("cannot start worker")
        return create_task(coroutine, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", fail_worker)
    with pytest.raises(RuntimeError, match="cannot start worker"):
        await chat.service.start(chat.user, chat.conversation.id, "问题", {})
    saved = await current(chat)
    assert saved.status == "failed" and not saved.history
    assert not chat.service.tasks


async def test_stream_disconnect_finishes_cleanup_before_retry(chat, monkeypatch):
    writing, release, reading = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write_result = chat.service.write_result

    async def delayed_write(*args):
        writing.set()
        await release.wait()
        await write_result(*args)

    monkeypatch.setattr(chat.service, "write_result", delayed_write)
    stream = await chat.service.start(chat.user, chat.conversation.id, "问题", {})

    async def consume():
        reading.set()
        await drain(stream)

    consumer = asyncio.create_task(consume())
    await wait(reading.wait())
    consumer.cancel()
    try:
        await wait(writing.wait())
        assert not consumer.done()
        with pytest.raises(HTTPException) as caught:
            await chat.service.start(chat.user, chat.conversation.id, "重发", {})
        assert caught.value.status_code == 409
        stopping = asyncio.create_task(chat.service.stop(chat.conversation.id))
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await wait(consumer)
    await wait(stopping)
    assert (await current(chat)).status == "interrupted"
    assert not chat.service.tasks


async def test_closing_old_stream_does_not_cancel_new_turn(chat):
    chat.service.agent_factory = lambda *args: SimpleNamespace(run=answer)
    old_stream = await chat.service.start(chat.user, chat.conversation.id, "第一轮", {})
    await wait(asyncio.gather(*list(chat.service.tasks.values())))
    chat.service.agent_factory = lambda *args: SimpleNamespace(run=slow_run)
    new_stream = await chat.service.start(chat.user, chat.conversation.id, "第二轮", {})
    active = chat.service.tasks[chat.conversation.id]
    await wait(drain(old_stream))
    assert chat.service.tasks[chat.conversation.id] is active
    assert not active.done() and (await current(chat)).status == "running"
    await wait(chat.service.stop(chat.conversation.id))
    await wait(drain(new_stream))
    assert (await current(chat)).transcript[-1]["text"] == "完成"


@pytest.mark.parametrize("outcome", ["success", "failure", "stop"])
@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
async def test_finalization_survives_repeated_stop_and_blocks_next_turn(
    chat, monkeypatch, outcome, boundary,
):
    writing, release = asyncio.Event(), asyncio.Event()
    write_result = chat.service.write_result

    async def delayed_write(conversation_id, values):
        if conversation_id != chat.conversation.id:
            return await write_result(conversation_id, values)
        if boundary == "after_commit":
            await write_result(conversation_id, values)
        writing.set()
        await release.wait()
        if boundary == "before_commit":
            await write_result(conversation_id, values)

    async def fail_run(*args, **kwargs):
        raise RuntimeError("test failure")

    monkeypatch.setattr(chat.service, "write_result", delayed_write)
    run = {"success": answer, "failure": fail_run, "stop": slow_run}[outcome]
    chat.service.agent_factory = lambda *args: SimpleNamespace(run=run)
    stream = await chat.service.start(chat.user, chat.conversation.id, "问题", {})
    stops = []
    if outcome == "stop":
        stops.append(asyncio.create_task(chat.service.stop(chat.conversation.id)))
    try:
        await wait(writing.wait())
        with pytest.raises(HTTPException) as caught:
            await chat.service.start(chat.user, chat.conversation.id, "不能提前发送", {})
        assert caught.value.status_code == 409
        stops.extend(asyncio.create_task(chat.service.stop(chat.conversation.id)) for _ in range(3))
        # 收尾不会占住其他会话；它们仍可启动和停止。
        async with chat.db.sessions.begin() as session:
            other = Conversation(user_id=chat.user.id, model=chat.settings.model)
            session.add(other)
        chat.service.agent_factory = lambda *args: SimpleNamespace(run=slow_run)
        other_stream = await wait(chat.service.start(chat.user, other.id, "独立问题", {}))
        await wait(chat.service.stop(other.id))
        await wait(drain(other_stream))
    finally:
        release.set()
    await wait(asyncio.gather(*stops))
    frames = await wait(drain(stream))
    saved = await current(chat)
    assert saved.status == {"success": "idle", "failure": "failed", "stop": "interrupted"}[outcome]
    assert bool(saved.history) == (outcome == "success")
    assert any(('"type": "done"' if outcome == "success" else '"type": "error"') in frame
               for frame in frames)
    assert not chat.service.tasks
    # 确认收尾完成后真正可续聊，而不只是返回了正确的状态码。
    chat.service.agent_factory = lambda *args: SimpleNamespace(run=answer)
    stream = await chat.service.start(chat.user, chat.conversation.id, "下一轮", {})
    await wait(drain(stream))
    assert (await current(chat)).status == "idle"


async def test_question_restart_stop_and_retry_preserve_pending(chat):
    pending = [{"id": "q1", "question": "是否外地？"}]
    await change(chat, status="running", pending=pending, requests=2)
    await chat.db.initialize()
    assert (await current(chat)).status == "interrupted"
    stream = await chat.service.start(chat.user, chat.conversation.id, "", {"q1": "是"})
    assert (await current(chat)).status == "running"
    await wait(chat.service.stop(chat.conversation.id))
    await wait(drain(stream))
    saved = await current(chat)
    assert saved.status == "waiting" and saved.pending == pending and saved.requests == 2
    assert saved.history == [] and saved.transcript == []
    chat.service.agent_factory = lambda *args: SimpleNamespace(run=answer)
    stream = await chat.service.start(chat.user, chat.conversation.id, "", {"q1": "是"})
    await wait(drain(stream))
    saved = await current(chat)
    assert saved.status == "idle" and not saved.pending and saved.requests == 0


async def test_search_question_resume_search_remain_reserved(chat):
    searching, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def search(*args):
        searching.set()
        await release.wait()
        return {"items": [], "documents": {}, "experiences": [], "rule_cards": []}

    chat.db.knowledge = SimpleNamespace(search_bundle=search, catalog=no_catalog)

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) in {1, 3}:
            return tool("search_documents", {"queries": ["培训"]}, f"search{len(requests)}")
        if len(requests) == 2:
            return tool("ask_question", {"question": "是否外地？"}, "ask1")
        return sse({"role": "assistant", "content": "完成"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = OpenAIChatModel(chat.settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=client))
        chat.service.agent_factory = lambda settings, user_id, db: create_agent(
            settings, user_id, db, model=model)
        for prompt, answers in [("培训报销", {}), ("", {"ask1": "是"})]:
            searching.clear()
            release.clear()
            stream = await chat.service.start(chat.user, chat.conversation.id, prompt, answers)
            try:
                await wait(searching.wait())
                assert (await current(chat)).status == "running"
                with pytest.raises(HTTPException) as caught:
                    await chat.service.start(chat.user, chat.conversation.id, prompt, answers)
                assert caught.value.status_code == 409
            finally:
                release.set()
            await wait(drain(stream))
            saved = await current(chat)
            assert saved.status == ("idle" if answers else "waiting")
            assert bool(saved.pending) != bool(answers)
            assert not chat.service.tasks
        assert len(requests) == 4
        assert any(message.get("tool_call_id") == "ask1" and message["content"] == "是"
                   for message in requests[2]["messages"])
        assert (await current(chat)).transcript[-1]["text"] == "完成"


async def test_search_fragments_reused_across_turns_while_in_context(chat):
    async def search(queries, *_):
        assert queries != ["并查"]
        await asyncio.sleep(0)
        if queries[0].endswith("提问"):  # 每轮开头用原话的检索，这里不返回片段
            return {"items": [], "documents": {}, "experiences": [], "rule_cards": []}
        items = [{"id": "doc", "node_id": f"node:{node}", "pages": [1],
                  "citation": "/api/documents/doc#page=1", "content": content}
                 for node, content in [(1, "固定片段"), (2, "续段" if queries == ["补查"] else "首段")]]
        return {"items": items, "documents": {"doc": "制度"}, "experiences": [], "rule_cards": []}

    chat.db.knowledge = SimpleNamespace(search_bundle=search, catalog=no_catalog)
    requests = 0

    def handler(request):
        nonlocal requests
        requests += 1
        messages = json.loads(request.content)["messages"]
        if requests == 1:
            return sse({"role": "assistant", "tool_calls": [
                {"index": i, "id": f"search{i}", "type": "function", "function": {
                    "name": "search_documents", "arguments": json.dumps({"queries": [query]})}}
                for i, query in enumerate(["初查", "并查"])
            ]}, "tool_calls")
        if requests == 2:
            result, skipped = messages[-2:]
            assert [item["content"] for item in json.loads(result["content"])["items"]] == [
                "固定片段", "首段"]
            assert skipped["tool_call_id"] == "search1"
            assert "只执行第一个搜索调用" in skipped["content"]
            return tool("ask_question", {"question": "是否外地？"}, "ask")
        if requests == 3:
            return tool("search_documents", {"queries": ["补查"]}, "resume")
        if requests == 5:
            return tool("search_documents", {"queries": ["初查"]}, "new")
        fixed, other = json.loads(messages[-1]["content"])["items"]
        if requests == 4:
            assert fixed["reused"] is True and "content" not in fixed
            assert fixed["citation"] == "/api/documents/doc#page=1"
            assert other["content"] == "续段" and "reused" not in other
        else:
            # 前一轮未压缩，正文仍在上下文中，新一轮也不重发。
            assert requests == 6
            assert fixed["reused"] is True and other["reused"] is True
            assert "content" not in fixed and "content" not in other
        return sse({"role": "assistant", "content": "完成"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = OpenAIChatModel(chat.settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=client))
        chat.service.agent_factory = lambda settings, user_id, db: create_agent(
            settings, user_id, db, model=model)
        for prompt, answers, status in [("初次提问", {}, "waiting"), ("", {"ask": "是"}, "idle"),
                                        ("下一轮提问", {}, "idle")]:
            stream = await chat.service.start(chat.user, chat.conversation.id, prompt, answers)
            await wait(drain(stream))
            saved = await current(chat)
            assert saved.status == status
            assert saved.transcript[-1]["sources"][0]["nodes"] == ["node:1", "node:2"]
        assert requests == 6


async def test_over_budget_history_is_compacted_only_in_requests(chat, monkeypatch):
    monkeypatch.setattr("backend.context.HISTORY_TOKEN_BUDGET", 0)

    async def search(queries, document_id, node_id, sent):
        if queries[0].endswith("问"):  # 每轮开头用原话的检索，这里不返回片段
            return {"items": [], "documents": {}, "experiences": [], "rule_cards": []}
        fresh = "doc" not in sent
        sent.add("doc")
        return {"items": [{"id": "doc", "node_id": "node:1", "pages": [1],
                           "citation": "/api/documents/doc#page=1", "content": "固定片段"}],
                "documents": {"doc": "制度"}, "experiences": [],
                "rule_cards": [{"id": "doc", "rules": []}] if fresh else []}

    chat.db.knowledge = SimpleNamespace(search_bundle=search, catalog=no_catalog)
    requests = []

    def handler(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if len(requests) in (1, 3):
            return tool("search_documents", {"queries": ["初查"]}, f"search{len(requests)}")
        result = json.loads(messages[-1]["content"])
        # 前一轮压缩后，相同片段重新带正文，规则卡重新附带。
        assert result["items"][0]["content"] == "固定片段" and "reused" not in result["items"][0]
        assert result["rule_cards"]
        return sse({"role": "assistant", "content": f"第{len(requests) // 2}轮回答"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = OpenAIChatModel(chat.settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=client))
        chat.service.agent_factory = lambda settings, user_id, db: create_agent(
            settings, user_id, db, model=model)
        for prompt in ("第一问", "第二问"):
            stream = await chat.service.start(chat.user, chat.conversation.id, prompt, {})
            await wait(drain(stream))
    assert len(requests) == 4
    # 第二轮请求里，上一轮的检索记录留在工具返回里、去掉正文；助手回答只有回答本身。
    # 每轮都以用户提问和用原话的检索开头。
    roles = [message["role"] for message in requests[2]]
    assert roles[-9:] == ["user", "assistant", "tool", "assistant", "tool", "assistant",
                          "user", "assistant", "tool"]
    record = json.loads(requests[2][-5]["content"])
    assert record["compacted"] and "固定片段" not in requests[2][-5]["content"]
    assert requests[2][-4]["content"] == "第1轮回答"
    # 数据库保留原始历史。
    saved = await current(chat)
    kinds = [part["part_kind"] for message in saved.history for part in message["parts"]]
    assert kinds.count("tool-return") == 4


async def test_answer_leaking_retrieval_record_is_regenerated(chat):
    async def search(queries, document_id, node_id, sent):
        return {"items": [], "documents": {}, "experiences": [], "rule_cards": []}

    chat.db.knowledge = SimpleNamespace(search_bundle=search, catalog=no_catalog)
    requests = []

    def handler(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if len(requests) == 1:
            # 模型不检索，直接仿写一段检索记录当回答。
            return sse({"role": "assistant", "content": "【系统压缩的检索记录】 1. 检索 node_id=node:x"})
        assert "node_id" in messages[-1]["content"] and messages[-1]["role"] == "user"
        return sse({"role": "assistant", "content": "正式回答"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = OpenAIChatModel(chat.settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=client))
        chat.service.agent_factory = lambda settings, user_id, db: create_agent(
            settings, user_id, db, model=model)
        stream = await chat.service.start(chat.user, chat.conversation.id, "问题", {})
        frames = [json.loads(frame[6:]) for frame in await wait(drain(stream))
                  if frame.startswith("data: ")]
    assert len(requests) == 2
    # 被退回的回答先推给了前端，随后用 note 事件撤下，最终正文只有重新生成的回答。
    kinds = [frame["type"] for frame in frames]
    assert kinds.index("note") > kinds.index("delta")
    saved = await current(chat)
    assert saved.transcript[-1]["text"] == "正式回答"


async def test_answer_citing_unsearched_document_is_regenerated(chat):
    doc = "3b49d984-0000-4000-8000-000000000001"
    made_up = "e755160e-0000-4000-8000-000000000002"

    async def search(queries, document_id, node_id, sent):
        return {"items": [{"id": doc, "node_id": "n:1", "page": 1, "content": "公告期限五个工作日",
                           "citation": f"/api/documents/{doc}#page=1"}],
                "documents": {doc: "采购管理办法"}, "experiences": [], "rule_cards": []}

    chat.db.knowledge = SimpleNamespace(search_bundle=search, catalog=no_catalog)
    requests = []

    def handler(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if len(requests) == 1:
            # 模型不调用工具，凭记忆写出带链接的回答，链接的文件并不存在。
            return sse({"role": "assistant", "content": f"不少于5天。[某制度，第 1 页](/api/documents/{made_up}#page=1)"})
        if len(requests) == 2:
            assert "search_documents" in messages[-1]["content"] and messages[-1]["role"] == "user"
            return tool("search_documents", {"queries": ["公告期限"]}, "s1")
        return sse({"role": "assistant", "content": f"五个工作日。[采购管理办法，第 1 页](/api/documents/{doc}#page=1)"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = OpenAIChatModel(chat.settings.model, provider=DeepSeekProvider(
            api_key="test-key", http_client=client))
        chat.service.agent_factory = lambda settings, user_id, db: create_agent(
            settings, user_id, db, model=model)
        stream = await chat.service.start(chat.user, chat.conversation.id, "公告期限多久", {})
        await wait(drain(stream))
    assert len(requests) == 3
    saved = await current(chat)
    assert saved.transcript[-1]["text"].startswith("五个工作日")
    assert [source["id"] for source in saved.transcript[-1]["sources"]] == [doc]


def test_answer_may_cite_document_from_earlier_turn():
    from pydantic_ai import ModelRetry
    from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart

    from backend.agent import check_answer

    doc = "3b49d984-0000-4000-8000-000000000001"
    history = [ModelRequest(parts=[UserPromptPart("第一问")]),
               ModelRequest(parts=[ToolReturnPart("search_documents", {"documents": {doc: "办法"}}, "s1")]),
               ModelRequest(parts=[UserPromptPart("那第二种情况呢")])]
    ctx = SimpleNamespace(messages=history)
    # 追问时沿用上一轮检索到的文件，不必重新检索。
    assert check_answer(ctx, f"[办法，第 2 页](/api/documents/{doc}#page=2)")
    with pytest.raises(ModelRetry):
        check_answer(ctx, "[办法，第 2 页](/api/documents/e755160e-0000-4000-8000-000000000002#page=2)")


def test_answer_must_cite_experience_from_search_results():
    from pydantic_ai import ModelRetry
    from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart

    from backend.agent import check_answer

    exp = "aeea0476-5ce6-4c92-aa33-6aa21226215d"
    result = {"experiences": [{"id": exp, "citation": f"/api/experiences/{exp}/published"}]}
    ctx = SimpleNamespace(messages=[ModelRequest(parts=[UserPromptPart("所领导差旅档次")]),
                                    ModelRequest(parts=[ToolReturnPart("search_documents", result, "s1")])])
    assert check_answer(ctx, f"见[某同事的经验](/api/experiences/{exp}/published)")
    # 实测：前半段是真实 id、后半段拼了别处的 id，库里没有这条经验。
    with pytest.raises(ModelRetry):
        check_answer(ctx, "见[某同事的经验](/api/experiences/aeea0476-5ce6-4c92-aa61-0c3f7d2e8b14/published)")
