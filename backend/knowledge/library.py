"""资料库维护：上传、删除、初始资料与重置，以及派生索引的保存和版本检查。"""

import asyncio
import hashlib
import logging

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from ..config import ROOT
from ..db import (
    Chunk,
    Document,
    DocumentIndex,
    Folder,
    FormTemplate,
    SeedImport,
    User,
)
from ..indexing import INDEX_VERSION, prepare_document
from ..marks import delete_marks, document_marks, on_template, user_names
from ..preflight import stale_message
from .forms import delete_templates, public_template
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
                 "content", "context", "body", "scanned", "regions", "row", "row_node_id", "header_pages")
# 表格片段开头的抬头行；“所属”即路径，预览里已单独显示，不再重复。
TABLE_HEAD = ("表格：", "所属：", "说明：", "单位：")


def split_display(chunk, units):
    """把片段文字拆成上文（帽句、表名单位等抬头）和正文，供预览分开显示；入库文字不变。"""
    content = chunk["content"]
    if "row" in chunk:
        head, _, body = content.partition("\n")
        return head, body
    if chunk["kind"] == "table":
        lines = content.split("\n")
        count = next((i for i, line in enumerate(lines) if not line.startswith(TABLE_HEAD)), len(lines))
        head = [line for line in lines[:count] if not line.startswith("所属：")]
        return "\n".join(head), "\n".join(lines[count:])
    unit = units.get(chunk["unit_id"], {})
    if "lead_unit_id" in unit:
        lead = units[unit["lead_unit_id"]]["content"].strip() + "\n"
        if content.startswith(lead):
            return lead.strip(), content[len(lead):]
    return "", content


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
        async with self.parse_slots:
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
            await delete_marks(session, document_id)
            await delete_templates(session, document_id)
            await session.execute(delete(Chunk).where(Chunk.document_id == document_id))
            await session.execute(delete(DocumentIndex).where(
                DocumentIndex.document_id == document_id))
            await session.execute(delete(Document).where(Document.id == document_id))
            await session.commit()
        self.term_cache.clear()
        return True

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
        context/body 是片段文字拆出的上文与正文；scanned 表示片段含扫描识别（OCR）页的文字。
        管理员看到全部片段，片段带 excluded（不参与检索）、mark（标记）和 form_template（落在填表模板页上），
        另带本文件的填表模板；员工看不到不参与检索的片段。
        """
        async with self.db.sessions() as session:
            document = await session.get(Document, document_id)
            if document is None:
                return None
            version, meta, nodes, units = (await session.execute(select(
                DocumentIndex.version, DocumentIndex.meta, DocumentIndex.nodes, DocumentIndex.units,
            ).where(DocumentIndex.document_id == document_id))).one()
            statement = select(Chunk.id, Chunk.ordinal, Chunk.node_id, Chunk.content, Chunk.detail,
                               Chunk.excluded).where(Chunk.document_id == document_id)
            if not diagnostics:
                statement = statement.where(Chunk.excluded.is_(False))
            chunks = (await session.execute(statement.order_by(Chunk.ordinal))).all()
            marks = await document_marks(session, document_id) if diagnostics else {}
            templates = list(await session.scalars(select(FormTemplate).where(
                FormTemplate.document_id == document_id).order_by(FormTemplate.first_page))) if diagnostics else []
            names = await user_names(session, [t.updated_by for t in templates])
        parents = {node["id"]: node["parent_id"] for node in nodes}
        # 表格行片段挂在表格节点下；附上行节点 ID，查表引用的行可单独高亮。
        row_nodes = {(node["parent_id"], node["row"]): node["id"] for node in nodes
                     if node["kind"] == "table_row"}
        items = [{**chunk.detail, "ordinal": chunk.ordinal, "node_id": chunk.node_id,
                  "parent_id": parents[chunk.node_id], "content": chunk.content,
                  **({"row_node_id": row_nodes[chunk.node_id, chunk.detail["row"]]}
                     if "row" in chunk.detail else {})}
                 for chunk in chunks]
        units = {unit["id"]: unit for unit in units}
        ocr_pages = set(meta["ocr_pages"])
        for item in items:
            item["context"], item["body"] = split_display(item, units)
            item["scanned"] = bool(ocr_pages.intersection(item["pages"]))
        result = {"pages": meta["pages"], "ocr_pages": meta["ocr_pages"], "warnings": meta["warnings"],
                  "document": public_document(document)}
        if diagnostics:
            ranges = [(t.first_page, t.last_page) for t in templates]
            for item, chunk in zip(items, chunks, strict=True):
                item["excluded"], item["mark"] = chunk.excluded, marks.get(chunk.id)
                item["form_template"] = on_template(item["pages"], ranges)
            return {**result, "version": version, "removed_line_count": meta["removed_line_count"],
                    "chunks": items, "form_templates": [public_template(t, names) for t in templates]}
        return {**result, "chunks": [{key: item[key] for key in READER_FIELDS if key in item}
                                     for item in items]}
