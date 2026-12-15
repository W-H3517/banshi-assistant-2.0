"""看原页：按页从库里的原 PDF 取内容给模型。

普通文字页给该页全部文字；填表模板页、扫描页、含表格的页给当场渲染的整页图片（不预先导出、不存库）。
"""

import asyncio
import io

import pypdfium2 as pdfium
from pydantic_ai.messages import BinaryContent
from sqlalchemy import select

from ..db import Document, DocumentIndex
from ..images import JPEG_QUALITY, MAX_EDGE
from ..parsing.ocr import PDFIUM_LOCK

MAX_PAGES_PER_READ = 3  # 一次最多看几页
PAGE_IMAGE_PREFIX = "page-"  # 页面图的 identifier 前缀，保存历史时据此换成文字占位
QUOTA_NOTE = "本轮图片名额已用完，这一页没有发送图片。"
NO_IMAGE_NOTE = "当前模型不支持看图片，这一页没有发送图片；请提示用户点引用链接核对原页。"


def render_pages(raw, numbers):
    """把指定页渲染成长边 MAX_EDGE 的 JPEG。"""
    images = {}
    with PDFIUM_LOCK, pdfium.PdfDocument(raw) as document:
        for number in numbers:
            page = document[number - 1]
            width, height = page.get_size()
            bitmap = page.render(scale=MAX_EDGE / max(width, height))
            image = bitmap.to_pil().convert("RGB")
            bitmap.close()
            page.close()
            output = io.BytesIO()
            image.save(output, "JPEG", quality=JPEG_QUALITY, optimize=True)
            images[number] = output.getvalue()
    return images


def page_image_id(document_id, number):
    return f"{PAGE_IMAGE_PREFIX}{document_id}-{number}"


class Pages:
    async def read_pages(self, document_id, numbers, want_image=False, image_quota=0, skip_note=QUOTA_NOTE):
        """返回 (说明, 页面图列表)。image_quota 是本轮还能发给模型的图片张数，超出的图片页不渲染，附 skip_note。"""
        numbers = list(dict.fromkeys(numbers))
        if not 1 <= len(numbers) <= MAX_PAGES_PER_READ:
            raise ValueError(f"一次看 1 到 {MAX_PAGES_PER_READ} 页")
        async with self.db.sessions() as session:
            row = (await session.execute(
                select(Document.title, DocumentIndex.meta, DocumentIndex.blocks)
                .join(DocumentIndex, DocumentIndex.document_id == Document.id)
                .where(Document.id == document_id))).first()
        if row is None:
            raise ValueError("文件不存在，document_id 要用检索结果里的 id")
        total = len(row.meta["pages"])
        if bad := [n for n in numbers if not 1 <= n <= total]:
            raise ValueError(f"第 {'、'.join(map(str, bad))} 页不存在，该文件共 {total} 页")
        scanned = set(row.meta["ocr_pages"])
        templates = await self.template_pages(document_id)
        result, render = [], []
        for number in numbers:
            blocks = row.blocks[number - 1]
            entry = {"page": number, "citation": f"/api/documents/{document_id}#page={number}"}
            if number in templates:
                reason = "填表模板"
            elif number in scanned:
                reason = "扫描页"
            elif any(block["kind"] == "table" for block in blocks):
                reason = "含表格"
            elif want_image:
                reason = "按要求看图"
            else:
                entry |= {"mode": "text", "content": "\n".join(block["text"] for block in blocks)}
                result.append(entry)
                continue
            if len(render) >= image_quota:
                entry |= {"mode": "skipped", "note": skip_note}
            else:
                entry |= {"mode": "image", "reason": reason}
                render.append(number)
            result.append(entry)
        images = []
        if render:
            async with self.db.sessions() as session:
                raw = await session.scalar(select(Document.original).where(Document.id == document_id))
            rendered = await asyncio.to_thread(render_pages, raw, render)
            images = [BinaryContent(rendered[n], media_type="image/jpeg",
                                    identifier=page_image_id(document_id, n)) for n in render]
        return {"id": document_id, "title": row.title, "pages": result}, images


def is_page_image(item):
    return isinstance(item, BinaryContent) and (item.identifier or "").startswith(PAGE_IMAGE_PREFIX)


def without_page_images(content):
    """看原页的返回去掉页面图，换成一行说明；页面图只在当轮发给模型，不存进历史。"""
    return [f"[第 {item.identifier.rsplit('-', 1)[1]} 页的原页图片只在当轮发送，未保存；需要时重新调用 read_page]"
            if is_page_image(item) else item for item in content]
