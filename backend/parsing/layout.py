"""基于页面来源识别文档标题、封面信息和文末落款。"""

import re
from statistics import median

from .markers import PAGE_NUMBER

DATE = re.compile(r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月")
SIGNATURE_LINES = 3  # 落款最多几行（署名、成文日期，可能多一个署名）


# 附件说明：正文之后、落款之前，“附件：”后同一行紧跟附件名称（GB/T 9704 7.3.4）。
ANNEX_NOTE = re.compile(r"^附件\s*\d*\s*[:：]\s*\S")
ANNEX_NOTE_LINES = 10  # 附件说明最多几行（多个附件逐行列出）
# 附注：成文日期下一行、居左空二字、加圆括号（GB/T 9704 7.3.7），如“（联系人及电话：…）”。
NOTE_LINES = 2


def mark_positional_signatures(page):
    """按公文版式和版面位置认落款：正文（以句号结束）或其后的附件说明之后，1～3 行短行都在页面右半边且
    上下居中对齐、右边界接近正文右边界；其后本页是大片空白（超过 3 行高）、已无正文，或只有成文日期下的
    附注（左侧、加圆括号）再接空白。落款原页保留、不进正文；附注标为单独一段，不与附件说明拼在一起。
    印章上的字已按颜色另行标出，不在这里的文字块里。"""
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

    def sentence_end(b):
        return b["text"].rstrip().endswith(("。", "！", "？"))

    def after_body(start):
        """落款前一行是正文末句；或前面是紧跟正文末句、靠左排的附件说明。"""
        if sentence_end(blocks[start - 1]):
            return True
        for j in range(start - 1, max(start - 1 - ANNEX_NOTE_LINES, 0), -1):
            if blocks[j]["bbox"][0] >= middle:
                return False
            if ANNEX_NOTE.match(blocks[j]["text"].strip()):
                return sentence_end(blocks[j - 1])
        return False

    def annex_notes(after, last):
        """落款下方紧接的附注：靠左、整体加圆括号，至多 2 行。"""
        for count in range(min(NOTE_LINES, len(after)), 0, -1):
            notes = after[:count]
            text = "".join(b["text"].strip() for b in notes)
            if (all(b["bbox"][0] < middle for b in notes)
                    and notes[0]["bbox"][1] - last["bbox"][3] <= line * 3
                    and text[:1] in "（(" and text[-1:] in "）)"):
                return notes
        return []

    for start in range(1, len(blocks)):
        if not after_body(start):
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
        notes = annex_notes(after, group[-1])
        rest, last = after[len(notes):], (notes or group)[-1]
        if rest and rest[0]["bbox"][1] - last["bbox"][3] <= line * 3:
            continue
        for b in group:
            b.update(kind="signature", excluded_reason="正文末尾右侧落款（按版面位置），原页保留")
        for b in notes:
            b["kind"] = "annex_note"
        return


def text_size(block):
    """字号：文字页取字号；扫描页没有字号，取 OCR 行高（字高）代替。"""
    if block.get("font_size"):
        return block["font_size"]
    if block.get("method") == "ocr" and block.get("bbox"):
        return block["bbox"][3] - block["bbox"][1]
    return 0


def centered(block, page):
    """行在页面上左右居中：行中点离页面中线不超过两个字高。"""
    x0, _, x1, _ = block["bbox"]
    middle = page["view_box"][0] + page["width"] / 2
    return abs((x0 + x1) / 2 - middle) <= text_size(block) * 2


def title_note(block, title_lines, page):
    """标题题注：紧贴标题正下方、左右居中、整行加圆括号，如“（2023年修订）”。"""
    text = block["text"].strip()
    last = title_lines[-1]
    return (block.get("bbox") and text[:1] in "（(" and text[-1:] in "）)"
            and centered(block, page)
            and block["bbox"][1] - last["bbox"][3] <= text_size(last))


def classify_layout(pages, title=""):
    first = [b for b in pages[0]["blocks"] if b["kind"] == "text"]
    # 正文字号：首页是扫描页就按各扫描页 OCR 行高算，否则按文字页字号算。
    method = first[0]["method"] if first else None
    sizes = [text_size(b) for p in pages for b in p["blocks"]
             if b["kind"] in ("text", "footnote") and b.get("method") == method and text_size(b)]
    body_size = median(sizes) if sizes else 0
    candidates = []
    if first and body_size:
        largest = max(text_size(b) for b in first)
        if largest > body_size * 1.2:
            # 标题：首页字明显大于正文、左右居中的行，可分多行（GB/T 9704 7.3.1）。
            candidates = [b for b in first if text_size(b) >= largest * .9
                          and text_size(b) > body_size * 1.2
                          and (method != "ocr" or centered(b, pages[0]))
                          and not re.search(r"[。！？?]|^第.+[章节条]", b["text"])]
    if candidates:
        title = "".join(b["text"] for b in candidates)
        rest = first[first.index(candidates[-1]) + 1:]
        notes = rest[:1] if rest and title_note(rest[0], candidates, pages[0]) else []
        for b in candidates + notes:
            b["kind"] = "document_title"
        # 无正文编号和句子、且存在封面日期的独立封面，其余文字保留为封面信息。
        cover = (any(DATE.search(b["text"]) for b in first)
                 and not any(re.search(r"[。！？?]|^第.+[章节条]|^\d+[.．、]", b["text"]) for b in first))
        if cover:
            for b in first:
                if b not in candidates and b not in notes:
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
