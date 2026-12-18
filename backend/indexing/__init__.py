"""索引构建：解析结果 → 结构树与阅读单元 → 检索片段 → 规则卡。

流水线单向进行，后一步只读取前一步的结果。产出的快照按用途分块，
文字只在阅读单元中保存一份；逐字坐标仅用于计算高亮，不入库。
"""

from pathlib import Path

from ..parsing import MAX_PAGES, InvalidPDF, parse_pdf
from .chunks import build_chunks
from .kinds import document_kind
from .rules import build_rule_card
from .structure import build_structure

INDEX_VERSION = "cited-articles-v15"
# 当前程序还能直接使用的旧版索引。每次升级 INDEX_VERSION 时决定：只改了解析、切分规则，
# 快照和片段的字段及含义不变，就把上一版加进来（可兼容：启动只提示，管理员在知识库里逐步重建）；
# 字段或含义变了就清空（必须全量重建：启动拦下，停后端运行 backend.reindex）。
# v10 起节点 ID 格式未再变，v11～v14 只改了条款切分、落款、印章、图片区域、标题题注和附件说明的认定；
# v15 只改手册指南类的问句小标题，正式制度切分结果与 v14 相同。
COMPATIBLE_VERSIONS = frozenset({"short-ids-v10", "cited-articles-v11", "cited-articles-v12",
                                 "cited-articles-v13", "cited-articles-v14"})
OCR_WARNINGS = ["扫描识别的日期、数字和印章可能有误；高分不代表正确。",
                "扫描页按单栏恢复，扫描表格和多栏需核对原文；文字页保留表格网格。"]


def prepare_document(raw, filename, embeddings, ocr, max_pages=MAX_PAGES, kind=None):
    """kind 为库里设定的文件类型，为空时按文件名判断。"""
    kind = document_kind(kind, filename)
    parsed = parse_pdf(raw, ocr, max_pages)
    # 文件标题取上传文件名：扫描件识别出的首行常是“研究院”等版头，不便辨认重复文件。
    title = Path(filename).stem
    structure = build_structure(parsed["sections"], parsed["tables"], title, filename, kind)
    chunks = build_chunks(structure, parsed["tables"], parsed["pages"], title, embeddings)
    if not chunks:
        raise InvalidPDF("PDF 中只有标题或空白内容，没有可建立索引的正文")
    ocr_pages = [page["number"] for page in parsed["pages"] if page["ocr"]]
    blank_pages = [page["number"] for page in parsed["pages"] if page["ocr"] and not page["blocks"]]
    warnings = OCR_WARNINGS if ocr_pages else []
    if blank_pages:
        warnings = [*warnings, f"第 {'、'.join(map(str, blank_pages))} 页为空白扫描页，未识别到文字，已跳过。"]
    return title, {
        "version": INDEX_VERSION,
        "generation": structure["generation"],
        "meta": {"filename": filename, "kind": kind, "ocr_pages": ocr_pages,
                 "pages": [{key: page[key] for key in ("number", "width", "height")}
                           for page in parsed["pages"]],
                 "removed_line_count": len(parsed["removed_lines"]),
                 "warnings": warnings},
        "nodes": structure["nodes"],
        "units": [{**unit, "spans": [{key: span[key] for key in ("start", "end", "page")}
                                     for span in unit["spans"]]} for unit in structure["units"]],
        "tables": parsed["tables"],
        # 原页块供按页核验，包含被排除的页脚、脚注和落款。
        "blocks": [[{key: block[key] for key in ("id", "kind", "text", "excluded_reason")
                     if key in block} for block in page["blocks"]] for page in parsed["pages"]],
        "rules": build_rule_card(structure),
        "chunks": chunks,
    }
