from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.context import COMPACT_HEADER, compact_view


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


def test_over_budget_compacts_earliest_finished_turns_into_listing():
    first = search_turn("第一问", "a", [item("n:1", "正文" * 50)], "第一答", cards=["doc"])
    second = ask_turn()
    current = search_turn("第三问", "c", [item("n:1", "正文" * 50)])[:3]
    messages = first + second + current
    view = compact_view(messages, budget=0)
    # 两个已结束轮次各压成两条消息，当前轮原样保留。
    assert len(view.messages) == 4 + len(current)
    assert view.messages[4:] == current
    question, compacted = view.messages[:2]
    assert question.parts == [UserPromptPart("第一问", timestamp=first[0].parts[0].timestamp)]
    listing, answer = compacted.parts
    assert answer.content == "第一答" and "我先查一下" not in listing.content
    assert listing.content.splitlines() == [
        COMPACT_HEADER,
        '1. 检索 ["住宿标准"]（限定文件：差旅办法）',
        "   - 差旅办法 第3页 第二章 / 第五条 node_id=n:1 citation=/api/documents/doc#page=3",
    ]
    assert view.messages[3].parts[0].content.splitlines()[1:] == [
        "1. 追问「职级？」→ 用户回答「处级」",
        "2. 查表 差旅办法《住宿表》 table_id=t:1 关键词[\"天津\"] → 2 行 citation=/api/documents/doc#page=10",
    ]
    # 压缩后没有孤立的工具调用或返回；规则卡与正文不再算作上下文中已有。
    kinds = {type(part) for message in view.messages[:4] for part in message.parts}
    assert not kinds & {ToolCallPart, ToolReturnPart}
    assert view.cards == set()
    assert view.fragments == {("n:1", "正文" * 50)}
    # 原始消息不被改写。
    assert messages[1].parts[0].content == "我先查一下。"


def test_reused_item_gets_content_back_when_its_source_turn_is_compacted():
    big = "正文" * 400
    first = search_turn("第一问", "a", [item("n:1", big)])
    second = search_turn("第二问", "b", [item("n:1", reused=True)])
    current = [ModelRequest(parts=[UserPromptPart("第三问")])]
    # 预算只够保留第二轮：第一轮被压缩，第二轮的 reused 条目补回正文。
    view = compact_view(first + second + current, budget=400)
    restored = view.messages[4].parts[0].content["items"][0]
    assert restored["content"] == big and "reused" not in restored
    assert second[2].parts[0].content["items"][0]["reused"] is True
    assert view.fragments == {("n:1", big)}
    # 两轮都在上下文中时保持 reused。
    kept = compact_view(first + second + current)
    assert kept.messages[6].parts[0].content["items"][0]["reused"] is True


def test_compacted_listing_expands_shared_path_keys():
    items = [item("n:1", "正文" * 50) | {"path": "p1 / 3.住宿"}, item("n:2", "正文" * 50) | {"path": "p1"}]
    first = search_turn("第一问", "a", items)
    # 共用路径可嵌套：p1 写成 p2 下的一级，压缩后要逐级展开。
    first[2].parts[0].content["paths"] = {"p1": "p2 / （一）差旅费", "p2": "第一篇"}
    current = search_turn("第二问", "b", [])[:1]
    listing = compact_view(first + current, budget=0).messages[1].parts[0].content.splitlines()
    assert listing[2:] == [
        "   - 差旅办法 第3页 第一篇 / （一）差旅费 / 3.住宿 node_id=n:1 citation=/api/documents/doc#page=3",
        "   - 差旅办法 第3页 第一篇 / （一）差旅费 node_id=n:2 citation=/api/documents/doc#page=3",
    ]
