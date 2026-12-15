import socket
import sqlite3

from backend import preflight
from backend.config import Settings
from backend.indexing import COMPATIBLE_VERSIONS, INDEX_VERSION


def database(path, rows):
    with sqlite3.connect(path) as db:
        db.execute("create table documents (id text, folder_id text, title text)")
        db.execute("create table document_indexes (document_id text, version text)")
        for number, (title, version) in enumerate(rows):
            db.execute("insert into documents values (?, null, ?)", (str(number), title))
            if version:
                db.execute("insert into document_indexes values (?, ?)", (str(number), version))


def test_stale_indexes_list_files_and_reindex_command(tmp_path):
    database(tmp_path / "banshi.sqlite3", [("现行办法", INDEX_VERSION), ("旧办法", "heading-body-v5"),
                                           ("未建索引", None), ("兼容办法", sorted(COMPATIBLE_VERSIONS)[0])])
    problems, warnings = preflight.check_index(tmp_path)
    assert len(problems) == 1
    assert "旧办法（heading-body-v5）" in problems[0] and "未建索引（没有索引）" in problems[0]
    assert "现行办法" not in problems[0] and "兼容办法" not in problems[0] and preflight.REINDEX in problems[0]
    assert warnings == [preflight.outdated_message(1)]


def test_compatible_old_index_only_warns(tmp_path):
    database(tmp_path / "banshi.sqlite3", [("现行办法", INDEX_VERSION), ("兼容办法", sorted(COMPATIBLE_VERSIONS)[0])])
    problems, warnings = preflight.check_index(tmp_path)
    assert problems == [] and "1 份" in warnings[0] and "旧版索引" in warnings[0]


def test_database_before_folders_must_be_moved_away(tmp_path):
    with sqlite3.connect(tmp_path / "banshi.sqlite3") as db:
        db.execute("create table documents (id text, title text)")
    problems = preflight.check_schema(tmp_path)
    assert len(problems) == 1 and "旧版结构" in problems[0] and "banshi.sqlite3-wal" in problems[0]
    assert preflight.check_index(tmp_path) == ([], [])


def test_current_or_missing_database_passes(tmp_path):
    assert preflight.check_schema(tmp_path) == []
    assert preflight.check_index(tmp_path) == ([], [])
    database(tmp_path / "banshi.sqlite3", [("现行办法", INDEX_VERSION)])
    assert preflight.check_index(tmp_path) == ([], []) and preflight.check_schema(tmp_path) == []


def test_missing_models_and_packages_and_busy_port(tmp_path, monkeypatch):
    problems = preflight.check_models(tmp_path)
    assert len(problems) == 2 and all(preflight.PREPARE in p for p in problems)
    monkeypatch.setattr(preflight, "PACKAGES", ("fastembed", "no_such_package_for_test"))
    problems, _ = preflight.run(Settings(data_dir=tmp_path, model_cache_dir=tmp_path))
    assert problems == [f"缺少依赖：no_such_package_for_test。请先停止正在运行的后端，再执行 {preflight.SYNC}。"]
    with socket.socket() as busy:
        busy.bind((preflight.HOST, 0))
        busy.listen()
        assert "已被占用" in preflight.check_port(port=busy.getsockname()[1])[0]


def test_prepared_environment_passes():
    # 本机已准备模型；端口可能被正在运行的后端占用，不在此断言。
    assert preflight.check_packages() == [] and preflight.check_models(Settings().model_cache_dir) == []


def test_https_needs_cert_and_warns_before_expiry(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("make_cert", "scripts/make_cert.py")
    make_cert = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(make_cert)
    problems, warnings = preflight.check_cert(tmp_path)
    assert preflight.MAKE_CERT in problems[0] and warnings == []
    cert_file, key_file = preflight.cert_paths(tmp_path)
    cert_file.parent.mkdir()
    cert_pem, key_pem, _ = make_cert.make_cert(["10.1.80.49"])
    cert_file.write_bytes(cert_pem)
    key_file.write_bytes(key_pem)
    assert preflight.check_cert(tmp_path) == ([], [])
    monkeypatch.setattr(preflight, "RENEW_DAYS", make_cert.VALID_DAYS + 1)
    problems, warnings = preflight.check_cert(tmp_path)
    assert problems == [] and "到期" in warnings[0]
