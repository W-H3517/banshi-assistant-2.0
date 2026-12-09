"""资料库维护：上传、删除、初始资料与重置，以及派生索引的保存和版本检查。"""

import asyncio
import hashlib
import logging

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from ..config import ROOT
from ..db import (
    AnswerFeedback,
    Chunk,
    Conversation,
    Document,
    DocumentIndex,
    Folder,
    SeedImport,
    UploadBatch,
    UploadItem,
    User,
)
from ..indexing import INDEX_VERSION, prepare_document
from ..preflight import stale_message
from .outline import normalize_label

logger = logging.getLogger(__name__)
FIXTURES = ROOT / "data/fixtures"
INDEX_COLUMNS = ("version", "generation", "meta", "nodes", "units", "tables", "blocks", "rules")
CHUNK_COLUMNS = ("ordinal", "node_id", "content")
DUPLICATE = "该 PDF 已在知识库中，无需重复上传"


def duplicate_message(location):
    return f"该 PDF 已在知识库中（{location}），无需重复上传"


# 普通员工在切分预览里能看到的片段字段；其余为管理员诊断信息。
READER_FIELDS = ("ordinal", "node_id", "parent_id", "title", "chapter", "source", "pages",
                 "content", "regions", "row", "row_node_id", "header_pages")


class DuplicateDocument(ValueError):
    pass


def public_document(doc):
    return {key: getattr(doc, key) for key in (
        "id", "folder_id", "title", "filename", "created_at", "preview", "page_count", "chunk_count",
    )}


def new_document(title, filename, raw, snapshot, user_id, folder_id=None):
    return Document(
        folder_id=folder_id, title=title, filename=filename, sha256=hashlib.sha256(raw).hexdigest(),
        page_count=len(snapshot["meta"]["pages"]), chunk_count=len(snapshot["chunks"]),
        preview=snapshot["chunks"][0]["content"][:160], original=raw, uploaded_by=user_id,
    )


class Library:
    async def prepare(self, filename, raw):
        """解析并计算向量，不写库；失败时不留下任何半成品。页数超过上传上限的直接拒绝。"""
        title, snapshot = await asyncio.to_thread(
            prepare_document, raw, filename, self.embeddings, self.ocr, self.max_pages,
        )
        vectors = await asyncio.to_thread(self.embeddings.passages, snapshot["chunks"])
        return title, snapshot, vectors

    @staticmethod
    def store_index(session, document, snapshot, vectors):
        document.chunk_count = len(snapshot["chunks"])
        session.add(DocumentIndex(document_id=document.id,
                                  **{key: snapshot[key] for key in INDEX_COLUMNS}))
        session.add_all([Chunk(
            document_id=document.id, page=chunk["pages"][0], vector=vector.tobytes(),
            **{key: chunk[key] for key in CHUNK_COLUMNS},
            detail={key: value for key, value in chunk.items() if key not in CHUNK_COLUMNS},
        ) for chunk, vector in zip(snapshot["chunks"], vectors, strict=True)])

    async def check_index(self):
        """启动兜底检查（正常由 backend.preflight 先查）：索引版本不符时中止，提示用脚本重建。"""
        async with self.db.sessions() as session:
            rows = (await session.execute(
                select(Document.title, DocumentIndex.version).outerjoin(DocumentIndex))).all()
        stale = [(title, version) for title, version in rows if version != INDEX_VERSION]
        if stale:
            raise ValueError(stale_message(stale))

    async def seed(self):
        async with self.db.sessions() as session:
            admin = await session.scalar(select(User).where(User.username == "admin"))
            existing = set(await session.scalars(select(Document.sha256)))
            imported = set(await session.scalars(select(SeedImport.sha256)))
        for path in sorted(FIXTURES.glob("*.pdf")):
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if digest in imported:
                continue
            if digest not in existing:
                await self.upload(path.name, raw, admin.id)
            async with self.db.sessions() as session:
                session.add(SeedImport(sha256=digest))
                await session.commit()

    async def upload(self, filename, raw, user_id, folder_id=None):
        """解析入库到 folder_id 目录（None 为根目录）；内容已在库中时报出已有位置。

        解析和算向量可能要几分钟，只占解析队列；目录和制度的维护锁只在查重和写库时持有，
        解析期间管理员仍可整理目录、删除制度。
        """
        digest = hashlib.sha256(raw).hexdigest()
        await self.check_new(digest, folder_id)
        async with self.parse_lock:
            title, snapshot, vectors = await self.prepare(filename, raw)
        document = new_document(title, filename, raw, snapshot, user_id, folder_id)
        async with self.upload_lock:
            # 解析期间可能有同内容的文件先入库，或目标目录被删除。
            await self.check_new(digest, folder_id)
            async with self.db.sessions() as session:
                session.add(document)
                try:
                    await session.flush()
                    self.store_index(session, document, snapshot, vectors)
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    raise DuplicateDocument(DUPLICATE) from None
        logger.info("PDF 索引完成 document_id=%s pages=%d chunks=%d",
                    document.id, document.page_count, document.chunk_count)
        return public_document(document)

    async def check_new(self, digest, folder_id):
        """内容已在库中时报出已有位置；目标目录不存在时报 LookupError。"""
        async with self.db.sessions() as session:
            existing = await session.scalar(select(Document).where(Document.sha256 == digest))
            if existing is not None:
                raise DuplicateDocument(duplicate_message(await self.location(session, existing)))
            if folder_id is not None and await session.get(Folder, folder_id) is None:
                raise LookupError("目录不存在")

    async def delete_document(self, document_id):
        async with self.upload_lock, self.db.sessions() as session:
            if await session.get(Document, document_id) is None:
                return False
            await session.execute(delete(Chunk).where(Chunk.document_id == document_id))
            await session.execute(delete(DocumentIndex).where(
                DocumentIndex.document_id == document_id))
            await session.execute(delete(Document).where(Document.id == document_id))
            await session.commit()
        self.term_cache.clear()
        return True

    async def reset_demo(self, user_id):
        prepared = []
        async with self.parse_lock:
            for path in sorted(FIXTURES.glob("*.pdf")):
                raw = path.read_bytes()
                title, snapshot, vectors = await self.prepare(path.name, raw)
                prepared.append((new_document(title, path.name, raw, snapshot, user_id),
                                 snapshot, vectors))
        if len(prepared) != 3:
            raise ValueError("初始模拟制度应为三份，重置已取消")
        async with self.upload_lock:
            async with self.db.sessions.begin() as session:
                for model in (AnswerFeedback, Conversation, Chunk, DocumentIndex, Document, Folder,
                              UploadItem, UploadBatch, SeedImport):
                    await session.execute(delete(model))
                for document, snapshot, vectors in prepared:
                    session.add(document)
                    await session.flush()
                    self.store_index(session, document, snapshot, vectors)
                    session.add(SeedImport(sha256=document.sha256))
            self.term_cache.clear()
        return {"ok": True, "document_count": len(prepared)}

    async def documents(self, query=""):
        """资料列表；带关键词时按名称匹配优先，其后是正文命中的文件。"""
        hits = await self.search(query) if query.strip() else []
        async with self.db.sessions() as session:
            docs = list(await session.scalars(select(Document).order_by(Document.created_at.desc())))
        if not query.strip():
            return [public_document(doc) for doc in docs]
        label = normalize_label(query)
        named = [doc.id for doc in docs
                 if label in normalize_label(doc.title) or label in normalize_label(doc.filename)]
        by_id = {doc.id: doc for doc in docs}
        first_hit = {}
        for hit in hits:
            first_hit.setdefault(hit["id"], hit)
        result = []
        for key in dict.fromkeys(named + list(first_hit)):
            hit = first_hit.get(key)
            result.append({**public_document(by_id[key]),
                           "preview": hit["content"][:160] if hit else by_id[key].preview,
                           "match_page": hit["page"] if hit else 1})
        return result

    async def preview(self, document_id, diagnostics):
        """切分预览：实际入库的检索片段及其高亮区域；文档不存在时返回 None。

        所有登录用户都能看片段的正文、所属和位置；diagnostics 为真（管理员）时另带
        token 数、阅读边界、定位状态等诊断信息。parent_id 用于把整表的引用对应到各行片段。
        """
        async with self.db.sessions() as session:
            document = await session.get(Document, document_id)
            if document is None:
                return None
            version, meta, nodes = (await session.execute(select(
                DocumentIndex.version, DocumentIndex.meta, DocumentIndex.nodes,
            ).where(DocumentIndex.document_id == document_id))).one()
            chunks = (await session.execute(select(
                Chunk.ordinal, Chunk.node_id, Chunk.content, Chunk.detail,
            ).where(Chunk.document_id == document_id).order_by(Chunk.ordinal))).all()
        parents = {node["id"]: node["parent_id"] for node in nodes}
        # 表格行片段挂在表格节点下；附上行节点 ID，查表引用的行可单独高亮。
        row_nodes = {(node["parent_id"], node["row"]): node["id"] for node in nodes
                     if node["kind"] == "table_row"}
        items = [{**chunk.detail, "ordinal": chunk.ordinal, "node_id": chunk.node_id,
                  "parent_id": parents[chunk.node_id], "content": chunk.content,
                  **({"row_node_id": row_nodes[chunk.node_id, chunk.detail["row"]]}
                     if "row" in chunk.detail else {})}
                 for chunk in chunks]
        result = {"pages": meta["pages"], "ocr_pages": meta["ocr_pages"], "warnings": meta["warnings"],
                  "document": public_document(document)}
        if diagnostics:
            return {**result, "version": version, "removed_line_count": meta["removed_line_count"],
                    "chunks": items}
        return {**result, "chunks": [{key: item[key] for key in READER_FIELDS if key in item}
                                     for item in items]}
