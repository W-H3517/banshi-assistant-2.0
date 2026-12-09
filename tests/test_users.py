from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import Settings
from tests.test_app import TEST_PASSWORD, login

INITIAL = "start-2026"


def test_admin_creates_imports_and_new_users_must_change_password(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "alice")
        assert client.get("/api/admin/users").status_code == 403
        login(client)
        created = client.post("/api/admin/users", json={
            "username": " zhangsan ", "name": "张三", "password": INITIAL})
        assert created.status_code == 201 and created.json()["must_change_password"] is True
        for body, detail in [({"username": "ZhangSan"}, "账号已存在"),
                             ({"username": "张三"}, "账号只能用 2–40 位字母、数字、下划线、点或连字符"),
                             ({"password": "demo12345"}, "不能使用初始测试密码")]:
            response = client.post("/api/admin/users", json={
                "username": "lisi", "name": "李四", "password": INITIAL} | body)
            assert response.json()["detail"] == detail
        refused = client.post("/api/admin/users/import", json={"password": INITIAL, "rows": [
            {"username": "wangwu", "name": "王五"}, {"username": "wangwu", "name": "王五二"}]})
        assert refused.json()["detail"] == "第 2 行 wangwu：账号已存在"
        assert client.post("/api/admin/users/import", json={"password": INITIAL, "rows": [
            {"username": "wangwu", "name": "王五"}, {"username": "zhaoliu", "name": "赵六"}]}
        ).json() == {"created": 2}
        users = {row["username"]: row for row in client.get("/api/admin/users").json()}
        assert set(users) == {"admin", "alice", "zhangsan", "wangwu", "zhaoliu"}
        assert [e["action"] for e in client.get("/api/admin/user-events").json()].count("create") == 3
        me = client.post("/api/login", json={"username": "wangwu", "password": INITIAL}).json()
        assert me["must_change_password"] is True
        assert client.get("/api/documents").status_code == 403


def test_disable_reset_logout_and_admin_protection(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        alice = login(client, "alice")
        alice_cookie = client.cookies["banshi_session"]
        admin = login(client)
        admin_cookie = client.cookies["banshi_session"]

        def as_cookie(value):
            client.cookies.clear()
            client.cookies.set("banshi_session", value)

        path = f"/api/admin/users/{alice['id']}"
        assert client.patch(path, json={"disabled": True}).json()["disabled"] is True
        as_cookie(alice_cookie)
        assert client.get("/api/me").status_code == 401
        disabled = client.post("/api/login", json={"username": "alice", "password": TEST_PASSWORD})
        assert disabled.status_code == 403 and disabled.json()["detail"] == "账号已停用，请联系管理员"
        as_cookie(admin_cookie)
        assert client.patch(path, json={"disabled": False, "name": "林小"}).json()["name"] == "林小"
        assert client.post(path + "/password", json={"password": "short"}).json()["detail"] == "密码至少 8 位"
        assert client.post(path + "/password", json={"password": INITIAL}).json()["must_change_password"]
        client.cookies.clear()
        assert client.post("/api/login", json={"username": "alice", "password": INITIAL}
                           ).json()["must_change_password"] is True
        alice_cookie = client.cookies["banshi_session"]
        as_cookie(admin_cookie)
        assert client.post(path + "/logout").json()["sessions"] == 0
        as_cookie(alice_cookie)
        assert client.get("/api/me").status_code == 401
        as_cookie(admin_cookie)
        mine = f"/api/admin/users/{admin['id']}"
        assert client.patch(mine, json={"disabled": True}).json()["detail"] == "不能停用或降级自己的账号"
        assert client.patch(mine, json={"role": "employee"}).json()["detail"] == "不能停用或降级自己的账号"
        assert client.patch(path, json={"role": "admin"}).json()["role"] == "admin"
        assert client.patch(path, json={"role": "employee"}).json()["role"] == "employee"
        actions = [e["action"] for e in client.get("/api/admin/user-events").json()]
        assert actions[:4] == ["role", "role", "logout", "reset_password"]
        assert sorted(actions[4:]) == ["disable", "enable", "rename"]
