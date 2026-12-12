"""多进程解析（PARSE_WORKERS 大于 1 时启用）：每个子进程各自加载 OCR 模型和 PDFium。

文字页的提取在一个子进程里整份完成，扫描页按页分给各子进程同时识别，结果按页序放回，
与在本进程逐页解析的结果相同。多份文件同时解析时，各文件的页在同一进程池里排队。
"""

import multiprocessing
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .ocr import LocalOCR
from .pages import number_blocks, ocr_blocks, read_pages

worker_ocr = None  # 子进程里的 OCR 实例，模型首次使用时加载


def start_worker(cache_dir, threads):
    global worker_ocr
    worker_ocr = LocalOCR(cache_dir, threads)


def read_in_worker(path, max_pages):
    return read_pages(Path(path).read_bytes(), max_pages)


def scan_in_worker(path, info):
    return ocr_blocks(worker_ocr, path, info)


class ParsePool:
    def __init__(self, cache_dir, workers, threads=None):
        # 统一用 spawn（Windows 唯一方式）：后端是多线程进程，fork 子进程可能死锁。
        self.executor = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"),
                                            initializer=start_worker, initargs=(cache_dir, threads))

    def extract_pages(self, raw, max_pages):
        # 原文件写到临时文件，子进程按路径读取，避免每页都传一遍整份 PDF。
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = str(Path(folder) / "source.pdf")
            Path(path).write_bytes(raw)
            pages = self.executor.submit(read_in_worker, path, max_pages).result()
            scanned = [info for info in pages if info["ocr"]]
            for info, blocks in zip(scanned, self.executor.map(
                    scan_in_worker, [path] * len(scanned), scanned), strict=True):
                info["blocks"] = blocks
        for info in pages:
            number_blocks(info)
        return pages

    def close(self):
        self.executor.shutdown(cancel_futures=True)
