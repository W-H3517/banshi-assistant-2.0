"""启动前自检：依赖、本地模型、数据库结构、索引版本、端口和 HTTPS 证书。

任一项不通过就列出原因和处理命令并中止启动，避免带着缺失的模型或旧索引运行。
"""

import importlib
import socket
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

PREPARE = "uv run --locked python -m backend.prepare"
REINDEX = "uv run --locked python -m backend.reindex"
SYNC = "uv sync --locked"
PACKAGES = ("fastembed", "rapidocr", "rapid_layout", "rapid_table")
HOST, PORT = "127.0.0.1", 8000
HTTPS_PORT = 443  # --https 时网页走 443，8000 只负责跳转到 https
MAKE_CERT = "uv run --locked python scripts/make_cert.py --ip 本机IP"
RENEW_DAYS = 30  # 证书剩余天数少于此值时启动提醒续期
LISTED = 10  # 索引过期时最多列出的文件数


def check_packages():
    missing = []
    for name in PACKAGES:
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    if missing:
        return [f"缺少依赖：{'、'.join(missing)}。请先停止正在运行的后端，再执行 {SYNC}。"]
    return []


def check_models(cache_dir):
    """嵌入模型与 OCR、版面、表格模型都须在本地且校验通过。"""
    from .embeddings import local_model_path
    from .parsing.ocr import OCRUnavailable, model_paths

    problems = []
    try:
        local_model_path(cache_dir)
    except RuntimeError as exc:
        problems.append(str(exc))
    try:
        model_paths(cache_dir)
    except OCRUnavailable:
        problems.append(f"OCR、版面或表格识别模型未准备或校验失败，请先运行 {PREPARE}")
    return problems


def old_schema(database):
    """运行库是目录功能之前的旧结构（制度表没有 folder_id）时返回 True。新结构不兼容旧库。"""
    if not database.exists():
        return False
    with closing(sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("pragma table_info(documents)")}
    return bool(columns) and "folder_id" not in columns


def check_schema(data_dir):
    database = data_dir / "banshi.sqlite3"
    if not old_schema(database):
        return []
    return [(f"运行库 {database} 是旧版结构，与目录功能不兼容（已决定不迁移旧数据）。"
            "请先停止后端，把 data/app 下的 banshi.sqlite3、banshi.sqlite3-wal、banshi.sqlite3-shm "
            "移走备份或删除，再启动：程序会新建空库并导入三份模拟制度，账号恢复为默认演示账号。")]


def index_versions(database):
    """运行库中每份制度的索引版本：[(标题, 版本或 None)]，没有索引的为 None。"""
    if not database.exists():
        return []
    with closing(sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)) as db:
        tables = {name for name, in db.execute("select name from sqlite_master where type='table'")}
        if "documents" not in tables:
            return []
        if "document_indexes" not in tables:
            return [(title, None) for title, in db.execute("select title from documents")]
        return db.execute("select d.title, i.version from documents d "
                          "left join document_indexes i on i.document_id = d.id").fetchall()


def incompatible(versions):
    """当前程序用不了的索引（没有索引，或既不是当前版本也不在可兼容的旧版里）。"""
    from .indexing import COMPATIBLE_VERSIONS, INDEX_VERSION

    return [(title, version) for title, version in versions
            if version != INDEX_VERSION and version not in COMPATIBLE_VERSIONS]


def stale_indexes(database):
    """必须重建才能启动的文件：[(标题, 现有版本或 None)]。"""
    return incompatible(index_versions(database))


def outdated_count(versions):
    from .indexing import COMPATIBLE_VERSIONS

    return sum(version in COMPATIBLE_VERSIONS for _, version in versions)


def outdated_message(count):
    return (f"有 {count} 份制度的索引是按旧版切分规则建立的，可以正常使用；"
            "管理员可在知识库里筛选“旧版索引”，选中后重建。")


def stale_message(stale):
    from .indexing import INDEX_VERSION

    lines = [f"有 {len(stale)} 份制度的检索索引与当前程序的索引版本（{INDEX_VERSION}）不兼容，必须全量重建："]
    lines += [f"  - {title}（{version or '没有索引'}）" for title, version in stale[:LISTED]]
    if len(stale) > LISTED:
        lines.append(f"  - 另有 {len(stale) - LISTED} 份")
    lines.append(f"请先停止后端，运行 {REINDEX} 用库中保存的原 PDF 重建索引"
                 "（文档、账号、会话和经验保留），完成后再启动。")
    return "\n".join(lines)


def check_index(data_dir):
    """返回 (不通过项, 提醒)：不兼容的索引拦下启动，可兼容的旧版只提醒。"""
    database = data_dir / "banshi.sqlite3"
    if old_schema(database):
        return [], []
    versions = index_versions(database)
    stale, outdated = incompatible(versions), outdated_count(versions)
    return [stale_message(stale)] if stale else [], [outdated_message(outdated)] if outdated else []


def check_port(host=HOST, port=PORT):
    """端口被占用时返回说明。先连本机：局域网模式（0.0.0.0）运行的后端也能被重建等命令发现。"""
    busy = [(f"端口 {port} 已被占用，可能已有后端在运行。在原终端按 Ctrl+C 停止它；"
             f"不确定是哪个进程时用 netstat -ano | findstr :{port} 查看。")]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return busy
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError:
            return busy
    return []


def cert_paths(data_dir):
    """HTTPS 证书和私钥位置：data/app/certs 下，由 scripts/make_cert.py 生成。"""
    return data_dir / "certs" / "server.crt", data_dir / "certs" / "server.key"


def cert_days_left(cert_file):
    from cryptography import x509

    cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
    return (cert.not_valid_after_utc - datetime.now(timezone.utc)).days


def check_cert(data_dir):
    """证书缺失则中止；快到期或已过期只提醒（自签名证书浏览器本来就会警告），返回 (问题, 提醒)。"""
    cert_file, key_file = cert_paths(data_dir)
    if not (cert_file.exists() and key_file.exists()):
        return [f"使用 --https 需要先生成证书：{MAKE_CERT}（生成到 {cert_file.parent}）。"], []
    days = cert_days_left(cert_file)
    if days < RENEW_DAYS:
        state = "已过期" if days < 0 else f"还有 {days} 天到期"
        return [], [f"HTTPS 证书{state}，请重新运行 {MAKE_CERT} 后重启后端。"]
    return [], []


def run(settings, host=HOST, https=False, port=PORT):
    """返回 (不通过项, 提醒)；依赖缺失时其余检查无法进行，直接返回。"""
    problems = check_packages()
    if problems:
        return problems, []
    index_problems, warnings = check_index(settings.data_dir)
    problems = (check_models(settings.model_cache_dir) + check_schema(settings.data_dir)
                + index_problems + check_port(host, port))
    if not https:
        return problems, warnings
    cert_problems, cert_warnings = check_cert(settings.data_dir)
    return problems + check_port(host, HTTPS_PORT) + cert_problems, warnings + cert_warnings
