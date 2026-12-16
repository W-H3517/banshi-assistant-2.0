"""把页面块组装成连续段落：剔除页边与目录，条款、问答跨页不断开，并记录边界证据。"""

import re
from collections import Counter

from .markers import (
    ANNEX,
    ARTICLE,
    EFFECT_START,
    PAGE_NUMBER,
    TOC_ENTRY,
    article_label,
    article_number,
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
            if block["edge"] and (PAGE_NUMBER.fullmatch(text) or text == str(page["number"])):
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


def left_margins(pages):
    """每页正文左边界（取第 20 百分位），用于判断首行缩进。"""
    margins = {}
    for page in pages:
        xs = sorted(block["bbox"][0] for block in page["blocks"]
                    if block["kind"] == "text" and block.get("bbox")
                    and not block.get("excluded_reason"))
        margins[page["number"]] = xs[len(xs) // 5] if xs else None
    return margins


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
    blocks, removed = exclude_blocks(pages)
    margins = left_margins(pages)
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

    def separator_for(text):
        previous = current["content"]
        if not previous:
            return ""
        if previous[-1] in "。！？；?" or re.match(r"^[（(][一二三四五六七八九十\d]+[）)]", text):
            return "\n\n"
        if previous[-1].isascii() and text[0].isascii():
            return " "
        return ""

    last_article = None  # 上一个正式条款的条号

    def article_start(block):
        """行首“第…条”是否新条款：条号接着上一条递增、从第一条重新编号（如附件里的另一份制度）或本行首行缩进；
        否则是正文里折行到行首的条文引用（如第八十条后的“第九条”）。"""
        number = article_number(block["text"])
        if number is None:
            return False
        return last_article is None or number in (last_article + 1, 1) or indented(block)

    def structural(block, text):
        return (block["kind"] in ("table", "document_title", "annex_note")
                or (bool(title) and "".join(text.split()) == "".join(title.split()))
                or heading_level(text) in (0, 1, 2)
                or article_start(block)
                or EFFECT_START.search(text) or re.match(r"^附件\s*[:：]", text))

    def same_row(a, b):
        """两块在同一页、竖直方向重叠过半，即原文同一行。"""
        if a["page"] != b["page"] or not a.get("bbox") or not b.get("bbox"):
            return False
        overlap = min(a["bbox"][3], b["bbox"][3]) - max(a["bbox"][1], b["bbox"][1])
        return overlap > min(a["bbox"][3] - a["bbox"][1], b["bbox"][3] - b["bbox"][1]) / 2

    def title_line(block):
        """附件标识后的标题行：短、不成句、无编号，且不是条款、章节等结构标记。"""
        text = block["text"]
        return (block["kind"] == "text" and len(text) <= 40
                and not re.search(r"[。！？；;：:，,]", text)
                and not item_marker(text) and not structural(block, text))

    def annex_list(block):
        """附件说明“附件：1.××”：记下首个附件序号的左边位置，后续附件逐行列出、序号与它对齐（GB/T 9704 7.3.4）。"""
        match = re.match(r"^附件\s*[:：]\s*(\d+)[.．、]", block["text"])
        if not match or int(match[1]) != 1:
            return None
        box = block.get("boxes", [None] * len(block["text"]))[match.start(1)]
        return {"left": box[0], "next": 2, "page": block["page"]} if box else None

    def annex_list_item(block):
        """附件说明的下一项：序号接着往下数，左边与“1.”对齐（相差不超过一个字宽）。"""
        listed, marker = current["annex_list"], item_marker(block["text"])
        return (marker is not None and marker[0] == 2 and marker[1] == listed["next"]
                and block["page"] == listed["page"] and block.get("bbox")
                and abs(block["bbox"][0] - listed["left"]) <= block["bbox"][3] - block["bbox"][1])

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
                            and heading_level(current["content"]) is not None)
                append(block, "\n" if subtitle else separator_for(text))
                continue
            listing = None
        if (marker and marker[1] == 1 and current is not None and not structural(block, text)
                and len(current["content"]) <= CAP_LIMIT
                and (ARTICLE.match(current["content"])
                     # 普通段落的冒号帽句；首项本身像小标题（如通知里的“一、规范出行”）时不算分点。
                     or current["kind"] == "text" and current["content"].rstrip().endswith(CAP_END)
                     and heading_level(text) is None)):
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
        elif block["kind"] == "annex_note":
            # 落款下的附注（如联系人及电话）单独一段，不并进前面的附件说明，也不接后文。
            if current is None or not current.get("note"):
                begin("附注", "text")
                current["note"] = True
            append(block)
        elif ANNEX.fullmatch(text) and not (index + 1 < len(blocks)
                                            and same_row(block, blocks[index + 1])):
            # 附件标识单独成行：附件正文开头，随后的附件标题并入，合成一个附件标题。
            # OCR 可能把同一行的“附件：”和“1.××表”拆成两块，同一行的仍按附件说明处理。
            begin(text, "heading")
            current["annex"] = True
            append(block)
        elif re.match(r"^附件\s*[:：]", text):
            begin("附件目录", "text")
            append(block)
            current["annex_list"] = annex_list(block)
        elif current is not None and current.get("annex_list") and annex_list_item(block):
            current["annex_list"]["next"] += 1
            append(block, "\n")
        elif current is not None and current.get("annex") and title_line(block):
            append(block, " " if len(current["source_spans"]) == 1 else "")
        elif heading_level(text) is not None:
            begin(text, "heading")
            append(block)
        elif (label := article_label(text)) and (not ARTICLE.match(text) or article_start(block)):
            if ARTICLE.match(text):
                last_article = article_number(text)
            begin(label, "article")
            append(block)
        elif EFFECT_START.search(text):
            begin("效力与执行规定", "effect")
            append(block)
        else:
            indent = indented(block)
            if current is None or current["kind"] in ("heading", "document_title", "item") or current.get("note") or (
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
