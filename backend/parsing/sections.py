"""把页面块组装成连续段落：剔除页边与目录，条款、问答跨页不断开，并记录边界证据。"""

import re
from collections import Counter

from .markers import (
    ARTICLE,
    EFFECT_START,
    PAGE_NUMBER,
    TOC_ENTRY,
    article_label,
    heading_level,
    item_marker,
)

SENTENCE_END = ("。", "！", "？")
ITEM_END = SENTENCE_END + ("；", ";")
CAP_END = ("：", ":")
CAP_LIMIT = 300  # 帽句超过该字数不成组，避免每个分点片段重复长帽句
EXPLICIT_START = ("article", "heading", "document_title", "table", "item")


def exclude_blocks(pages):
    """标出不进入正文的块（页码、重复页眉、目录、脚注及版面识别出的封面落款），返回其余块。"""
    edge_counts = Counter(text for page in pages for text in {
        block["text"].strip() for block in page["blocks"] if block["edge"]})
    kept, removed = [], []
    for page in pages:
        for block in page["blocks"]:
            text = block["text"].strip()
            reason = block.get("excluded_reason", "")
            if block["edge"] and PAGE_NUMBER.fullmatch(text):
                reason, block["kind"] = "页边页码", "page_number"
            elif block["edge"] and edge_counts[text] >= max(3, len(pages) * .6):
                reason, block["kind"] = "多页重复页边文字", "running_header"
            elif TOC_ENTRY.search(text):
                reason, block["kind"] = "目录导航，原页保留用于核验", "toc_entry"
            elif block["kind"] == "footnote":
                reason = "独立脚注，原页保留用于核验"
            if reason:
                block["excluded_reason"] = reason
                removed.append({"id": block["id"], "page": page["number"], "text": text,
                                "reason": reason})
            elif text:
                kept.append(block)
    return kept, removed


FOOTNOTE_START = re.compile(r"^(\d{1,2})\s*(\S.*)$")
# 正文里的脚注编号紧跟在汉字或右括号后，且后面不是年、元、条等量词。
FOOTNOTE_MARK = re.compile(r"(?<=[一-鿿）)])(\d{1,2})(?![\d.．年月日号条款项章节个人次天元万千百类期级倍岁周时])")


def inline_footnotes(pages):
    """把同页脚注写回正文编号处，如“限额内4，”改为“限额内〔注4：相关标准详见附录一。〕，”。

    脚注块仍按独立脚注排除，原页保留；插入的文字没有坐标。每条脚注只写回本页第一个对应编号。"""
    for page in pages:
        notes, last = {}, None
        for block in page["blocks"]:
            if block["kind"] != "footnote":
                continue
            if match := FOOTNOTE_START.match(block["text"].strip()):
                last = match[1]
                notes[last] = match[2]
            elif last:
                notes[last] += block["text"].strip()
        for block in page["blocks"]:
            if not notes or block["kind"] != "text":
                continue
            found = [(match.span(), notes.pop(match[1])) for match in FOOTNOTE_MARK.finditer(block["text"])
                     if match[1] in notes]
            for (start, end), note in reversed(found):
                text, boxes = block["text"], block.get("boxes", [None] * len(block["text"]))
                after = f"：{note}〕"
                block["text"] = text[:start] + "〔注" + text[start:end] + after + text[end:]
                block["boxes"] = (boxes[:start] + [None, None] + boxes[start:end]
                                  + [None] * len(after) + boxes[end:])


def left_margins(pages):
    """每页正文左边界（取第 20 百分位），用于判断首行缩进。"""
    margins = {}
    for page in pages:
        xs = sorted(block["bbox"][0] for block in page["blocks"]
                    if block["kind"] == "text" and block.get("bbox")
                    and not block.get("excluded_reason"))
        margins[page["number"]] = xs[len(xs) // 5] if xs else None
    return margins


def right_edges(pages):
    """每页正文右边界（取第 80 百分位），用于判断一行是否排满后折行。"""
    edges = {}
    for page in pages:
        xs = sorted(block["bbox"][2] for block in page["blocks"]
                    if block["kind"] == "text" and block.get("bbox")
                    and not block.get("excluded_reason"))
        edges[page["number"]] = xs[len(xs) * 4 // 5] if xs else None
    return edges


def judge_boundary(section):
    """结束边界只有显式结构标记才算确认；仅凭版面或文末截断的需核对原页。"""
    reasons = []
    if (section["end_boundary"] == "document_end"
            and not section["content"].rstrip().endswith(tuple("。！？.!?》）)"))):
        reasons.append("文档末尾没有明确正文结束标记")
    if section["end_boundary"] == "layout":
        reasons.append("仅依据版面分段，未见明确的下一条结构标记")
    if any(b - a > 1 for a, b in zip(section["pages"], section["pages"][1:])):
        reasons.append("正文跨越未纳入的页面，需核对原页")
    section["boundary_status"] = "uncertain" if reasons else "confirmed"
    section["boundary_reasons"] = reasons


def assemble_document(pages, title):
    inline_footnotes(pages)
    blocks, removed = exclude_blocks(pages)
    margins, rights = left_margins(pages), right_edges(pages)
    sections, current = [], None

    def finish(boundary):
        if current is not None:
            current["end_boundary"] = boundary

    def begin(label, kind, boundary="explicit_next_unit"):
        nonlocal current
        finish(boundary)
        current = {"id": len(sections) + 1, "title": label, "kind": kind, "content": "",
                   "source_spans": [], "end_boundary": "unknown",
                   "start_boundary": "explicit" if kind in EXPLICIT_START else "layout"}
        sections.append(current)

    def append(block, separator=""):
        text = block["text"]
        start = len(current["content"])
        current["content"] += separator + text
        current["source_spans"].append({
            "start": start, "end": len(current["content"]), "page": block["page"],
            "block_id": block["id"], "method": block["method"],
            "confidence": block["confidence"],
            "boxes": [None] * len(separator) + block.get("boxes", [None] * len(text))})

    def indented(block):
        left = margins[block["page"]]
        return bool(left is not None and block.get("bbox")
                    and block["bbox"][0] - left > block.get("font_size", 12) * 1.3)

    def full_line(block):
        """排满一行（扫描件的折行）：右端接近正文右边界。"""
        right, box = rights[block["page"]], block.get("bbox")
        if right is None or not box:
            return False
        return box[2] >= right - (block.get("font_size") or box[3] - box[1]) * 1.5

    def heading_of(block):
        """小标题层级；“（一）”“一、”开头但排满一行的是折行的正文（如“负责人出差，出”接“差申请”）。"""
        level = heading_level(block["text"])
        return None if level in (3, 4) and full_line(block) else level

    def separator_for(text):
        previous = current["content"]
        if not previous:
            return ""
        if previous[-1] in "。！？；?" or re.match(r"^[（(][一二三四五六七八九十\d]+[）)]", text):
            return "\n\n"
        if previous[-1].isascii() and text[0].isascii():
            return " "
        return ""

    def structural(block, text):
        return (block["kind"] in ("table", "document_title")
                or (bool(title) and "".join(text.split()) == "".join(title.split()))
                or heading_level(text) in (0, 1, 2) or ARTICLE.match(text)
                or EFFECT_START.search(text) or re.match(r"^附件\s*[:：]", text))

    def next_item_follows(index):
        """新段落（缩进或换页）之后是否还有本组的下一项：先遇到结构标记或同级/更高级编号即停。"""
        for block in blocks[index + 1:]:
            if structural(block, block["text"]):
                return False
            marker = item_marker(block["text"])
            if marker and marker[0] <= listing["level"]:
                return marker[0] == listing["level"] and marker[1] == listing["next"]
        return False

    # 帽句（“第…条”条文或以冒号结尾的段落）后从序号 1 开始、同一种编号连续递增的分点；只按最外一级切分。
    listing = None
    for index, block in enumerate(blocks):
        text = block["text"]
        marker = item_marker(text) if block["kind"] != "table" else None
        if listing:
            if marker and marker[0] == listing["level"] and marker[1] == listing["next"]:
                listing["next"] += 1
                begin(marker[2], "item")
                current["cap_id"] = listing["cap_id"]
                append(block)
                continue
            # 与普通段落相同：上一句已结束且本块缩进或换页时是新段落；其后没有本组下一项即结束分点组。
            new_paragraph = (indented(block)
                             or current["source_spans"][-1]["page"] != block["page"])
            ended = (structural(block, text) or (marker and marker[0] <= listing["level"])
                     or (new_paragraph and current["content"].endswith(ITEM_END)
                         and not next_item_follows(index)))
            if not ended:
                # 分点首行是小标题（如“（一）成立谈判小组”）时，其后正文另起一行。
                subtitle = (len(current["source_spans"]) == 1 and indented(block)
                            and heading_of(blocks[index - 1]) is not None)
                append(block, "\n" if subtitle else separator_for(text))
                continue
            listing = None
        if (marker and marker[1] == 1 and current is not None and not structural(block, text)
                and len(current["content"]) <= CAP_LIMIT
                and (ARTICLE.match(current["content"])
                     # 普通段落的冒号帽句；首项本身像小标题（如通知里的“一、规范出行”）时不算分点。
                     or current["kind"] == "text" and current["content"].rstrip().endswith(CAP_END)
                     and heading_of(block) is None)):
            listing = {"cap_id": current["id"], "level": marker[0], "next": 2}
            begin(marker[2], "item")
            current["cap_id"] = listing["cap_id"]
            append(block)
            continue
        is_title = bool(title) and "".join(text.split()) == "".join(title.split())
        if block["kind"] == "table":
            begin(f"表格（PDF 第 {block['page']} 页）", "table")
            current["table_data"] = block["table_data"]
            append(block)
            finish("table_grid")
            current = None
        elif is_title or block["kind"] == "document_title":
            if current is None or current["kind"] != "document_title":
                begin(title or text, "document_title")
            append(block)
        elif heading_of(block) is not None:
            begin(text, "heading")
            append(block)
        elif label := article_label(text):
            begin(label, "article")
            append(block)
        elif EFFECT_START.search(text):
            begin("效力与执行规定", "effect")
            append(block)
        elif re.match(r"^附件\s*[:：]", text):
            begin("附件目录", "text")
            append(block)
        else:
            indent = indented(block)
            if current is None or current["kind"] in ("heading", "document_title", "item") or (
                    current["kind"] == "text" and current["content"].endswith(SENTENCE_END)
                    and (indent or current["source_spans"][-1]["page"] != block["page"])):
                begin("说明 / 段落", "text", "paragraph_indent" if indent else "layout")
            append(block, separator_for(text))
    finish("document_end")
    for section in sections:
        section["pages"] = sorted({span["page"] for span in section["source_spans"]})
        judge_boundary(section)
    return {"sections": sections, "pages": pages, "removed_lines": removed,
            "document_title": title}
