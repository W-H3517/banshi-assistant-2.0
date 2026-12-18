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
        refused = client.post("/api/admin/users/import", json={"rows": [
            {"username": "wangwu", "name": "王五"}, {"username": "wangwu", "name": "王五二"}]})
        assert refused.json()["detail"] == "第 2 行 wangwu：账号已存在"
        imported = client.post("/api/admin/users/import", json={"rows": [
            {"username": "wangwu", "name": "王五"}, {"username": "zhaoliu", "name": "赵六"}]}).json()
        assert imported["created"] == 2
        passwords = {row["username"]: row["password"] for row in imported["accounts"]}
        # 每人随机、互不相同的初始密码，不能用别人的初始密码登录。
        assert passwords["wangwu"] != passwords["zhaoliu"] and len(passwords["wangwu"]) == 10
        assert client.post("/api/login", json={
            "username": "zhaoliu", "password": passwords["wangwu"]}).status_code == 401
        users = {row["username"]: row for row in client.get("/api/admin/users").json()}
        assert set(users) == {"admin", "alice", "zhangsan", "wangwu", "zhaoliu"}
        assert [e["action"] for e in client.get("/api/admin/user-events").json()].count("create") == 3
        me = client.post("/api/login", json={"username": "wangwu", "password": passwords["wangwu"]}).json()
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
        for change in ({"disabled": True}, {"role": "employee"}):
            assert client.patch(mine, json=change).json()["detail"] == "高级管理员只能通过后台脚本设置"
        assert client.post(mine + "/password", json={"password": INITIAL}).json()["detail"] \
            == "高级管理员只能通过后台脚本设置"
        assert client.patch(path, json={"role": "admin"}).status_code == 422
        assert client.patch(path, json={"role": "manager"}).json()["role"] == "manager"
        assert client.patch(path, json={"role": "employee"}).json()["role"] == "employee"
        events = client.get("/api/admin/user-events").json()
        assert [e["detail"] for e in events[:2]] == ["管理员 → 普通员工", "普通员工 → 管理员"]
        actions = [e["action"] for e in events]
        assert actions[:4] == ["role", "role", "logout", "reset_password"]
        assert sorted(actions[4:]) == ["disable", "enable", "rename"]


def test_manager_runs_workbench_but_not_user_management(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "alice")
        for path in ("/api/admin/experiences", "/api/admin/feedback", "/api/document-batches"):
            assert client.get(path).status_code == 403
        login(client, "carol")
        for path in ("/api/admin/experiences", "/api/admin/feedback", "/api/document-batches"):
            assert client.get(path).status_code == 200
        assert client.post("/api/folders", json={"name": "财务"}).status_code == 201
        for path in ("/api/admin/users", "/api/admin/user-events"):
            assert client.get(path).json()["detail"] == "仅高级管理员可以管理用户"
        login(client)
        created = client.post("/api/admin/users", json={
            "username": "lisi", "name": "李四", "role": "manager", "password": INITIAL})
        assert created.json()["role"] == "manager"
        assert client.post("/api/admin/users", json={
            "username": "wangwu", "name": "王五", "role": "admin", "password": INITIAL}).status_code == 422


def test_script_sets_and_revokes_super_admin(tmp_path, monkeypatch, capsys):
    from scripts import set_password

    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        login(client, "alice")
    monkeypatch.setattr(set_password, "Settings", lambda: Settings(data_dir=tmp_path))
    monkeypatch.setattr(set_password.getpass, "getpass", lambda prompt: INITIAL)

    def run(*args):
        monkeypatch.setattr("sys.argv", ["set_password.py", *args])
        try:
            set_password.main()
        except SystemExit as exc:
            return str(exc)
        return capsys.readouterr().out.strip()

    assert run("admin", "--role", "employee") == \
        "这是最后一个启用中的高级管理员，不能撤销。请先设置另一个高级管理员。"
    assert run("alice", "--role", "super") == "已把 alice 从普通员工改为高级管理员，刷新网页后生效。"
    assert run("admin", "--role", "manager") == "已把 admin 从高级管理员改为管理员，刷新网页后生效。"
    assert run("lisi", "--name", "李四", "--role", "super") == \
        "已新增高级管理员账号 lisi（李四），首次登录后须改成自己的密码。"
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        assert client.post("/api/login", json={"username": "lisi", "password": INITIAL}
                           ).json()["role"] == "admin"
        login(client, "alice")
        roles = {row["username"]: row["role"] for row in client.get("/api/admin/users").json()}
        assert roles == {"admin": "manager", "alice": "admin", "lisi": "admin"}
        assert client.get("/api/admin/user-events").json()[0]["detail"] == "高级管理员 → 管理员（后台脚本）"
