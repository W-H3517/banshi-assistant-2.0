"""发给模型的上下文视图：已结束轮次超出预算时，把工具过程换成检索出处列表。

数据库与运行历史保留原文，只在每次请求模型前生成视图。"""

import json
from dataclasses import dataclass, replace
from typing import NamedTuple

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

# 本地模型单次上下文 65536；已结束轮次的估算上限，其余留给当前轮工具结果（实测单轮可达约 24k）和输出。
CONTEXT_WINDOW = 65536
HISTORY_TOKEN_BUDGET = 24000
# 按远程会话实测，消息内容每字符约 0.55 token，取保守值。
TOKENS_PER_CHAR = 0.6
COMPACT_HEADER = "【系统压缩的检索记录：原文已省略，需要原文时按 node_id 限定重新检索】"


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


def describe(call, part, listed):
    """一次工具调用的出处条目；跳过的多余搜索返回 None。listed 是本轮已列出的出处，不重复列。"""
    args = call.args_as_dict() if call else {}
    content = part.content
    if part.tool_name == "search_documents":
        if "skipped" in content:
            return None
        titles = content.get("documents", {})
        scope = []
        if args.get("document_id"):
            scope.append("限定文件：" + titles.get(args["document_id"], args["document_id"]))
        if args.get("node_id"):
            scope.append("限定节点：" + args["node_id"])
        line = "检索 " + json.dumps(args.get("queries", content.get("queries", [])), ensure_ascii=False)
        lines = [line + (f"（{'；'.join(scope)}）" if scope else "")]
        repeated = 0
        for item in content.get("items", []):
            if item["node_id"] in listed:
                repeated += 1
                continue
            listed.add(item["node_id"])
            pages = "、".join(str(page) for page in item.get("pages", []))
            fields = [titles.get(item["id"], item["id"]), f"第{pages}页"]
            if item.get("kind") in ("table", "table_card"):
                fields.append("表格")
            if item.get("path"):
                fields.append(full_path(item["path"], content.get("paths", {})))
            fields += [f"node_id={item['node_id']}", f"citation={item['citation']}"]
            lines.append("   - " + " ".join(fields))
        for item in content.get("experiences", []):
            if item["id"] in listed:
                repeated += 1
                continue
            listed.add(item["id"])
            lines.append(f"   - 某同事的经验（{'、'.join(item.get('tags', []))}） citation={item['citation']}")
        if repeated:
            lines.append(f"   - 另有 {repeated} 条与上面已列出处相同")
        elif not content.get("items") and not content.get("experiences"):
            lines.append("   - 无命中")
        return "\n".join(lines)
    if part.tool_name == "query_table":
        table = content.get("table", {})
        rows = content.get("rows", [])
        pages = sorted({row["page"] for row in rows}) or table.get("header_pages", [])
        line = (f"查表 {content.get('title', '')}《{table.get('label', '')}》 "
                f"table_id={args.get('table_id', table.get('node_id', ''))}")
        if args.get("keywords"):
            line += " 关键词" + json.dumps(args["keywords"], ensure_ascii=False)
        line += f" → {len(rows)} 行"
        if pages:
            line += f" citation=/api/documents/{content.get('id')}#page={pages[0]}"
        return line
    if part.tool_name == "ask_question":
        return f"追问「{args.get('question', '')}」→ 用户回答「{content}」"
    return f"调用 {part.tool_name}"


def compact_turn(turn):
    """一轮压缩为：用户提问 + （出处列表 + 最终回答）。没有工具过程的轮次原样返回。"""
    calls = {part.tool_call_id: part for message in turn if isinstance(message, ModelResponse)
             for part in message.parts if isinstance(part, ToolCallPart)}
    listed = set()
    entries = [entry for message in turn if isinstance(message, ModelRequest)
               for part in message.parts if isinstance(part, ToolReturnPart)
               if (entry := describe(calls.get(part.tool_call_id), part, listed))]
    responses = [message for message in turn if isinstance(message, ModelResponse)]
    if not calls or not responses:
        return turn
    listing = "\n".join([COMPACT_HEADER] + [f"{index}. {entry}" for index, entry in enumerate(entries, 1)])
    final = responses[-1]
    answer = [part for part in final.parts if isinstance(part, TextPart)]
    question = replace(turn[0], parts=[part for part in turn[0].parts if isinstance(part, UserPromptPart)])
    return [question, replace(final, parts=[TextPart(listing), *answer])]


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
    """每次请求模型前换成压缩视图；不改运行历史，数据库保持原文。"""

    async def prepare_model_request(self, ctx, request_context):
        request_context.messages = compact_view(request_context.messages).messages
        return request_context
