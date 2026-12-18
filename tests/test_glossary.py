import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import Settings
from backend.knowledge import search
from tests.test_app import login


@pytest.fixture(autouse=True)
def default_tokenizer():
    yield
    search.load_glossary([])  # 分词器是进程内全局的，不影响别的测试


def test_super_admin_glossary_changes_tokens_and_survives_restart(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "carol")
        assert client.get("/api/glossary").json() == {"words": []}
        assert client.put("/api/glossary", json={"words": ["公务卡"]}).status_code == 403
        login(client)
        assert client.put("/api/glossary", json={"words": ["公 务卡"]}).status_code == 422
        assert search.terms("公务卡结算") == ["公务", "结算"]
        client.app.state.db.knowledge.term_cache["stale"] = ["旧分词"]
        saved = client.put("/api/glossary", json={"words": [" 公务卡", "公务卡", "公务之家", ""]}).json()
        assert saved == {"words": ["公务卡", "公务之家"]}
        assert search.terms("公务卡结算") == ["公务", "公务卡", "结算"]
        assert client.app.state.db.knowledge.term_cache == {}
    search.load_glossary([])
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        # 重启后从库里加载词典。
        assert search.terms("公务卡结算") == ["公务", "公务卡", "结算"]
        login(client)
        client.put("/api/glossary", json={"words": []})
        assert search.terms("公务卡结算") == ["公务", "结算"]
