from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import func, select

from backend.app import create_app
from backend.config import Settings
from backend.db import Chunk, Document, DocumentIndex
from backend.embeddings import LocalEmbeddings
from backend.indexing import INDEX_VERSION, prepare_document
from backend.indexing.chunks import build_chunks
from backend.indexing.structure import build_structure
from backend.parsing import parse_pdf
from backend.parsing.ocr import LocalOCR, OCRUnavailable, model_paths
from tests.test_app import delete_selection, login


def scanned_pdf(*, mixed=False):
    output = BytesIO()
    canvas = Canvas(output, pagesize=(600, 800))
    for _ in range(2):
        canvas.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 0, 0, 600, 800)
        canvas.showPage()
    if mixed:
        canvas.setFont("Helvetica", 12)
        canvas.drawString(60, 700, "Native text page remains selectable and is not sent to OCR.")
        canvas.showPage()
    canvas.save()
    return output.getvalue()


def fake_recognizer(monkeypatch):
    calls = []

    def recognize(self, image):
        number = len(calls) % 2
        calls.append(image.size)
        rows = ([('通知', .2, .1, .7), ('1.办理事项。申请人应当', .16, .8, .9),
                 ('提交完整材料并在审核', .1, .85, .9)] if number == 0 else
                [('通过后办理。不得提前领取。', .1, .1, .7),
                 ('2.材料保留三年。', .16, .2, .7)])
        lines = []
        for text, left, top, right in rows:
            def polygon(a, b, top=top):
                return [[a*image.width, top*image.height], [b*image.width, top*image.height],
                        [b*image.width, (top+.04)*image.height],
                        [a*image.width, (top+.04)*image.height]]
            step = (right-left)/len(text)
            lines.append({'text': text, 'confidence': .99, 'polygon': polygon(left, right),
                          'words': [[ch, .99, polygon(left+i*step, left+(i+1)*step)]
                                    for i, ch in enumerate(text)]})
        return lines

    monkeypatch.setattr(LocalOCR, "recognize", recognize)
    monkeypatch.setattr(LocalOCR, "find_regions", lambda *args: ([], []))
    return calls


def test_paragraph_mapping_mixed_pages_and_long_paragraph_budget(tmp_path, monkeypatch):
    calls = fake_recognizer(monkeypatch)
    raw = scanned_pdf(mixed=True)
    parsed = parse_pdf(raw, LocalOCR(tmp_path))
    # 只有扫描页送去识别，文字页保留原文字层。
    assert len(calls) == 2 and [p["ocr"] for p in parsed["pages"]] == [True, True, False]
    assert parsed["pages"][2]["blocks"][0]["method"] == "native"
    assert parsed["document_title"] == "通知"
    embeddings = LocalEmbeddings(Settings().model_cache_dir)

    def chunked(sections):
        structure = build_structure(sections, [], "通知", "通知.pdf")
        return build_chunks(structure, [], parsed["pages"], "通知", embeddings)

    preview = {"chunks": chunked(parsed["sections"])}
    cross_page = next(c for c in preview['chunks'] if len(c['pages']) > 1)
    assert cross_page['content'].replace('\n', '') == '1.办理事项。申请人应当提交完整材料并在审核通过后办理。不得提前领取。'
    assert cross_page['pages'] == [1, 2] and len(cross_page['regions']) == 3
    assert any('Native text' in c['content'] for c in preview['chunks'])
    for chunk in preview['chunks']:
        assert chunk['location_status'] == 'complete'
        for rect in chunk['regions']:
            assert 0 <= rect['x'] < rect['x']+rect['width'] <= 1
            assert 0 <= rect['y'] < rect['y']+rect['height'] <= 1
    # 放大同段文本，确认不会以截断方式丢掉尾部，也不超过向量输入上限。
    section = parsed['sections'][1]
    section['content'] = '申请人必须提供完整凭证并核对金额。' * 100 + '最终例外须保留。'
    section['source_spans'] = [{'start': 0, 'end': len(section['content']), 'page': 1,
                               'boxes': [[60, 100, 90, 120]] * len(section['content']),
                               'confidence': .99}]
    chunks = chunked([section])
    assert len(chunks) > 1 and chunks[-1]['content'].endswith('最终例外须保留。')
    assert all(c['token_count'] <= 512 for c in chunks)
    assert all('超过输入预算' in ''.join(c['warnings']) for c in chunks)
    embeddings.passages(chunks)


def test_recognized_pages_are_cached_by_content_and_page(tmp_path, monkeypatch):
    calls = fake_recognizer(monkeypatch)
    raw = scanned_pdf(mixed=True)
    cache = tmp_path / "ocr-cache.sqlite3"
    first = parse_pdf(raw, LocalOCR(tmp_path, cache_path=cache))
    assert len(calls) == 2
    # 再解析同一份（新实例、同一缓存文件）：不再识别文字，结果与不用缓存完全相同。
    again = parse_pdf(raw, LocalOCR(tmp_path, cache_path=cache))
    assert len(calls) == 2 and again == first
    calls.clear()
    assert parse_pdf(raw, LocalOCR(tmp_path)) == first and len(calls) == 2
    # 内容不同的 PDF 不会误用缓存。
    parse_pdf(scanned_pdf(), LocalOCR(tmp_path, cache_path=cache))
    assert len(calls) == 4


def test_ocr_models_missing_never_download_during_request(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail('request must not download models')
    monkeypatch.setattr('backend.parsing.ocr.urlopen', no_network)
    with pytest.raises(OCRUnavailable, match='backend.prepare'):
        model_paths(tmp_path)


def test_scanned_upload_preview_search_restart_and_delete(tmp_path, monkeypatch):
    calls = fake_recognizer(monkeypatch)
    settings = Settings(data_dir=tmp_path)
    raw = scanned_pdf()
    with TestClient(create_app(settings)) as client:
        login(client)
        response = client.post('/api/documents', files={'file': ('扫描通知.pdf', raw)})
        assert response.status_code == 201, response.text
        document = response.json()
        path = f"/api/documents/{document['id']}"
        assert len(calls) == 2 and document['chunk_count'] == 2
        preview = client.get(path+'/chunk-preview').json()
        assert preview['version'] == INDEX_VERSION and preview['ocr_pages'] == [1, 2]
        assert all(c['scanned'] for c in preview['chunks'])
        assert client.get(path+'/file').content == raw
        assert client.get(path+'/chunk-preview').json() == preview and len(calls) == 2
        hits = client.portal.call(client.app.state.db.knowledge.search, '完整材料', document['id'])
        hit = next(h for h in hits if '不得提前领取' in h['content'])
        assert hit['pages'] == [1, 2] and hit['page'] == 1 and hit['citation'].endswith('#page=1')
        assert hit['warnings']
        async def check_rows():
            async with client.app.state.db.sessions() as session:
                chunks = list(await session.scalars(select(Chunk).where(
                    Chunk.document_id == document['id']).order_by(Chunk.ordinal)))
                assert [c.content for c in chunks] == [c['content'] for c in preview['chunks']]
        client.portal.call(check_rows)
        assert client.post('/api/documents', files={'file': ('重复.pdf', raw)}).status_code == 409
        login(client, 'alice')
        assert 'token_count' not in client.get(path+'/chunk-preview').json()['chunks'][0]
        client.post('/api/logout')
        assert client.get(path+'/chunk-preview').status_code == 401
    with TestClient(create_app(settings)) as client:
        login(client)
        assert client.get(path+'/chunk-preview').json() == preview and len(calls) == 2
        assert delete_selection(client, [document['id']]).status_code == 200
        async def check_deleted():
            async with client.app.state.db.sessions() as session:
                assert await session.get(DocumentIndex, document['id']) is None
        client.portal.call(check_deleted)


def test_ocr_failure_and_embedding_failure_leave_no_partial_data(tmp_path, monkeypatch):
    raw = scanned_pdf()
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        before = client.get('/api/documents').json()
        monkeypatch.setattr(LocalOCR, 'recognize', lambda *args: [])
        response = client.post('/api/documents', files={'file': ('空白扫描.pdf', raw)})
        assert response.status_code == 422 and '空白内容' in response.text
        fake_recognizer(monkeypatch)
        def fail(*args):
            raise RuntimeError('embedding failure')
        monkeypatch.setattr(client.app.state.db.knowledge.embeddings, 'passages', fail)
        # 换一份内容：同一份的识别结果（空白）已缓存，不会再交给新的识别器。
        assert client.post('/api/documents', files={'file': ('失败.pdf', scanned_pdf(mixed=True))}).status_code == 503
        assert client.get('/api/documents').json() == before
        async def counts():
            async with client.app.state.db.sessions() as session:
                assert await session.scalar(select(func.count()).select_from(DocumentIndex)) == len(before)
                assert await session.scalar(select(func.count()).select_from(Document)) == len(before)
        client.portal.call(counts)


def test_blank_scanned_pages_are_skipped_with_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(LocalOCR, 'recognize', lambda *args: [])
    embeddings = LocalEmbeddings(Settings().model_cache_dir)
    _, snapshot = prepare_document(scanned_pdf(mixed=True), '混合.pdf', embeddings, LocalOCR(tmp_path))
    assert snapshot['meta']['ocr_pages'] == [1, 2] and snapshot['blocks'][:2] == [[], []]
    assert snapshot['meta']['warnings'][-1] == '第 1、2 页为空白扫描页，未识别到文字，已跳过。'
    assert snapshot['chunks']


def test_seal_ink_counts_red_share_of_inked_pixels():
    import numpy as np

    from backend.parsing.ocr import SEAL_SHARE, seal_ink

    pixels = np.full((40, 200, 3), 255, dtype=np.uint8)
    pixels[5:35, 0:100] = (210, 40, 50)      # 印章上的红字
    pixels[5:35, 100:160] = (20, 20, 20)     # 黑字
    assert seal_ink(pixels, (0, 0, 100, 40)) > SEAL_SHARE
    assert seal_ink(pixels, (0, 0, 160, 40)) < SEAL_SHARE  # 印章压住的署名：红多黑少，仍是正文
    gray = np.full((40, 200, 3), 255, dtype=np.uint8)
    gray[5:35, 0:100] = (90, 90, 90)          # 黑白扫描里的印章没有红色
    assert seal_ink(gray, (0, 0, 200, 40)) == 0.0
