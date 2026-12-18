from fastapi.testclient import TestClient

from backend import access
from backend.app import create_app
from backend.config import Settings
from tests.test_app import login


def test_document_access_is_logged_and_employee_bulk_viewing_is_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(access, "ACCESS_LIMIT", 2)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "alice")
        docs = [doc["id"] for doc in client.get("/api/documents").json()]
        assert len(docs) >= 3
        assert client.get(f"/api/documents/{docs[0]}/file").status_code == 200
        assert client.get(f"/api/documents/{docs[0]}/chunk-preview").status_code == 200
        assert client.get(f"/api/documents/{docs[1]}/file").status_code == 200
        refused = client.get(f"/api/documents/{docs[2]}/chunk-preview")
        assert refused.status_code == 429 and "超过 2 份" in refused.json()["detail"]
        assert client.get(f"/api/documents/{docs[2]}/file").status_code == 429
        # 已经看过的不受影响；重复查看 10 分钟内不重复记录。
        assert client.get(f"/api/documents/{docs[0]}/file").status_code == 200
        assert client.get("/api/documents/missing/file").status_code == 404
        assert client.get("/api/admin/document-access").status_code == 403

        login(client, "carol")  # 管理员只记录不限制
        assert all(client.get(f"/api/documents/{doc}/file").status_code == 200 for doc in docs)
        assert client.get("/api/admin/document-access").status_code == 403

        login(client)
        log = client.get("/api/admin/document-access").json()
        alice = [item for item in log["items"] if item["user"] == "员工小林（alice）"]
        assert sorted(item["kind"] for item in alice) == ["blocked", "blocked", "file", "file", "text"]
        assert all(item["title"] for item in alice)
        summary = {row["user"]: row for row in log["last_day"]}
        assert summary["员工小林（alice）"] == {"user": "员工小林（alice）", "documents": 2, "blocked": 2}
        assert summary["管理员小王（carol）"]["documents"] == len(docs)


def test_api_docs_hidden_and_security_headers(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404
        csp = client.get("/api/health").headers["content-security-policy"]
        assert "script-src 'self'" in csp and "object-src 'none'" in csp
