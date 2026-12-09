"""制度知识库：资料维护、正文检索、结构定位与阅读。"""

import asyncio
import logging

from ..embeddings import LocalEmbeddings
from ..parsing import MAX_PAGES
from ..parsing.ocr import LocalOCR
from .experiences import Experiences
from .folders import FolderError, Folders
from .library import DuplicateDocument, Library, public_document
from .reading import Reading
from .search import MAX_RESULTS, Search, terms
from .tables import Tables

__all__ = ["MAX_RESULTS", "DuplicateDocument", "FolderError", "KnowledgeBase", "public_document", "terms"]
logger = logging.getLogger(__name__)


class KnowledgeBase(Library, Folders, Search, Reading, Experiences, Tables):
    def __init__(self, db, embeddings, ocr=None, max_pages=MAX_PAGES):
        self.db = db
        self.max_pages = max_pages
        self.embeddings = embeddings
        self.ocr = ocr
        # upload_lock：目录、制度的增删改和入库写库，只包短暂的数据库操作；
        # parse_lock：PDF 解析和算向量，一次只解析一份，避免占满 CPU。
        self.upload_lock = asyncio.Lock()
        self.parse_lock = asyncio.Lock()
        self.term_cache = {}  # 片段 ID → 分词结果；片段内容不变，资料删除或重置时清空

    @classmethod
    async def create(cls, db, settings):
        logger.info("加载本地中文嵌入模型")
        embeddings = await asyncio.to_thread(LocalEmbeddings, settings.model_cache_dir)
        return cls(db, embeddings, LocalOCR(settings.model_cache_dir), settings.upload_max_pages)
