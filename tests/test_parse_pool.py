"""多进程解析（PARSE_WORKERS > 1）：结果须与本进程逐页解析完全相同。"""

import json
from concurrent.futures.process import BrokenProcessPool
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from backend.config import Settings, parse_options
from backend.parsing import InvalidPDF, parse_pdf
from backend.parsing.ocr import LocalOCR
from backend.parsing.pool import ParsePool

FIXTURES = Path(__file__).resolve().parents[1] / "data/fixtures"


def scanned_copy(raw):
    """把文字 PDF 逐页渲染成图片再拼回 PDF，得到只能靠 OCR 的扫描件。"""
    output = BytesIO()
    canvas = Canvas(output)
    for page in pdfium.PdfDocument(raw):
        width, height = page.get_size()
        canvas.setPageSize((width, height))
        image = BytesIO()
        page.render(scale=200 / 72).to_pil().convert("L").save(image, "PNG")
        image.seek(0)
        canvas.drawImage(ImageReader(image), 0, 0, width, height)
        canvas.showPage()
    canvas.save()
    return output.getvalue()


def same(a, b):
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


@pytest.fixture
def pool():
    pool = ParsePool(Settings().model_cache_dir, 2, 1)
    yield pool
    pool.close()


def test_pool_matches_serial_for_text_and_scanned_pages(pool):
    merged = pdfium.PdfDocument.new()
    for path in sorted(FIXTURES.glob("*.pdf")):
        merged.import_pages(pdfium.PdfDocument(str(path)))
    output = BytesIO()
    merged.save(output)
    text = (FIXTURES / "travel.pdf").read_bytes()
    scanned = scanned_copy(output.getvalue())
    serial = LocalOCR(Settings().model_cache_dir)
    assert same(parse_pdf(text, pool), parse_pdf(text, serial))
    result = parse_pdf(scanned, pool)
    assert len(result["pages"]) > 1 and all(page["ocr"] for page in result["pages"])
    # 线程数不同、分到不同子进程识别，切分依据的页面块仍逐字节相同。
    assert same(result, parse_pdf(scanned, serial))


def test_pool_replaced_after_worker_dies(pool):
    text = (FIXTURES / "travel.pdf").read_bytes()
    expected = parse_pdf(text, pool)
    broken = pool.executor
    for process in list(broken._processes.values()):
        process.kill()
        process.join()
    # 这一份照常报错；池已换新，下一份（含重试）正常解析。
    with pytest.raises(BrokenProcessPool):
        parse_pdf(text, pool)
    assert pool.executor is not broken
    assert same(parse_pdf(text, pool), expected)


def test_pool_reports_invalid_pdf_like_serial(pool):
    with pytest.raises(InvalidPDF, match="不是有效的 PDF"):
        parse_pdf(b"not a pdf", pool)


def test_parse_options_default_and_validation(monkeypatch):
    for name in ("PARSE_WORKERS", "PARSE_THREADS", "EMBED_THREADS"):
        monkeypatch.delenv(name, raising=False)
    assert parse_options({}) == {"parse_workers": 1, "parse_threads": None, "embed_threads": 2}
    assert parse_options({"PARSE_WORKERS": "8", "PARSE_THREADS": "2", "EMBED_THREADS": "4"}) == {
        "parse_workers": 8, "parse_threads": 2, "embed_threads": 4}
    with pytest.raises(ValueError, match="PARSE_WORKERS"):
        parse_options({"PARSE_WORKERS": "0"})


def test_batch_upload_parses_several_files_at_once(tmp_path):
    from fastapi.testclient import TestClient

    from backend.app import create_app
    from tests.pdf_helpers import make_pdf
    from tests.test_app import login, wait_uploads

    settings = Settings(data_dir=tmp_path, parse_workers=2, parse_threads=1)
    with TestClient(create_app(settings)) as client:
        login(client)
        assert len(client.app.state.uploads.workers) == 2
        files = {f"并行/{n}.pdf": make_pdf([f"并行制度{n}\n\n一、第{n}项费用按标准报销。"]) for n in "甲乙丙"}
        files["并行/扫描.pdf"] = scanned_copy((FIXTURES / "travel.pdf").read_bytes())
        batch = client.post("/api/document-batches", json={"paths": list(files)}).json()
        url = f"/api/document-batches/{batch['id']}/items/"
        for item, raw in zip(batch["items"], files.values(), strict=True):
            assert client.put(url + item["id"], files={"file": ("x.pdf", raw)}).status_code == 200
            # 同一份重复排队（如两人同时重试）：只有一个取件任务领到，不会重复解析成“已在库中”。
            client.app.state.uploads.pending.put_nowait(item["id"])
        wait_uploads(client)
        result = client.get(f"/api/document-batches/{batch['id']}").json()
        assert [item["status"] for item in result["items"]] == ["done"] * 4


def test_cached_recognition_matches_fresh_and_pool(tmp_path, monkeypatch):
    """识别结果缓存：首次与再次解析（本进程、多进程）都与不用缓存逐字节相同，再次解析不再识别文字。"""
    raw = scanned_copy((FIXTURES / "travel.pdf").read_bytes())
    fresh = parse_pdf(raw, LocalOCR(Settings().model_cache_dir))
    cache = tmp_path / "ocr-cache.sqlite3"
    assert same(parse_pdf(raw, LocalOCR(Settings().model_cache_dir, cache_path=cache)), fresh)
    monkeypatch.setattr(LocalOCR, "recognize", lambda *args: pytest.fail("应当用缓存"))
    assert same(parse_pdf(raw, LocalOCR(Settings().model_cache_dir, cache_path=cache)), fresh)
    pool = ParsePool(Settings().model_cache_dir, 2, 1, cache)
    try:
        assert same(parse_pdf(raw, pool), fresh)
    finally:
        pool.close()
