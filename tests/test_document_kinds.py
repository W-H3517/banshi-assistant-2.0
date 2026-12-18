from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import Settings
from backend.indexing.kinds import HANDBOOK, REGULATION, guess_kind
from backend.indexing.structure import build_structure
from tests.pdf_helpers import make_pdf, text_sections
from tests.test_app import login
from tests.test_curation import wait_uploads

QA = ["二、公务卡业务办理", "（二）公务卡的使用范围是什么？",
      "目前我院要求三公经费支出除邮寄费、打车费、火车票外均须使用公务卡支出。"]


def units(kind):
    structure = build_structure(text_sections(QA), [], "手册", "手册.pdf", kind)
    return [unit["content"] for unit in structure["units"]]


def test_guess_kind_by_original_filename():
    assert guess_kind("财务简明手册（2026年版）.pdf") == HANDBOOK
    assert guess_kind("科研楼使用指南.pdf") == HANDBOOK
    assert guess_kind("审计常见问题及制度依据.pdf") == HANDBOOK
    assert guess_kind("差旅费管理办法（修订）.pdf") == REGULATION


def test_handbook_question_heading_joins_its_answer_but_regulation_is_unchanged():
    assert units(HANDBOOK) == [QA[0], QA[1] + "\n" + QA[2]]
    # 正式制度沿用原规则：带问号的编号行是普通正文，并进上面的小标题，答案另成一段。
    assert units(REGULATION) == [QA[0] + "\n" + QA[1], QA[2]]


def test_only_super_admin_sets_kind_and_change_rebuilds(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "carol")
        doc = client.get("/api/documents").json()[0]
        assert doc["kind"] == REGULATION
        response = client.put(f"/api/documents/{doc['id']}/kind", json={"kind": HANDBOOK})
        assert response.status_code == 403
        login(client)
        assert client.put(f"/api/documents/{doc['id']}/kind", json={"kind": "other"}).status_code == 422
        same = client.put(f"/api/documents/{doc['id']}/kind", json={"kind": REGULATION}).json()
        assert same["batch"] is None
        changed = client.put(f"/api/documents/{doc['id']}/kind", json={"kind": HANDBOOK}).json()
        assert changed["batch"]["kind"] == "reindex"
        wait_uploads(client)
        assert client.get(f"/api/documents/{doc['id']}").json()["kind"] == HANDBOOK


def test_upload_named_handbook_uses_handbook_rules(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        raw = make_pdf(["\n".join(["财务手册", *QA])])
        response = client.post("/api/documents", files={"file": ("财务简明手册.pdf", raw)})
        assert response.status_code == 201, response.text
        assert response.json()["kind"] == HANDBOOK
