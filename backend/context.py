"""发给模型的上下文视图：已结束轮次超出预算时，工具返回去掉正文只留出处。

数据库与运行历史保留原文，只在每次请求模型前生成视图。"""

import json
import re
from dataclasses import dataclass, replace
from typing import NamedTuple

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from .images import is_image, limit_images, may_hold_images

# 本地模型单次上下文 65536；已结束轮次的估算上限，其余留给当前轮工具结果（实测单轮可达约 24k）和输出。
CONTEXT_WINDOW = 65536
HISTORY_TOKEN_BUDGET = 24000
# 按远程会话实测，消息内容每字符约 0.55 token，取保守值。
TOKENS_PER_CHAR = 0.6
# 一张图片（长边 2048 以内）按约 4000 token 估算，折成字符数参与预算。
IMAGE_TOKENS = 4000
COMPACT_NOTE = "早前轮次的检索结果，原文已省略；需要原文时按 node_id 或 document_id 限定重新检索"


class View(NamedTuple):
    messages: list
    fragments: set  # 视图中仍带正文的片段：(node_id, content) 与 ("experience", id, content)
    cards: set  # 视图中仍保留规则卡的文件 ID


def split_turns(messages):
    """以用户提问为界分轮；首个提问之前的消息单独成段，不参与压缩。"""
    prefix, turns = [], []
    for message in messages:
        if isinstance(message, ModelRequest) and any(
                isinstance(part, UserPromptPart) for part in message.parts):
            turns.append([message])
        elif turns:
            turns[-1].append(message)
        else:
            prefix.append(message)
    return prefix, turns


def part_size(part):
    if isinstance(part, ToolCallPart):
        value = part.args
    else:
        value = getattr(part, "content", "")
    if may_hold_images(part):
        return sum(IMAGE_TOKENS / TOKENS_PER_CHAR if is_image(item) else text_size(item) for item in value)
    return text_size(value)


def text_size(value):
    return len(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))


def estimate(messages):
    return sum(part_size(part) for message in messages for part in message.parts) * TOKENS_PER_CHAR


def is_search_return(part):
    return (isinstance(part, ToolReturnPart) and part.tool_name == "search_documents"
            and isinstance(part.content, dict))


def full_path(path, paths):
    """共用的上级路径在返回里只列一次（可嵌套，如 p1 = p2 / （一）差旅费），压缩后的出处列表写回全称。"""
    head, _, rest = path.partition(" / ")
    if head not in paths:
        return path
    return full_path(" / ".join(filter(None, (paths[head], rest))), paths)


def cited_pages(text):
    """最终回答里引用过的 (文件 ID, 页码)。"""
    return {(doc, int(page)) for doc, page in re.findall(r"/api/documents/([^#)\s]+)#page=(\d+)", text)}


def compact_search(content, listed, cited):
    """搜索返回的压缩版：去掉正文和规则卡；只列最终回答引用过的命中，其余计数；本轮已列的不重复。"""
    titles = content.get("documents", {})
    items, omitted, repeated = [], 0, 0
    for item in content.get("items", []):
        if item["node_id"] in listed:
            repeated += 1
            continue
        listed.add(item["node_id"])
        if not any((item["id"], page) in cited for page in item.get("pages", [])):
            omitted += 1
            continue
        entry = {"title": titles.get(item["id"], item["id"]), "pages": item.get("pages", [])}
        if item.get("kind") in ("table", "table_card"):
            entry["kind"] = item["kind"]
        if item.get("path"):
            entry["path"] = full_path(item["path"], content.get("paths", {}))
        items.append(entry | {"node_id": item["node_id"], "citation": item["citation"]})
    experiences = []
    for item in content.get("experiences", []):
        if item["id"] in listed:
            repeated += 1
            continue
        listed.add(item["id"])
        experiences.append({"tags": item.get("tags", []), "citation": item["citation"]})
    result = {"compacted": COMPACT_NOTE, "items": items, "experiences": experiences}
    if forms := content.get("forms"):
        result["forms"] = [{"name": form["name"], "title": form["title"], "citation": form["citation"]}
                           for form in forms]
    if omitted:
        result["omitted"] = f"另有 {omitted} 条命中未被回答引用，已省略"
    if repeated:
        result["repeated"] = f"另有 {repeated} 条与本轮前面的结果相同"
    return result


def compact_table(content):
    table = content.get("table", {})
    rows = content.get("rows", [])
    pages = sorted({row["page"] for row in rows}) or table.get("header_pages", [])
    result = {"compacted": COMPACT_NOTE, "title": content.get("title", ""),
              "table": table.get("label", ""), "row_count": len(rows)}
    if pages:
        result["citation"] = f"/api/documents/{content.get('id')}#page={pages[0]}"
    return result


def compact_page(content):
    """看原页的压缩版：只留文件和各页出处，页面文字和图片都去掉。"""
    info = content[0]
    return {"compacted": COMPACT_NOTE.replace("重新检索", "重新检索或看原页"), "title": info["title"],
            "pages": [{"page": page["page"], "citation": page["citation"]} for page in info["pages"]]}


def compact_return(part, listed, cited):
    """压缩一次工具返回；多余的被跳过搜索返回 None，连同其调用一起去掉。"""
    if part.tool_name == "search_documents":
        return None if "skipped" in part.content else compact_search(part.content, listed, cited)
    if part.tool_name == "query_table":
        return compact_table(part.content)
    if part.tool_name == "read_page":
        return compact_page(part.content)
    return part.content


def is_rejected_answer(message, following):
    """被输出校验退回的回答：没有工具调用，紧跟的请求带重试反馈。"""
    return (isinstance(message, ModelResponse)
            and not any(isinstance(part, ToolCallPart) for part in message.parts)
            and isinstance(following, ModelRequest)
            and any(isinstance(part, RetryFeedbackPart) for part in following.parts))


def drop_rejected(turn):
    """去掉已结束轮次中被退回的回答及其重试反馈，避免模型在后续轮次里模仿；没有时原样返回。"""
    rejected = {index for index, message in enumerate(turn[:-1]) if is_rejected_answer(message, turn[index + 1])}
    if not rejected:
        return turn
    kept = []
    for index, message in enumerate(turn):
        if index in rejected:
            continue
        if index - 1 in rejected:
            parts = [part for part in message.parts if not isinstance(part, RetryFeedbackPart)]
            if not parts:
                continue
            message = replace(message, parts=parts)
        kept.append(message)
    return kept


def compact_turn(turn):
    """一轮压缩为：用户提问、按原顺序保留的工具调用（返回去掉正文）和最终回答。

    出处放在工具返回里而不是回答文本里，模型不会把它当成自己写过的回答去模仿。没有工具过程的轮次原样返回。
    保留下来的模型响应连同思考内容一起保留：Qwen4 的 preserve_thinking 要求历史思考随消息回传。"""
    turn = drop_rejected(turn)
    responses = [message for message in turn if isinstance(message, ModelResponse)]
    calls = {part.tool_call_id for message in responses for part in message.parts
             if isinstance(part, ToolCallPart)}
    if not calls or not responses:
        return turn
    final = responses[-1]
    answer = [part for part in final.parts if isinstance(part, TextPart)]
    cited = cited_pages("".join(part.content for part in answer))
    listed, returns = set(), {}
    for message in turn:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if (isinstance(part, ToolReturnPart) and part.outcome == "success"
                        and part.tool_call_id in calls):
                    content = compact_return(part, listed, cited)
                    if content is not None:
                        returns[part.tool_call_id] = replace(part, content=content)
    compacted = []
    for message in turn:
        if message is final:
            parts = [part for part in final.parts if isinstance(part, (ThinkingPart, TextPart))]
        elif isinstance(message, ModelResponse):
            parts = [part for part in message.parts if isinstance(part, ThinkingPart)
                     or (isinstance(part, ToolCallPart) and part.tool_call_id in returns)]
            if not any(isinstance(part, ToolCallPart) for part in parts):
                parts = []
        else:
            parts = [returns[part.tool_call_id] if isinstance(part, ToolReturnPart) else part
                     for part in message.parts
                     if isinstance(part, UserPromptPart)
                     or (isinstance(part, ToolReturnPart) and part.tool_call_id in returns)]
        if parts:
            compacted.append(replace(message, parts=parts))
    return compacted


def restore(content, latest, visible):
    """补回原文所在轮已被压缩的 reused 条目，并记录视图中带正文的片段。"""
    changed = False
    groups = {}
    for field, key in (("items", lambda item: item["node_id"]),
                       ("experiences", lambda item: ("experience", item["id"]))):
        items = []
        for item in content.get(field, []):
            mark = key(item)
            if item.get("reused") and "content" not in item and mark in latest:
                text = latest[mark]
                fragment = (mark, text) if field == "items" else (*mark, text)
                if fragment not in visible:
                    item = {k: v for k, v in item.items() if k != "reused"} | {"content": text}
                    changed = True
            if "content" in item:
                visible.add((mark, item["content"]) if field == "items" else (*mark, item["content"]))
            items.append(item)
        groups[field] = items
    return ({**content, **{field: items for field, items in groups.items() if field in content}}
            if changed else content)


def remember(content, latest):
    for item in content.get("items", []):
        if "content" in item:
            latest[item["node_id"]] = item["content"]
    for item in content.get("experiences", []):
        if "content" in item:
            latest[("experience", item["id"])] = item["content"]


def compact_view(messages, budget=None):
    budget = HISTORY_TOKEN_BUDGET if budget is None else budget
    prefix, turns = split_turns(messages)
    turns = [drop_rejected(turn) for turn in turns[:-1]] + turns[-1:]
    finished = turns[:-1]
    shown = list(finished)
    total = sum(estimate(turn) for turn in finished)
    for index, turn in enumerate(finished):
        if total <= budget:
            break
        shown[index] = compact_turn(turn)
        total += estimate(shown[index]) - estimate(turn)
    view, fragments, cards, latest = [], set(), set(), {}
    for raw, kept in zip([prefix, *turns], [prefix, *shown, *turns[-1:]]):
        if kept is not raw:
            for message in raw:
                for part in message.parts:
                    if is_search_return(part):
                        remember(part.content, latest)
            view.extend(kept)
            continue
        for message in raw:
            parts = []
            for part in message.parts:
                if is_search_return(part):
                    content = restore(part.content, latest, fragments)
                    remember(part.content, latest)
                    cards.update(card["id"] for card in part.content.get("rule_cards", []))
                    if content is not part.content:
                        part = replace(part, content=content)
                parts.append(part)
            changed = any(new is not old for new, old in zip(parts, message.parts))
            view.append(replace(message, parts=parts) if changed else message)
    return View(view, fragments, cards)


@dataclass
class CompactHistory(AbstractCapability):
    """每次请求模型前换成压缩视图，并只保留最近几张图片；不改运行历史，数据库保持原文。"""

    async def prepare_model_request(self, ctx, request_context):
        request_context.messages = limit_images(compact_view(request_context.messages).messages)
        return request_context
