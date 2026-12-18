import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    ForeignKey,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    delete,
    event,
    select,
    update,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .config import Settings


def uid():
    return str(uuid4())


def now():
    return datetime.now(UTC).isoformat()


DEMO_PASSWORD = "demo12345"


def password_hash(password: str, salt: str | None = None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"{salt}:{digest}"


def check_password(password: str, encoded: str):
    return hmac.compare_digest(password_hash(password, encoded.split(":")[0]), encoded)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    username: Mapped[str] = mapped_column(String, unique=True)
    name: Mapped[str]
    role: Mapped[str]
    password: Mapped[str]
    # 使用初始密码（测试密码或管理员设定的密码）时为真，登录后须先改密码。
    must_change_password: Mapped[bool] = mapped_column(default=False, server_default="0")
    # 停用的账号不能登录，历史记录保留；账号不提供删除。
    disabled: Mapped[bool] = mapped_column(default=False, server_default="0")
    created_at: Mapped[str | None] = mapped_column(default=now)
    last_login_at: Mapped[str | None]


class UserEvent(Base):
    """用户管理操作记录：actor 对 target 做了 action，detail 为补充说明（不含密码）。"""

    __tablename__ = "user_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    target_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str]
    detail: Mapped[str] = mapped_column(default="")
    created_at: Mapped[str] = mapped_column(default=now, index=True)


class DocumentAccess(Base):
    """员工查看制度原件（file）或全文片段（text）的记录；blocked 为超过频率上限被拒绝的请求。

    同一人同一份同一种方式 10 分钟内只记一次。不设外键：制度删除后记录保留，title 为当时的显示名。
    """

    __tablename__ = "document_access"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    document_id: Mapped[str]
    title: Mapped[str] = mapped_column(default="")
    kind: Mapped[str]
    created_at: Mapped[str] = mapped_column(default=now, index=True)


class Login(Base):
    __tablename__ = "logins"
    token_hash: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    expires: Mapped[float]


class Folder(Base):
    """资料库目录；parent_id 为空表示在根目录下。同一目录下名称不重复（根目录由程序检查）。"""

    __tablename__ = "folders"
    __table_args__ = (UniqueConstraint("parent_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("folders.id"), index=True)
    name: Mapped[str]
    created_at: Mapped[str] = mapped_column(default=now)


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    folder_id: Mapped[str | None] = mapped_column(ForeignKey("folders.id"), index=True)
    title: Mapped[str]
    filename: Mapped[str]
    sha256: Mapped[str] = mapped_column(String, unique=True)
    page_count: Mapped[int]
    chunk_count: Mapped[int]
    preview: Mapped[str]
    original: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    created_at: Mapped[str] = mapped_column(default=now)
    uploaded_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    # 人工校验：管理员看过切分预览、确认解析和切分无误。reviewed_generation 是当时的索引代号，
    # 重建索引会换代号，对不上即为“待复核”。reviewed_by 是用户 ID，账号不会删除，补列方便起见不设外键。
    reviewed_at: Mapped[str | None]
    reviewed_by: Mapped[str | None]
    reviewed_generation: Mapped[str | None]


class DocumentEvent(Base):
    """制度的管理记录：review 标为已校验、unreview 取消校验、delete 删除。document_id 不设外键，制度删除后记录仍在；title 存当时的位置和显示名。"""

    __tablename__ = "document_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(index=True)
    title: Mapped[str]
    action: Mapped[str]
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[str] = mapped_column(default=now, index=True)


class UploadBatch(Base):
    """一次批量上传（kind 为 upload），或一次在知识库里选中重建索引（kind 为 reindex）；明细见 UploadItem。"""

    __tablename__ = "upload_batches"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[str] = mapped_column(default=now)
    kind: Mapped[str] = mapped_column(default="upload")


class UploadItem(Base):
    """批量上传中的一份文件，或重建批次中的一份制度（document_id 在登记时就有，没有暂存文件）。

    status：waiting 等待浏览器上传、queued 已收到待解析、parsing 解析中、done 已入库（重建批次为已重建）、
    skipped 内容已在库中、failed 失败（message 为原因）。收到的原文件暂存在
    data/app/uploads/<id>.pdf，入库或跳过后删除，失败的保留到重试或记录被清理。
    folder_id、document_id 只作记录，不设外键：目录或文档删除后记录仍保留。
    """

    __tablename__ = "upload_items"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    batch_id: Mapped[str] = mapped_column(ForeignKey("upload_batches.id"), index=True)
    ordinal: Mapped[int]
    path: Mapped[str]
    folder_id: Mapped[str | None]
    status: Mapped[str] = mapped_column(default="waiting", index=True)
    message: Mapped[str] = mapped_column(default="")
    document_id: Mapped[str | None]


class SeedImport(Base):
    __tablename__ = "seed_imports"
    sha256: Mapped[str] = mapped_column(String, primary_key=True)


class DocumentIndex(Base):
    """由原 PDF 派生的索引，与原文同事务保存。

    按用途分列：检索、定位只读 meta 与 nodes；正文、表格、原页块在阅读时按文档读取。
    """

    __tablename__ = "document_indexes"
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), primary_key=True)
    version: Mapped[str]
    generation: Mapped[str] = mapped_column(String, unique=True)
    meta: Mapped[dict] = mapped_column(JSON)
    nodes: Mapped[list] = mapped_column(JSON)
    units: Mapped[list] = mapped_column(JSON, deferred=True)
    tables: Mapped[list] = mapped_column(JSON, deferred=True)
    blocks: Mapped[list] = mapped_column(JSON, deferred=True)
    rules: Mapped[dict] = mapped_column(JSON, deferred=True)


class Chunk(Base):
    """检索片段：正文与向量参与排名，node_id 用于按阅读单元分组，其余明细按命中读取。"""

    __tablename__ = "index_chunks"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    ordinal: Mapped[int]
    node_id: Mapped[str]
    page: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    detail: Mapped[dict] = mapped_column(JSON, deferred=True)
    # 管理员标为不参与检索（ChunkMark.excluded 的副本，供检索直接过滤）；重建索引后按标记重新写入。
    excluded: Mapped[bool] = mapped_column(default=False, server_default="0")


class ChunkMark(Base):
    """管理员对检索片段的标记：不参与检索（excluded）、有问题（problem）及说明。

    片段 ID 在重建索引后会变，标记按“文档 + 正文指纹”锚定：重建后先找指纹相同的片段，
    找不到再在同一页按文字相似度找；都找不到时 lost 为真、chunk_id 为空，等管理员复核。
    content、ordinal、page 是最近一次挂上的片段快照。chunk_id 不设外键，重建时片段整体替换。
    """

    __tablename__ = "chunk_marks"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    chunk_id: Mapped[str | None] = mapped_column(index=True)
    fingerprint: Mapped[str]
    content: Mapped[str] = mapped_column(Text)
    ordinal: Mapped[int]
    page: Mapped[int]
    excluded: Mapped[bool] = mapped_column(default=False)
    problem: Mapped[bool] = mapped_column(default=False)
    note: Mapped[str] = mapped_column(Text, default="")
    lost: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, index=True)
    updated_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class ChunkMarkEvent(Base):
    """片段标记的操作记录。actor_id 为空表示重建索引时系统自动重挂或标为失效。"""

    __tablename__ = "chunk_mark_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    mark_id: Mapped[str] = mapped_column(ForeignKey("chunk_marks.id"), index=True)
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str]
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(default=now)


class FormTemplate(Base):
    """管理员标出的填表模板页（空白申请表、预算表等附件）。

    按“文件 + 页码”记录：原 PDF 不变，页码就不变，重建索引后不用重新挂。模板页原来切出的片段不参与检索，
    由这里的名称、附件号和栏目作检索入口；vector 是这段入口文字的向量。
    """

    __tablename__ = "form_templates"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    first_page: Mapped[int]
    last_page: Mapped[int]
    name: Mapped[str]
    attachment: Mapped[str] = mapped_column(default="")
    fields: Mapped[list] = mapped_column(JSON)
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, index=True)
    updated_by: Mapped[str] = mapped_column(ForeignKey("users.id"))


class FormTemplateEvent(Base):
    """填表模板的操作记录；模板撤销后记录仍保留，summary 存当时的模板名和页码。"""

    __tablename__ = "form_template_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    template_id: Mapped[str] = mapped_column(index=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str]
    summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(default=now)


class Experience(Base):
    """员工经验。original 是提交人的原文，content 是管理员审核调整后对外发布的内容。"""

    __tablename__ = "experiences"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(default="draft", index=True)
    tags: Mapped[list] = mapped_column(JSON)
    original: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text, default="")
    conflict: Mapped[bool] = mapped_column(default=False)
    conflict_note: Mapped[str] = mapped_column(default="")
    admin_note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now)
    submitted_at: Mapped[str | None]
    published_at: Mapped[str | None]
    # 在对话里由经验卡片提交时记下来源：对话、回答在 transcript 中的位置、该回答里第几张卡片。
    source_conversation_id: Mapped[str | None]
    source_message_index: Mapped[int | None]
    source_ordinal: Mapped[int | None]


class ExperienceChunk(Base):
    """已发布经验的派生片段；发布内容与片段在同一事务内更新。"""

    __tablename__ = "experience_chunks"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    experience_id: Mapped[str] = mapped_column(ForeignKey("experiences.id"), index=True)
    ordinal: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    vector: Mapped[bytes] = mapped_column(LargeBinary)


class ExperienceEvent(Base):
    """经验的操作记录：提交、核实、调整、发布、不发布、下架各一条，保留当时的内容用于追溯。"""

    __tablename__ = "experience_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    experience_id: Mapped[str] = mapped_column(ForeignKey("experiences.id"), index=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str]
    note: Mapped[str] = mapped_column(default="")
    content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(default=now)


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(default="新对话")
    model: Mapped[str]
    updated_at: Mapped[str] = mapped_column(default=now)
    status: Mapped[str] = mapped_column(default="idle")
    history: Mapped[list] = mapped_column(JSON, default=list)
    transcript: Mapped[list] = mapped_column(JSON, default=list)
    pending: Mapped[list] = mapped_column(JSON, default=list)
    requests: Mapped[int] = mapped_column(default=0)
    error: Mapped[str] = mapped_column(default="")
    # 员工自己归档的对话：只影响本人侧边栏的分组，不删除；继续提问时自动取消归档。
    archived: Mapped[bool] = mapped_column(default=False)


class AnswerFeedback(Base):
    """员工对一条回答的点赞或点踩。

    message_index 是回答在会话 transcript 中的位置（transcript 只追加，位置不变）。
    question、context、answer、sources、tools 是第一次反馈时的快照；model、prompt_version、
    index_version 取自生成回答时的记录，上线前的旧回答为空。reasons 存原因代码。
    status：new 待处理、done 已处理、ignored 不处理。用户撤销时，未经管理员处理的直接删除，
    已处理或写过备注的只标 withdrawn，后台保留。
    """

    __tablename__ = "answer_feedback"
    __table_args__ = (UniqueConstraint("conversation_id", "message_index"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=uid)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"))
    message_index: Mapped[int]
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    rating: Mapped[str] = mapped_column(index=True)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    comment: Mapped[str] = mapped_column(Text, default="")
    question: Mapped[str] = mapped_column(Text)
    context: Mapped[list] = mapped_column(JSON)
    answer: Mapped[str] = mapped_column(Text)
    sources: Mapped[list] = mapped_column(JSON)
    tools: Mapped[list] = mapped_column(JSON)
    model: Mapped[str] = mapped_column(default="")
    prompt_version: Mapped[str] = mapped_column(default="")
    index_version: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="new", index=True)
    admin_note: Mapped[str] = mapped_column(Text, default="")
    withdrawn: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[str] = mapped_column(default=now, index=True)
    updated_at: Mapped[str] = mapped_column(default=now)


class AppSetting(Base):
    """管理员在网页上改的全局设置，一项一行，值存 JSON。目前只有新对话页的推荐问题（example_questions）。"""

    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[list] = mapped_column(JSON)
    updated_at: Mapped[str] = mapped_column(default=now)
    updated_by: Mapped[str] = mapped_column(default="")


# 后来加到已有表的列及其补列定义（旧库启动时自动补上）。
ADDED_COLUMNS = {
    "users": {
        "must_change_password": "BOOLEAN NOT NULL DEFAULT 0",
        "disabled": "BOOLEAN NOT NULL DEFAULT 0",
        "created_at": "VARCHAR",
        "last_login_at": "VARCHAR",
    },
    "index_chunks": {"excluded": "BOOLEAN NOT NULL DEFAULT 0"},
    "documents": {"reviewed_at": "VARCHAR", "reviewed_by": "VARCHAR",
                  "reviewed_generation": "VARCHAR"},
    "upload_batches": {"kind": "VARCHAR NOT NULL DEFAULT 'upload'"},
    "conversations": {"archived": "BOOLEAN NOT NULL DEFAULT 0"},
    "experiences": {"source_conversation_id": "VARCHAR", "source_message_index": "INTEGER",
                    "source_ordinal": "INTEGER"},
}


class Database:
    def __init__(self, settings: Settings):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{(settings.data_dir / 'banshi.sqlite3').as_posix()}",
            connect_args={"timeout": 15},
        )

        @event.listens_for(self.engine.sync_engine, "connect")
        def pragmas(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            # WAL 下 NORMAL 不会损坏数据库，只在断电时可能丢最后几次提交；提交不再每次刷盘。
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def create_tables(self):
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            # 旧库补列：create_all 不会给已有表加列。
            for table, added in ADDED_COLUMNS.items():
                columns = {row[1] for row in await connection.exec_driver_sql(f"PRAGMA table_info({table})")}
                for name, ddl in added.items():
                    if name not in columns:
                        await connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    async def initialize(self):
        await self.create_tables()
        async with self.sessions() as session:
            if not await session.scalar(select(User.id).limit(1)):
                session.add(User(username="admin", name="制度管理员", role="admin",
                                 password=password_hash(DEMO_PASSWORD), must_change_password=True))
            await session.execute(delete(Login).where(Login.expires <= time.time()))
            await session.execute(update(Conversation).where(
                Conversation.status == "running"
            ).values(status="interrupted", error="服务重启中断了生成，请重新发送或继续回答。"))
            await session.commit()
