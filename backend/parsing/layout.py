"""基于页面来源识别文档标题、封面信息和文末落款。"""

import re
from statistics import median

from .markers import PAGE_NUMBER

DATE = re.compile(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月")
SIGNATURE_LINES = 3  # 落款最多几行（署名、成文日期，可能多一个署名）


def mark_positional_signatures(page):
    """按版面位置认落款，不看文字：紧跟以句号结束的正文之后、1～3 行短行都在页面右半边且上下居中对齐、
    右边界接近正文右边界，其后本页是大片空白（超过 3 行高）或已无正文。原页保留、不进正文。"""
    blocks = [b for b in page["blocks"] if b["kind"] == "text" and b.get("bbox")
              and not (b["edge"] and (PAGE_NUMBER.fullmatch(b["text"].strip())
                                      or b["text"].strip() == str(page["number"])))]
    if len(blocks) < 2:
        return
    line = median(b["bbox"][3] - b["bbox"][1] for b in blocks)
    lefts, rights = sorted(b["bbox"][0] for b in blocks), sorted(b["bbox"][2] for b in blocks)
    body_left, body_right = lefts[len(lefts) // 5], rights[len(rights) * 4 // 5]
    middle = page["view_box"][0] + page["width"] / 2

    def right_short(b):
        x0, _, x1, _ = b["bbox"]
        return (x0 > middle and x1 - x0 < (body_right - body_left) / 2
                and x1 > body_right - (body_right - body_left) / 4)

    for start in range(1, len(blocks)):
        if not blocks[start - 1]["text"].rstrip().endswith(("。", "！", "？")):
            continue
        group = []
        for b in blocks[start:start + SIGNATURE_LINES]:
            if not right_short(b):
                break
            group.append(b)
        if not group:
            continue
        centers = [(b["bbox"][0] + b["bbox"][2]) / 2 for b in group]
        if max(centers) - min(centers) > line * 4:
            continue
        after = blocks[start + len(group):]
        if after and after[0]["bbox"][1] - group[-1]["bbox"][3] <= line * 3:
            continue
        for b in group:
            b.update(kind="signature", excluded_reason="正文末尾右侧落款（按版面位置），原页保留")
        return


def classify_layout(pages, title=""):
    first = [b for b in pages[0]["blocks"] if b["kind"] == "text"]
    native_sizes = [b["font_size"] for p in pages for b in p["blocks"] if b.get("font_size")]
    body_size = median(native_sizes) if native_sizes else 0
    candidates = []
    if first and body_size:
        largest = max(b.get("font_size", 0) for b in first)
        if largest > body_size * 1.2:
            candidates = [b for b in first if b.get("font_size", 0) >= largest * .9
                          and not re.search(r"[。！？?]|^第.+[章节条]", b["text"])]
    if candidates:
        title = "".join(b["text"] for b in candidates)
        for b in candidates:
            b["kind"] = "document_title"
        # 无正文编号和句子、且存在封面日期的独立封面，其余文字保留为封面信息。
        cover = (any(DATE.search(b["text"]) for b in first)
                 and not any(re.search(r"[。！？?]|^第.+[章节条]|^\d+[.．、]", b["text"]) for b in first))
        if cover:
            for b in first:
                if b not in candidates:
                    b.update(kind="cover_info", excluded_reason="封面机构、出版信息，原页保留")
    if not title and first:
        title = first[0]["text"] if not re.search(r"[。！？?]$", first[0]["text"]) else ""
    # 只检查文档末尾；右对齐本身不构成落款证据。
    last = pages[-1]
    text_blocks = [b for b in last["blocks"] if b["kind"] == "text"]
    closing = next((i for i, b in enumerate(text_blocks) if re.fullmatch(r"特此通知[。.]?", b["text"].strip())), None)
    if closing is not None:
        for b in text_blocks[closing:]:
            b.update(kind="signature", excluded_reason="文末结束语及落款，原页保留")
    elif any(DATE.search(b["text"]) for b in text_blocks[-3:]):
        for b in reversed(text_blocks[-3:]):
            box = b.get("bbox")
            if not box or box[0] < last["view_box"][0] + last["width"] * .5 or len(b["text"]) > 50:
                break
            if DATE.search(b["text"]) or re.search(r"(?:处|局|院|部|委员会)$", b["text"].strip()):
                b.update(kind="signature", excluded_reason="文末右侧署名/日期，原页保留")
            else:
                break
    for page in pages:
        mark_positional_signatures(page)
    return title
