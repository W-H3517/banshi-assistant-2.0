"""制度批量上传：先登记清单，浏览器再逐份上传，后台逐份解析入库
（PARSE_WORKERS 大于 1 时同时解析多份）。在知识库里选中重建索引也走同一个队列：
登记时就排队，用库里保存的原 PDF 重新解析，进度和上传批次一样查看。

批次和每份的状态存在数据库里；收到的原文件暂存在 data/app/uploads/，入库后删除。
服务重启后，已收到但没解析完的文件继续解析，还没收到的记为上传中断。
"""

import asyncio
import logging
from pathlib import PurePosixPath

from sqlalchemy import delete, select, update

from .db import Document, UploadBatch, UploadItem
from .knowledge import DuplicateDocument
from .knowledge.folders import require_folder
from .parsing import MAX_FILE_BYTES, InvalidPDF
from .parsing.ocr import OCRUnavailable

logger = logging.getLogger(__name__)
MAX_BATCH_FILES = 500
KEEP_BATCHES = 20
INTERRUPTED = "上传中断，服务器没有收到文件，请重新选择文件夹上传"


def upload_failure(exc):
    """上传失败的 HTTP 状态码和给管理员看的原因；未知异常记日志后给笼统说明。"""
    if isinstance(exc, DuplicateDocument):
        return 409, str(exc)
    if isinstance(exc, InvalidPDF):
        return 422, str(exc)
    if isinstance(exc, OCRUnavailable):
        return 503, f"{exc}；文件未入库"
    if isinstance(exc, LookupError):
        return 404, str(exc)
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
    return PurePosixPath((name or "").replace("\\", "/")).name


def split_path(path):
    """浏览器给出的相对路径 → (各级目录名, 文件名)；去掉空段和 . 段，拒绝 ..。"""
    parts = [part.strip() for part in (path or "").replace("\\", "/").split("/")]
    parts = [part for part in parts if part and part != "."]
    if not parts or ".." in parts:
        raise ValueError(f"文件路径不合法：{path}")
    return parts[:-1], parts[-1]


def public_item(item):
    return {key: getattr(item, key) for key in ("id", "path", "status", "message", "document_id")}


def public_batch(batch, items):
    counts = {status: sum(item.status == status for item in items)
              for status in ("waiting", "queued", "parsing", "done", "skipped", "failed")}
    return {"id": batch.id, "kind": batch.kind, "created_at": batch.created_at, "items": [public_item(i) for i in items],
            **counts, "total": len(items), "finished": counts["queued"] + counts["parsing"] == 0}


class UploadQueue:
    def __init__(self, knowledge, data_dir):
        self.knowledge = knowledge
        self.db = knowledge.db
        self.files = data_dir / "uploads"
        self.files.mkdir(parents=True, exist_ok=True)
        self.pending = asyncio.Queue()
        self.workers = []

    def file(self, item_id):
        return self.files / f"{item_id}.pdf"

    async def start(self):
        """重启后：解析中断的重新排队，浏览器还没传上来的记为中断。"""
        async with self.db.sessions.begin() as session:
            await session.execute(update(UploadItem).where(UploadItem.status == "waiting")
                                  .values(status="failed", message=INTERRUPTED))
            await session.execute(update(UploadItem).where(UploadItem.status == "parsing")
                                  .values(status="queued"))
            queued = await session.scalars(
                select(UploadItem.id).join(UploadBatch).where(UploadItem.status == "queued")
                .order_by(UploadBatch.created_at, UploadItem.ordinal))
            queued = list(queued)
        for item_id in queued:
            self.pending.put_nowait(item_id)
        # 与同时解析份数相同的取件任务；默认一个，按先后逐份解析。
        self.workers = [asyncio.create_task(self.run()) for _ in range(self.knowledge.parse_workers)]

    async def close(self):
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)

    async def create(self, user_id, folder_id, paths):
        """登记清单并按相对路径在 folder_id 下建好目录（同名合并）；之后逐份上传文件。"""
        if not paths:
            raise ValueError("请至少选择一份 PDF")
        if len(paths) > MAX_BATCH_FILES:
            raise ValueError(f"一次最多上传 {MAX_BATCH_FILES} 份 PDF")
        split = [split_path(path) for path in paths]
        async with self.knowledge.upload_lock, self.db.sessions.begin() as session:
            await require_folder(session, folder_id)
            batch = UploadBatch(user_id=user_id)
            session.add(batch)
            await session.flush()
            folders = {}
            items = []
            for ordinal, ((dirs, name), path) in enumerate(zip(split, paths, strict=True)):
                key = tuple(dirs)
                if key not in folders:
                    folders[key] = await self.knowledge.ensure_path(session, folder_id, dirs)
                item = UploadItem(batch_id=batch.id, ordinal=ordinal, path="/".join([*dirs, name]),
                                  folder_id=folders[key])
                if not name.lower().endswith(".pdf"):
                    item.status, item.message = "failed", "请上传 .pdf 制度文件"
                items.append(item)
            session.add_all(items)
        await self.prune()
        return public_batch(batch, items)

    async def create_reindex(self, user_id, document_ids):
        """登记一批要重建索引的制度并直接排队；有制度不存在时报 LookupError。"""
        document_ids = list(dict.fromkeys(document_ids))
        if not document_ids:
            raise ValueError("请至少选择一份制度")
        async with self.knowledge.upload_lock, self.db.sessions.begin() as session:
            documents = {doc.id: doc for doc in await session.scalars(
                select(Document).where(Document.id.in_(document_ids)))}
            if len(documents) != len(document_ids):
                raise LookupError("有制度已被删除，请刷新后重新选择")
            batch = UploadBatch(user_id=user_id, kind="reindex")
            session.add(batch)
            await session.flush()
            items = [UploadItem(batch_id=batch.id, ordinal=ordinal, status="queued", document_id=key,
                                path=await self.knowledge.location(session, documents[key]),
                                folder_id=documents[key].folder_id)
                     for ordinal, key in enumerate(document_ids)]
            session.add_all(items)
        for item in items:
            self.pending.put_nowait(item.id)
        await self.prune()
        return public_batch(batch, items)

    async def receive(self, batch_id, item_id, raw):
        """收到一份文件：暂存到磁盘并排队解析。"""
        async with self.db.sessions.begin() as session:
            item = await session.scalar(select(UploadItem).where(
                UploadItem.id == item_id, UploadItem.batch_id == batch_id))
            if item is None:
                raise LookupError("上传记录不存在")
            if item.status != "waiting":
                raise ValueError("这份文件已经上传过了")
            failure = check_file(item.path, raw)
            if failure:
                item.status, item.message = "failed", failure[1]
            else:
                await asyncio.to_thread(self.file(item.id).write_bytes, raw)
                item.status = "queued"
        # 提交后再排队，解析时才能读到 queued 状态。
        if item.status == "queued":
            self.pending.put_nowait(item.id)
        return public_item(item)

    async def retry(self, batch_id):
        """失败的重新排队（上传批次只限原文件还在的）；返回重新排队的份数。"""
        async with self.db.sessions.begin() as session:
            batch = await session.get(UploadBatch, batch_id)
            items = list(await session.scalars(select(UploadItem).where(
                UploadItem.batch_id == batch_id, UploadItem.status == "failed")
                .order_by(UploadItem.ordinal)))
            again = [item for item in items if batch.kind == "reindex" or self.file(item.id).exists()]
            for item in again:
                item.status, item.message = "queued", ""
        for item in again:
            self.pending.put_nowait(item.id)
        return len(again)

    async def batches(self):
        async with self.db.sessions() as session:
            batches = list(await session.scalars(
                select(UploadBatch).order_by(UploadBatch.created_at.desc())))
            return [public_batch(batch, await self.items(session, batch.id)) for batch in batches]

    async def batch(self, batch_id):
        async with self.db.sessions() as session:
            batch = await session.get(UploadBatch, batch_id)
            return None if batch is None else public_batch(batch, await self.items(session, batch_id))

    @staticmethod
    async def items(session, batch_id):
        return list(await session.scalars(select(UploadItem).where(
            UploadItem.batch_id == batch_id).order_by(UploadItem.ordinal)))

    async def prune(self):
        """只保留最近 KEEP_BATCHES 批且已结束的记录；删掉旧记录暂存的原文件。"""
        async with self.db.sessions.begin() as session:
            old = list(await session.scalars(select(UploadBatch.id)
                                             .order_by(UploadBatch.created_at.desc()).offset(KEEP_BATCHES)))
            active = set(await session.scalars(select(UploadItem.batch_id).where(
                UploadItem.batch_id.in_(old), UploadItem.status.in_(("queued", "parsing")))))
            old = [key for key in old if key not in active]
            for item_id in await session.scalars(select(UploadItem.id).where(UploadItem.batch_id.in_(old))):
                self.file(item_id).unlink(missing_ok=True)
            await session.execute(delete(UploadItem).where(UploadItem.batch_id.in_(old)))
            await session.execute(delete(UploadBatch).where(UploadBatch.id.in_(old)))

    async def clear(self):
        """测试数据重置：清空排队和暂存文件（记录由重置一并删除）。"""
        while not self.pending.empty():
            self.pending.get_nowait()
        for path in self.files.glob("*.pdf"):
            path.unlink()

    async def run(self):
        while True:
            item_id = await self.pending.get()
            async with self.db.sessions.begin() as session:
                # 一条带状态条件的更新领取：同一份被重复排队时，只有改到这一行的取件任务继续。
                claimed = await session.execute(update(UploadItem).where(
                    UploadItem.id == item_id, UploadItem.status == "queued").values(status="parsing"))
                if claimed.rowcount != 1:
                    continue
                item = await session.get(UploadItem, item_id)
                batch = await session.get(UploadBatch, item.batch_id)
                path, folder_id, document_id = item.path, item.folder_id, item.document_id
            if batch.kind == "reindex":
                values = await self.reindex(document_id)
            else:
                values = await self.parse(item_id, path, batch.user_id, folder_id)
            if values["status"] != "failed":
                self.file(item_id).unlink(missing_ok=True)
            async with self.db.sessions.begin() as session:
                await session.execute(update(UploadItem).where(
                    UploadItem.id == item_id, UploadItem.status == "parsing").values(**values))

    async def reindex(self, document_id):
        try:
            result = await self.knowledge.rebuild(document_id)
        except Exception as exc:  # noqa: BLE001 - 单份失败不影响后续文件
            return {"status": "failed", "message": upload_failure(exc)[1]}
        same = "切分与原来相同" if result["unchanged"] else "切分有变化"
        return {"status": "done", "message": f"{result['chunk_count']} 个检索片段，{same}"}

    async def parse(self, item_id, path, user_id, folder_id):
        try:
            raw = await asyncio.to_thread(self.file(item_id).read_bytes)
            document = await self.knowledge.upload(clean_name(path), raw, user_id, folder_id)
        except DuplicateDocument as exc:
            return {"status": "skipped", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 单份失败不影响后续文件
            return {"status": "failed", "message": upload_failure(exc)[1]}
        return {"status": "done", "document_id": document["id"],
                "message": f"{document['page_count']} 页 · {document['chunk_count']} 个检索片段"}
