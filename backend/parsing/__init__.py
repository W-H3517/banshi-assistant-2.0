"""PDF 解析：页面块 → 版面识别 → 连续段落 → 逻辑表。只依赖原文件，不涉及索引。"""

from .layout import classify_layout
from .pages import MAX_FILE_BYTES, MAX_PAGES, InvalidPDF, extract_pages
from .sections import assemble_document
from .tables import build_tables

__all__ = ["MAX_FILE_BYTES", "MAX_PAGES", "InvalidPDF", "parse_pdf"]


def parse_pdf(raw, ocr=None, max_pages=MAX_PAGES):
    """ocr 为本进程的 LocalOCR 或多进程的 ParsePool；None 时只解析文字页，遇到扫描页报错。"""
    pages = ocr.extract_pages(raw, max_pages) if ocr else extract_pages(raw, None, max_pages)
    parsed = assemble_document(pages, classify_layout(pages))
    parsed["tables"] = build_tables(parsed["sections"])
    return parsed
