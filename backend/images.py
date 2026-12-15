"""用户提问附带的图片：校验、压缩为 JPEG，并限制发给模型的张数（含看原页的页面图）。

院内 vLLM（Qwen4）每个请求最多 5 张图片、请求体上限 50MB。前端已先压缩；这里统一再按同一上限处理，
保证每张不超过 MAX_EDGE 像素、编码后不超过约 3MB，5 张合计远低于请求体上限。"""

import base64
import binascii
import io
from dataclasses import replace
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic_ai.messages import BinaryContent, ModelRequest, ToolReturnPart, UserPromptPart

# 一次提问最多附带的图片数，也是每次请求模型时上下文里保留的图片数（服务端每请求上限 5 张）。
MAX_IMAGES = 5
# 上传的单张原图上限（解码后字节数）；前端压缩后通常只有几百 KB。
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# 长边上限：截图、单据上的小字仍清楚，单张约占 4000 视觉 token。
MAX_EDGE = 2048
MAX_PIXELS = 60_000_000  # 解码前拦截超大像素图，避免内存暴涨
JPEG_QUALITY = 85
ACCEPTED_FORMATS = {"JPEG", "PNG", "WEBP", "GIF", "BMP"}
# 已不随请求发送的旧图片在上下文里的占位说明。
DROPPED_NOTE = "[此处原有一张用户上传的图片，因上下文图片数量上限已不再随请求发送；需要时请用户重新上传]"


def decode_data_uri(value):
    header, _, payload = value.partition(",")
    if not header.startswith("data:image/") or ";base64" not in header or not payload:
        raise HTTPException(422, "图片格式不正确，请重新选择图片")
    if len(payload) * 3 // 4 > MAX_UPLOAD_BYTES:
        raise HTTPException(422, f"单张图片不能超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB")
    try:
        return base64.b64decode(payload, validate=True)
    except binascii.Error as error:
        raise HTTPException(422, "图片数据损坏，请重新选择图片") from error


def normalize(raw):
    """转为 RGB JPEG：按 EXIF 摆正方向，长边缩到 MAX_EDGE 以内，去掉元数据。"""
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in ACCEPTED_FORMATS:
                raise HTTPException(422, "只支持 JPG、PNG、WebP、GIF、BMP 图片")
            if image.width * image.height > MAX_PIXELS:
                raise HTTPException(422, "图片像素过大，请截取需要的部分后再上传")
            image = ImageOps.exif_transpose(image)
            if image.mode in ("RGBA", "LA", "P"):
                image = image.convert("RGBA")
                background = Image.new("RGB", image.size, "white")
                background.paste(image, mask=image.getchannel("A"))
                image = background
            image = image.convert("RGB")
            image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, "JPEG", quality=JPEG_QUALITY, optimize=True)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise HTTPException(422, "无法识别图片内容，请换一张图片") from error
    return output.getvalue()


def prepare_images(values):
    """请求里的 data URI 列表 → 发给模型的图片内容；identifier 用于界面回看。"""
    if len(values) > MAX_IMAGES:
        raise HTTPException(422, f"一次最多附带 {MAX_IMAGES} 张图片")
    return [BinaryContent(normalize(decode_data_uri(value)), media_type="image/jpeg",
                          identifier=f"img-{uuid4().hex[:16]}") for value in values]


def is_image(item):
    return isinstance(item, BinaryContent) and item.is_image


def find_image(messages, identifier):
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                    for item in part.content:
                        if is_image(item) and item.identifier == identifier:
                            return item
    return None


def may_hold_images(part):
    """可能带图片的部分：用户提问（用户上传的图）和工具返回（看原页的页面图）。"""
    return isinstance(part, UserPromptPart | ToolReturnPart) and isinstance(part.content, list)


def turn_image_count(messages):
    """本轮（最近一次用户提问起）已经在上下文里的图片张数；一轮内每次请求都会重发这些图片。"""
    count = 0
    for message in reversed(messages):
        if isinstance(message, ModelRequest):
            count += sum(1 for part in message.parts if may_hold_images(part)
                         for item in part.content if is_image(item))
            if any(isinstance(part, UserPromptPart) for part in message.parts):
                break
    return count


def limit_images(messages, keep=MAX_IMAGES):
    """只保留最近 keep 张图片随请求发送，更早的用户图片换成文字占位；没有超出时原样返回。

    看原页的页面图也计数：它们只出现在当轮，且看原页已按名额限量，所以被换掉的只会是早前轮次的用户图片。"""
    seen = 0
    result = []
    for message in reversed(messages):
        if isinstance(message, ModelRequest):
            parts = []
            for part in message.parts:
                if may_hold_images(part):
                    content = []
                    for item in reversed(part.content):
                        if is_image(item):
                            seen += 1
                            if seen > keep:
                                item = DROPPED_NOTE
                        content.append(item)
                    content.reverse()
                    if content != list(part.content):
                        part = replace(part, content=content)
                parts.append(part)
            if any(new is not old for new, old in zip(parts, message.parts)):
                message = replace(message, parts=parts)
        result.append(message)
    result.reverse()
    return result
