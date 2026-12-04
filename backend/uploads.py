"""制度批量上传：一次提交多份 PDF，后台逐份解析入库，记录每份的结果。

批次只保存在内存中：服务重启后记录清空，尚未解析的文件不会入库，需要重新上传。
"""

import asyncio
import logging
from collections import OrderedDict
from pathlib import Path
from uuid import uuid4

from .db import now
from .knowledge import DuplicateDocument
from .parsing import MAX_FILE_BYTES, InvalidPDF
from .parsing.ocr import OCRUnavailable

logger = logging.getLogger(__name__)
MAX_BATCH_FILES = 50
KEEP_BATCHES = 20


def upload_failure(exc):
    """上传失败的 HTTP 状态码和给管理员看的原因；未知异常记日志后给笼统说明。"""
    if isinstance(exc, DuplicateDocument):
        return 409, str(exc)
    if isinstance(exc, InvalidPDF):
        return 422, str(exc)
    if isinstance(exc, OCRUnavailable):
        return 503, f"{exc}；文件未入库"
    logger.error("PDF 索引失败，上传未提交", exc_info=exc)
    return 503, "PDF 解析或索引失败，文件未入库，请稍后重试"


def check_file(filename, raw):
    """单份文件的前置校验；返回失败原因，通过时返回 None。"""
    if not filename.lower().endswith(".pdf"):
        return 422, "请上传 .pdf 制度文件"
    if len(raw) > MAX_FILE_BYTES:
        return 413, "单份 PDF 不能超过 20 MB"
    return None


def clean_name(name):
    return Path((name or "").replace("\\", "/")).name


class UploadQueue:
    def __init__(self, knowledge):
        self.knowledge = knowledge
        self.batches = OrderedDict()
        self.pending = asyncio.Queue()
        self.worker = asyncio.create_task(self.run())

    async def close(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)

    def submit(self, files, user_id):
        """files 为 (文件名, 内容) 列表；校验不通过的直接记为失败，其余排队解析。"""
        batch = {"id": str(uuid4()), "created_at": now(), "items": []}
        for filename, raw in files:
            item = {"filename": filename, "status": "queued", "message": "", "document": None}
            failure = check_file(filename, raw)
            if failure:
                item.update(status="failed", message=failure[1])
            else:
                self.pending.put_nowait((item, raw, user_id))
            batch["items"].append(item)
        self.batches[batch["id"]] = batch
        while len(self.batches) > KEEP_BATCHES:
            self.batches.popitem(last=False)
        return batch

    def cancel_pending(self, reason):
        """丢弃尚未开始解析的文件（如测试数据重置时）。"""
        while not self.pending.empty():
            item, _, _ = self.pending.get_nowait()
            item.update(status="failed", message=reason)

    async def run(self):
        while True:
            item, raw, user_id = await self.pending.get()
            item["status"] = "parsing"
            try:
                document = await self.knowledge.upload(item["filename"], raw, user_id)
            except Exception as exc:  # noqa: BLE001 - 单份失败不影响后续文件
                item.update(status="failed", message=upload_failure(exc)[1])
            else:
                item.update(status="done", document=document)
            del raw


def public_batch(batch):
    items = batch["items"]
    counts = {status: sum(item["status"] == status for item in items)
              for status in ("queued", "parsing", "done", "failed")}
    return {**batch, **counts, "total": len(items),
            "finished": counts["queued"] + counts["parsing"] == 0}
