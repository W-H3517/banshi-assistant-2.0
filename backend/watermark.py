"""给员工查看的制度原文 PDF 实时盖上本人姓名、账号和查看时间的水印。"""

from __future__ import annotations

import io
from datetime import datetime

from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib.colors import Color
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

# Adobe 标准中文字体，不需要随 PDF 嵌入字体文件，阅读器用系统宋体/黑体显示。
FONT = "STSong-Light"
pdfmetrics.registerFont(UnicodeCIDFont(FONT))
FONT_SIZE = 14
# 斜排文字的行距和同一行两条水印的间距（PDF 点）。
ROW_GAP = 160
COLUMN_GAP = 120
INK = Color(0.45, 0.45, 0.45, alpha=0.16)


def watermark_text(name: str, username: str, now: datetime) -> str:
    return f"{name} {username} {now:%Y-%m-%d %H:%M}"


def _overlay(width: float, height: float, text: str) -> bytes:
    """一页大小的透明水印层：文字旋转 30° 铺满整页。"""
    buffer = io.BytesIO()
    sheet = canvas.Canvas(buffer, pagesize=(width, height))
    sheet.setFillColor(INK)
    sheet.setFont(FONT, FONT_SIZE)
    step = pdfmetrics.stringWidth(text, FONT, FONT_SIZE) + COLUMN_GAP
    sheet.translate(width / 2, height / 2)
    sheet.rotate(30)
    reach = (width ** 2 + height ** 2) ** 0.5 / 2 + step
    row, y = 0, -reach
    while y <= reach:
        # 隔行错开半条，避免竖向对齐成一列。
        x = -reach - (step / 2 if row % 2 else 0)
        while x <= reach:
            sheet.drawString(x, y, text)
            x += step
        y += ROW_GAP
        row += 1
    sheet.save()
    return buffer.getvalue()


def stamp(raw: bytes, text: str) -> bytes:
    """返回每页都盖上水印的新 PDF；同尺寸的页共用一个水印层。"""
    reader = PdfReader(io.BytesIO(raw))
    writer = PdfWriter(clone_from=reader)
    layers: dict[tuple[float, float], object] = {}
    for page in writer.pages:
        box = page.mediabox
        size = (float(box.width), float(box.height))
        if size not in layers:
            layers[size] = PdfReader(io.BytesIO(_overlay(*size, text))).pages[0]
        page.merge_transformed_page(
            layers[size], Transformation().translate(float(box.left), float(box.bottom)), over=True,
        )
        # 水印层合进每页的内容流，不压缩时每页多出十几 KB。
        page.compress_content_streams()
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()
