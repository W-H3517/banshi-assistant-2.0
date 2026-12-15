"""多进程解析（PARSE_WORKERS 大于 1 时启用）：每个子进程各自加载 OCR 模型和 PDFium。

文字页的提取在一个子进程里整份完成，扫描页按页分给各子进程同时识别，结果按页序放回，
与在本进程逐页解析的结果相同。多份文件同时解析时，各文件的页在同一进程池里排队。
"""

import hashlib
import logging
import multiprocessing
import tempfile
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from .ocr import LocalOCR
from .pages import number_blocks, ocr_blocks, read_pages

logger = logging.getLogger(__name__)
worker_ocr = None  # 子进程里的 OCR 实例，模型首次使用时加载


def start_worker(cache_dir, threads, cache_path):
    global worker_ocr
    worker_ocr = LocalOCR(cache_dir, threads, cache_path)


def read_in_worker(path, max_pages):
    return read_pages(Path(path).read_bytes(), max_pages)


def scan_in_worker(path, info, digest):
    return ocr_blocks(worker_ocr, path, info, digest)


class ParsePool:
    def __init__(self, cache_dir, workers, threads=None, cache_path=None):
        self.options = (cache_dir, workers, threads, cache_path)
        self.lock = threading.Lock()
        self.executor = self.new_executor()

    def new_executor(self):
        cache_dir, workers, threads, cache_path = self.options
        # 统一用 spawn（Windows 唯一方式）：后端是多线程进程，fork 子进程可能死锁。
        return ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"),
                                   initializer=start_worker, initargs=(cache_dir, threads, cache_path))

    def extract_pages(self, raw, max_pages):
        """子进程被强制结束或崩溃时进程池会整个损坏：换一个新池，本份照常报错，可重试。"""
        executor = self.executor
        try:
            return self.extract_with(executor, raw, max_pages)
        except BrokenProcessPool:
            with self.lock:
                # 同时解析的几份都会遇到同一个损坏的池，只由第一个发现的换新。
                if self.executor is executor:
                    logger.error("解析子进程异常退出，已重建解析进程池")
                    self.executor = self.new_executor()
                    executor.shutdown(wait=False, cancel_futures=True)
            raise

    def extract_with(self, executor, raw, max_pages):
        # 原文件写到临时文件，子进程按路径读取，避免每页都传一遍整份 PDF。
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = str(Path(folder) / "source.pdf")
            Path(path).write_bytes(raw)
            pages = executor.submit(read_in_worker, path, max_pages).result()
            scanned = [info for info in pages if info["ocr"]]
            digest = hashlib.sha256(raw).hexdigest()
            for info, blocks in zip(scanned, executor.map(
                    scan_in_worker, [path] * len(scanned), scanned, [digest] * len(scanned)), strict=True):
                info["blocks"] = blocks
        for info in pages:
            number_blocks(info)
        return pages

    def close(self):
        with self.lock:
            self.executor.shutdown(cancel_futures=True)
