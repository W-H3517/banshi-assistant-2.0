"""制度知识库：资料维护与整理、正文检索、结构定位与阅读、看原页。"""

import asyncio
import logging

from ..embeddings import LocalEmbeddings
from ..parsing import MAX_PAGES
from ..parsing.ocr import LocalOCR
from ..parsing.pool import ParsePool
from .curation import Curation
from .experiences import Experiences
from .folders import FolderError, Folders
from .forms import Forms
from .library import DuplicateDocument, Library, public_document
from .pages import Pages
from .reading import Reading
from .review import Review
from .search import MAX_RESULTS, Search, terms
from .tables import Tables

__all__ = ["MAX_RESULTS", "DuplicateDocument", "FolderError", "KnowledgeBase", "public_document", "terms"]
logger = logging.getLogger(__name__)


class KnowledgeBase(Library, Folders, Curation, Review, Search, Reading, Pages, Forms, Experiences, Tables):
    def __init__(self, db, embeddings, ocr=None, max_pages=MAX_PAGES, parse_workers=1):
        self.db = db
        self.max_pages = max_pages
        self.embeddings = embeddings
        self.ocr = ocr  # 本进程的 LocalOCR，或 PARSE_WORKERS 大于 1 时的多进程 ParsePool
        self.parse_workers = parse_workers
        # upload_lock：目录、制度的增删改和入库写库，只包短暂的数据库操作；
        # parse_slots：PDF 解析和算向量，最多同时解析 parse_workers 份（默认一份）。
        self.upload_lock = asyncio.Lock()
        self.parse_slots = asyncio.Semaphore(parse_workers)
        self.term_cache = {}  # 片段 ID → 分词结果；片段内容不变，资料删除或重置时清空

    @classmethod
    async def create(cls, db, settings):
        logger.info("加载本地中文嵌入模型")
        embeddings = await asyncio.to_thread(
            LocalEmbeddings, settings.model_cache_dir, threads=settings.embed_threads)
        workers, threads = settings.parse_workers, settings.parse_threads
        # 扫描页文字识别结果缓存在运行库旁的单独文件里，删掉只会让下次重新识别。
        cache = settings.data_dir / "ocr-cache.sqlite3"
        ocr = (ParsePool(settings.model_cache_dir, workers, threads, cache) if workers > 1
               else LocalOCR(settings.model_cache_dir, threads, cache))
        logger.info("解析设置：同时解析 %d 份，模型线程 %s，嵌入线程 %d",
                    workers, threads or "原有设置", settings.embed_threads)
        return cls(db, embeddings, ocr, settings.upload_max_pages, workers)

    def close(self):
        if isinstance(self.ocr, ParsePool):
            self.ocr.close()
