"""基于页面来源识别文档标题、封面信息和文末落款。"""

import re
from statistics import median

from .markers import PAGE_NUMBER

DATE = re.compile(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月")
FULL_DATE = re.compile(r"^(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日$")


def mark_signature(page, date):
    """页尾右侧的成文日期及其上方的发文机关署名标为落款，原页保留、不进正文。"""
    text_blocks = [b for b in page["blocks"] if b["kind"] == "text"
                   and not (b["edge"] and (PAGE_NUMBER.fullmatch(b["text"].strip())
                                           or b["text"].strip() == str(page["number"])))]
    if not any(date.search(b["text"].strip()) for b in text_blocks[-3:]):
        return
    for b in reversed(text_blocks[-3:]):
        box = b.get("bbox")
        if not box or box[0] < page["view_box"][0] + page["width"] * .5 or len(b["text"]) > 50:
            break
        if date.search(b["text"].strip()) or re.search(r"(?:处|局|院|部|委员会)$", b["text"].strip()):
            b.update(kind="signature", excluded_reason="文末右侧署名/日期，原页保留")
        else:
            break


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
    # 文档末尾：“特此通知”起或末尾右侧的署名、日期为落款；右对齐本身不构成落款证据。
    last = pages[-1]
    text_blocks = [b for b in last["blocks"] if b["kind"] == "text"]
    closing = next((i for i, b in enumerate(text_blocks) if re.fullmatch(r"特此通知[。.]?", b["text"].strip())), None)
    if closing is not None:
        for b in text_blocks[closing:]:
            b.update(kind="signature", excluded_reason="文末结束语及落款，原页保留")
    else:
        mark_signature(last, DATE)
    # 印发通知后接附件制度时，通知的落款在中间某页页尾：只认单独成行的完整成文日期（××××年×月×日）。
    for page in pages[:-1]:
        mark_signature(page, FULL_DATE)
    return title
