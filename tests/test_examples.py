from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import Settings
from backend.examples import DEFAULT_QUESTIONS
from tests.test_app import login


def test_example_questions_default_edit_hide_and_permissions(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client)
        assert client.get("/api/example-questions").json()["questions"] == DEFAULT_QUESTIONS
        saved = client.put("/api/example-questions", json={"questions": ["  报销要什么材料？ ", "", "请假怎么走流程？"]})
        assert saved.json()["questions"] == ["报销要什么材料？", "请假怎么走流程？"]
        assert client.put("/api/example-questions", json={"questions": ["问"] * 9}).status_code == 422
        # 员工看得到，但不能改；管理员（manager）暂时也不能改。
        login(client, "alice")
        assert client.get("/api/example-questions").json()["questions"] == ["报销要什么材料？", "请假怎么走流程？"]
        assert client.put("/api/example-questions", json={"questions": []}).status_code == 403
        login(client, "carol")
        assert client.put("/api/example-questions", json={"questions": []}).status_code == 403
        login(client)
        assert client.put("/api/example-questions", json={"questions": []}).json()["questions"] == []
        assert client.get("/api/example-questions").json()["questions"] == []
