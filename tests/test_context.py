from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryInfo,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.context import COMPACT_NOTE, compact_view


def item(node, content=None, reused=False):
    result = {"id": "doc", "node_id": node, "pages": [3], "path": "第二章 / 第五条",
              "citation": "/api/documents/doc#page=3"}
    if reused:
        result["reused"] = True
    else:
        result["content"] = content
    return result


def search_turn(prompt, call_id, items, answer="回答", cards=()):
    content = {"documents": {"doc": "差旅办法"}, "items": items, "experiences": [],
               "rule_cards": [{"id": card, "rules": []} for card in cards]}
    return [
        ModelRequest(parts=[UserPromptPart(prompt)]),
        ModelResponse(parts=[TextPart("我先查一下。"), ToolCallPart(
            "search_documents", {"queries": ["住宿标准"], "document_id": "doc"}, call_id)]),
        ModelRequest(parts=[ToolReturnPart("search_documents", content, call_id)]),
        ModelResponse(parts=[TextPart(answer)]),
    ]


def ask_turn():
    return [
        ModelRequest(parts=[UserPromptPart("去天津报多少")]),
        ModelResponse(parts=[ToolCallPart("ask_question", {"question": "职级？"}, "ask")]),
        # 追问恢复不产生新的用户提问，仍属同一轮。
        ModelRequest(parts=[ToolReturnPart("ask_question", "处级", "ask")]),
        ModelResponse(parts=[ToolCallPart(
            "query_table", {"table_id": "t:1", "keywords": ["天津"]}, "table")]),
        ModelRequest(parts=[ToolReturnPart("query_table", {
            "id": "doc", "title": "差旅办法", "table": {"node_id": "t:1", "label": "住宿表"},
            "rows": [{"page": 10, "node_id": "r:1"}, {"page": 10, "node_id": "r:2"}]}, "table")]),
        ModelResponse(parts=[TextPart("天津三类380元")]),
    ]


def test_within_budget_view_is_unchanged():
    messages = search_turn("第一问", "a", [item("n:1", "正文")]) + [
        ModelRequest(parts=[UserPromptPart("第二问")])]
    view = compact_view(messages)
    assert all(new is old for new, old in zip(view.messages, messages))
    assert view.fragments == {("n:1", "正文")}


CITED = "[差旅办法，第 3 页](/api/documents/doc#page=3)"


def test_over_budget_keeps_records_in_tool_returns_not_answer_text():
    first = search_turn("第一问", "a", [item("n:1", "正文" * 50), item("n:2", "正文" * 50) | {"pages": [9]}],
                        "第一答" + CITED, cards=["doc"])
    second = ask_turn()
    current = search_turn("第三问", "c", [item("n:1", "正文" * 50)])[:3]
    messages = first + second + current
    view = compact_view(messages, budget=0)
    # 已结束轮次保留提问、工具调用和最终回答，当前轮原样保留。
    assert view.messages[-len(current):] == current
    compacted = view.messages[:4]
    assert compacted[0].parts == [UserPromptPart("第一问", timestamp=first[0].parts[0].timestamp)]
    # 回答前的旁白去掉，调用保留原参数。
    assert compacted[1].parts == [first[1].parts[1]]
    record = compacted[2].parts[0]
    assert isinstance(record, ToolReturnPart) and record.tool_call_id == "a"
    # 只列回答引用过的命中，去掉正文和规则卡。
    assert record.content == {
        "compacted": COMPACT_NOTE,
        "items": [{"title": "差旅办法", "pages": [3], "path": "第二章 / 第五条", "node_id": "n:1",
                   "citation": "/api/documents/doc#page=3"}],
        "experiences": [], "omitted": "另有 1 条命中未被回答引用，已省略"}
    # 最终回答里只有回答本身，没有检索记录。
    assert compacted[3].parts == [first[3].parts[0]]
    assert "node_id" not in compacted[3].parts[0].content
    ask, table = [part.content for message in view.messages[4:-len(current)] for part in message.parts
                  if isinstance(part, ToolReturnPart)]
    assert ask == "处级"
    assert table == {"compacted": COMPACT_NOTE, "title": "差旅办法", "table": "住宿表", "row_count": 2,
                     "citation": "/api/documents/doc#page=10"}
    # 每个调用都有返回，没有孤立的调用。
    calls = [part.tool_call_id for message in view.messages for part in message.parts
             if isinstance(part, ToolCallPart)]
    returns = [part.tool_call_id for message in view.messages for part in message.parts
               if isinstance(part, ToolReturnPart)]
    assert calls == returns
    # 规则卡与正文不再算作上下文中已有。
    assert view.cards == set()
    assert view.fragments == {("n:1", "正文" * 50)}
    # 原始消息不被改写。
    assert messages[1].parts[0].content == "我先查一下。"
    assert "content" in messages[2].parts[0].content["items"][0]


def test_rejected_answer_is_dropped_from_finished_turns():
    turn = search_turn("第一问", "a", [item("n:1", "正文")], "最终回答")
    bad = ModelResponse(parts=[TextPart("【系统压缩的检索记录】 node_id=n:9")])
    feedback = ModelRequest(parts=[RetryFeedbackPart("回答里不能出现检索记录", retry=RetryInfo("model_retry"))])
    messages = turn[:3] + [bad, feedback] + turn[3:] + [ModelRequest(parts=[UserPromptPart("第二问")])]
    view = compact_view(messages)
    assert bad not in view.messages and feedback not in view.messages
    assert view.messages[3] is turn[3]
    # 当前轮里的退回保留，模型需要看到反馈。
    current = compact_view(turn[:3] + [bad, feedback])
    assert current.messages[-2:] == [bad, feedback]


def test_reused_item_gets_content_back_when_its_source_turn_is_compacted():
    big = "正文" * 400
    first = search_turn("第一问", "a", [item("n:1", big)])
    second = search_turn("第二问", "b", [item("n:1", reused=True)])
    current = [ModelRequest(parts=[UserPromptPart("第三问")])]
    # 预算只够保留第二轮：第一轮被压缩，第二轮的 reused 条目补回正文。
    view = compact_view(first + second + current, budget=400)
    restored = next(part.content for message in view.messages for part in message.parts
                    if isinstance(part, ToolReturnPart) and part.tool_call_id == "b")["items"][0]
    assert restored["content"] == big and "reused" not in restored
    assert second[2].parts[0].content["items"][0]["reused"] is True
    assert view.fragments == {("n:1", big)}
    # 两轮都在上下文中时保持 reused。
    kept = compact_view(first + second + current)
    assert kept.messages[6].parts[0].content["items"][0]["reused"] is True


def test_compacted_record_expands_shared_path_keys():
    items = [item("n:1", "正文" * 50) | {"path": "p1 / 3.住宿"}, item("n:2", "正文" * 50) | {"path": "p1"}]
    first = search_turn("第一问", "a", items, CITED)
    # 共用路径可嵌套：p1 写成 p2 下的一级，压缩后要逐级展开。
    first[2].parts[0].content["paths"] = {"p1": "p2 / （一）差旅费", "p2": "第一篇"}
    current = search_turn("第二问", "b", [])[:1]
    record = compact_view(first + current, budget=0).messages[2].parts[0].content
    assert [entry["path"] for entry in record["items"]] == [
        "第一篇 / （一）差旅费 / 3.住宿", "第一篇 / （一）差旅费"]
