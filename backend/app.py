import asyncio
import mimetypes
import secrets
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, Field, model_validator
from pydantic_ai.messages import ModelMessagesTypeAdapter
from sqlalchemy import delete, select, update
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

from .access import record_access
from .access import router as access_router
from .agent import create_agent
from .auth import (
    COOKIE,
    SESSION_SECONDS,
    LoginGuard,
    current_user,
    digest,
    is_staff,
    password_problem,
    public_user,
    require_staff,
    session_user,
    set_session_cookie,
)
from .chat import ChatService, detail, owned
from .config import ROOT, Settings
from .db import (
    DEMO_PASSWORD,
    Conversation,
    Database,
    Document,
    Login,
    User,
    check_password,
    password_hash,
)
from .db import now as now_iso
from .examples import router as examples_router
from .experiences import router as experience_router
from .feedback import router as feedback_router
from .feedback import user_feedback
from .forms import router as forms_router
from .images import MAX_IMAGES, find_image, prepare_images
from .indexing import INDEX_VERSION
from .knowledge import FolderError, KnowledgeBase, public_document
from .logging_setup import LoggingRuntime
from .marks import router as marks_router
from .parsing import MAX_FILE_BYTES
from .uploads import MAX_BATCH_FILES, UploadQueue, check_file, clean_name, upload_failure
from .users import router as users_router

UserDep = Annotated[User, Depends(current_user)]
SessionUserDep = Annotated[User, Depends(session_user)]
# 账号不存在时也校验一次密码，响应快慢不暴露账号是否存在。
DUMMY_HASH = password_hash(secrets.token_hex(8))
MAX_SELECTION = 2000
# 页面只加载本站脚本：即使哪天有地方漏了转义，注入的脚本也执行不了、发不出站外。
# Element Plus 用行内样式；pdf.js 用 wasm、worker 和 blob/data 图片。
CSP = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; font-src 'self' data:; worker-src 'self' blob:; connect-src 'self'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")


class Credentials(BaseModel):
    username: Annotated[str, AfterValidator(str.strip)] = Field(max_length=80)
    password: str = Field(max_length=200)


class PasswordChange(BaseModel):
    old_password: str = Field(max_length=200)
    new_password: str = Field(max_length=200)


class FolderBody(BaseModel):
    name: str = Field(max_length=200)
    parent_id: str | None = None


class Selection(BaseModel):
    """勾选的制度和目录：勾选目录代表它下面的全部内容，document_ids 是单独勾选的制度。"""

    document_ids: list[str] = Field(default=[], max_length=MAX_SELECTION)
    folder_ids: list[str] = Field(default=[], max_length=MAX_SELECTION)

    @model_validator(mode="after")
    def not_empty(self):
        if not self.document_ids and not self.folder_ids:
            raise ValueError("请先勾选要操作的制度或目录")
        return self


class Deletion(Selection):
    """contents：勾选目录里的内容 keep 移到上一级（同名目录合并）、delete 一起删除；dry_run 只算不删。"""

    contents: Literal["keep", "delete"] = "keep"
    dry_run: bool = False


class ReviewBody(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=MAX_SELECTION)
    reviewed: bool


class ReindexBody(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=MAX_SELECTION)


class Move(Selection):
    folder_id: str | None = None  # 目标目录，None 为根目录


class DocumentTitle(BaseModel):
    """显示名；留空恢复为原始文件名去掉 .pdf。"""

    title: str = Field(max_length=500)


class BatchBody(BaseModel):
    """folder_id 为放入的目录（None 为根目录）；paths 为所选文件在文件夹中的相对路径。"""

    folder_id: str | None = None
    paths: list[str] = Field(max_length=MAX_BATCH_FILES)


class Digests(BaseModel):
    sha256: list[str] = Field(max_length=MAX_BATCH_FILES)


class ArchiveBody(BaseModel):
    archived: bool


class Turn(BaseModel):
    prompt: str = Field(default="", max_length=12000)
    answers: dict[str, str] = Field(default_factory=dict)
    images: list[str] = Field(default_factory=list)  # data:image/...;base64,... 前端已压缩


async def folder_call(operation):
    """目录相关操作的错误转为 HTTP：不存在 404，名称、重名、正在上传等 422。"""
    try:
        return await operation
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except FolderError as exc:
        raise HTTPException(422, str(exc)) from None


def create_app(settings=None, *, agent_factory=create_agent):
    settings = settings or Settings.load()

    @asynccontextmanager
    async def lifespan(app):
        logs = LoggingRuntime(settings)
        db = Database(settings)
        try:
            await db.initialize()
            app.state.db = db
            app.state.settings = settings
            app.state.login_guard = LoginGuard()
            db.knowledge = await KnowledgeBase.create(db, settings)
            await db.knowledge.check_index()
            await db.knowledge.seed()
            await db.knowledge.backfill_experiences()
            app.state.chat = ChatService(db, settings, agent_factory, logs.instrumentation)
            app.state.uploads = UploadQueue(db.knowledge, settings.data_dir)
            await app.state.uploads.start()
            try:
                yield
            finally:
                await app.state.uploads.close()
                await app.state.chat.close()
                db.knowledge.close()
        finally:
            await db.engine.dispose()
            logs.close()

    # 不提供 /docs、/redoc、/openapi.json：它们不需登录就能列出全部接口。
    app = FastAPI(title="办事助手", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # 列表接口和前端脚本压缩后约为原来的五分之一；PDF 本身已压缩，不再重复压缩。
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6,
                       exclude_content_types=(*DEFAULT_EXCLUDED_CONTENT_TYPES, "application/pdf"))

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        if (request.method not in {"GET", "HEAD", "OPTIONS"} and origin
                and urlsplit(origin).netloc != request.headers.get("host")):
            return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        renewed = getattr(request.state, "renewed_token", None)
        if renewed and COOKIE not in response.headers.get("set-cookie", ""):
            set_session_cookie(response, request, renewed)
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = CSP
        return response

    @app.get("/api/health")
    async def health():
        return {"ok": True, "model_configured": settings.model_ready, "image_input": settings.image_input,
                "max_images": MAX_IMAGES}

    @app.post("/api/login")
    async def login(body: Credentials, request: Request, response: Response):
        guard = app.state.login_guard
        guard.check(body.username, request.client.host)
        async with app.state.db.sessions() as session:
            user = await session.scalar(select(User).where(User.username == body.username))
            valid = await asyncio.to_thread(
                check_password, body.password, user.password if user else DUMMY_HASH,
            )
            if user is None or not valid:
                left = guard.failed(body.username)
                raise HTTPException(401, "账号或密码错误" + (
                    f"，再错 {left} 次将锁定 15 分钟" if 0 < left <= 3 else ""))
            guard.succeeded(body.username)
            if user.disabled:
                raise HTTPException(403, "账号已停用，请联系管理员")
            user.last_login_at = now_iso()
            now = time.time()
            await session.execute(delete(Login).where(Login.expires <= now))
            if body.password == DEMO_PASSWORD:
                user.must_change_password = True
            token = secrets.token_urlsafe(32)
            await session.execute(delete(Login).where(Login.expires < time.time()))
            session.add(Login(token_hash=digest(token), user_id=user.id,
                              expires=now + SESSION_SECONDS))
            await session.commit()
        set_session_cookie(response, request, token)
        return public_user(user)

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        async with app.state.db.sessions() as session:
            await session.execute(delete(Login).where(
                Login.token_hash == digest(request.cookies.get(COOKIE, "")),
            ))
            await session.commit()
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    async def me(user: SessionUserDep):
        return public_user(user)

    @app.post("/api/password")
    async def change_password(body: PasswordChange, request: Request, user: SessionUserDep):
        """修改自己的密码：需原密码；成功后该账号其他浏览器的登录全部失效，本浏览器保留。"""
        if not await asyncio.to_thread(check_password, body.old_password, user.password):
            raise HTTPException(422, "原密码不正确")
        if problem := password_problem(user.username, body.new_password):
            raise HTTPException(422, problem)
        if body.new_password == body.old_password:
            raise HTTPException(422, "新密码不能与原密码相同")
        encoded = await asyncio.to_thread(password_hash, body.new_password)
        async with app.state.db.sessions() as session:
            row = await session.get(User, user.id)
            row.password = encoded
            row.must_change_password = False
            await session.execute(delete(Login).where(
                Login.user_id == user.id, Login.token_hash != request.state.session_hash))
            await session.commit()
        return public_user(row)

    @app.get("/api/documents")
    async def documents(user: UserDep, q: str = ""):
        """资料列表；管理员看到的每份另带人工校验状态 review，以及索引是否为旧版切分规则建立（outdated）。"""
        try:
            documents = await app.state.db.knowledge.documents(q)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if is_staff(user):
            reviews = await app.state.db.knowledge.reviews()
            versions = await app.state.db.knowledge.index_versions()
            documents = [{**doc, "review": reviews[doc["id"]], "outdated": versions[doc["id"]] != INDEX_VERSION}
                         for doc in documents]
        return documents

    @app.get("/api/upload-settings")
    async def upload_settings(user: UserDep):
        """上传前在浏览器里预检用的上限，与后端解析时的检查一致。"""
        require_staff(user, "上传制度")
        return {"max_pages": settings.upload_max_pages, "max_file_bytes": MAX_FILE_BYTES,
                "max_batch_files": MAX_BATCH_FILES}

    @app.get("/api/folders")
    async def folders(user: UserDep):
        return await app.state.db.knowledge.folders()

    @app.post("/api/folders", status_code=201)
    async def create_folder(body: FolderBody, user: UserDep):
        require_staff(user, "管理目录")
        return await folder_call(app.state.db.knowledge.create_folder(body.name, body.parent_id))

    @app.patch("/api/folders/{folder_id}")
    async def update_folder(folder_id: str, body: FolderBody, user: UserDep):
        """改名或移动：name 为新名称，parent_id 为移入的上级目录（None 为根目录）。"""
        require_staff(user, "管理目录")
        return await folder_call(app.state.db.knowledge.update_folder(folder_id, body.name, body.parent_id))

    @app.post("/api/library/deletions")
    async def delete_selection(body: Deletion, user: UserDep):
        """删除勾选的制度和目录（单份、单个目录也走这里），返回删了多少；dry_run 时只返回会删多少。"""
        require_staff(user, "删除制度")
        return await folder_call(app.state.db.knowledge.delete_selection(
            body.document_ids, body.folder_ids, body.contents == "keep", user.id, body.dry_run))

    @app.put("/api/library/review")
    async def review(body: ReviewBody, user: UserDep):
        """标为已校验或取消校验（单份、批量共用），返回这些制度的新状态。"""
        require_staff(user, "标记人工校验")
        return await folder_call(app.state.db.knowledge.set_review(body.document_ids, body.reviewed, user.id))

    @app.post("/api/library/moves")
    async def move_selection(body: Move, user: UserDep):
        require_staff(user, "移动制度")
        await folder_call(app.state.db.knowledge.move_selection(body.document_ids, body.folder_ids, body.folder_id))
        return {"ok": True}

    @app.put("/api/documents/{document_id}/title")
    async def rename_document(document_id: str, body: DocumentTitle, user: UserDep):
        """改显示名：检索结果、引用和资料库里用它；原始文件名和片段不变，无需重建索引。"""
        require_staff(user, "修改制度显示名")
        return {"title": await folder_call(app.state.db.knowledge.rename_document(document_id, body.title))}

    @app.post("/api/documents", status_code=201)
    async def upload(file: UploadFile, user: UserDep, folder_id: Annotated[str | None, Form()] = None):
        require_staff(user, "上传制度")
        filename = clean_name(file.filename)
        raw = await file.read(MAX_FILE_BYTES + 1)
        failure = check_file(filename, raw)
        if failure:
            raise HTTPException(*failure)
        try:
            return await app.state.db.knowledge.upload(filename, raw, user.id, folder_id or None)
        except Exception as exc:  # noqa: BLE001 - 统一转换为上传失败说明
            raise HTTPException(*upload_failure(exc)) from None

    @app.post("/api/documents/existing")
    async def existing_documents(body: Digests, user: UserDep):
        """上传前查重：按文件内容的 SHA-256 返回已在库中的位置。"""
        require_staff(user, "上传制度")
        return await app.state.db.knowledge.locations(body.sha256)

    @app.post("/api/document-batches", status_code=201)
    async def create_batch(body: BatchBody, user: UserDep):
        """登记要上传的文件清单并建好目录；之后逐份 PUT 文件，后台逐份解析。"""
        require_staff(user, "上传制度")
        try:
            return await app.state.uploads.create(user.id, body.folder_id, body.paths)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.put("/api/document-batches/{batch_id}/items/{item_id}")
    async def upload_batch_file(batch_id: str, item_id: str, file: UploadFile, user: UserDep):
        require_staff(user, "上传制度")
        raw = await file.read(MAX_FILE_BYTES + 1)
        try:
            return await app.state.uploads.receive(batch_id, item_id, raw)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/document-batches/{batch_id}/retry")
    async def retry_batch(batch_id: str, user: UserDep):
        require_staff(user, "上传制度")
        return {"count": await app.state.uploads.retry(batch_id)}

    @app.post("/api/library/reindex", status_code=201)
    async def reindex_documents(body: ReindexBody, user: UserDep):
        """用库里保存的原 PDF 重建所选制度的索引：排进解析队列，返回的批次和上传批次一样查进度。"""
        require_staff(user, "重建索引")
        try:
            return await app.state.uploads.create_reindex(user.id, body.document_ids)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/document-batches")
    async def upload_batches(user: UserDep):
        """最近的批量上传记录，新的在前。"""
        require_staff(user, "查看上传记录")
        return await app.state.uploads.batches()

    @app.get("/api/document-batches/{batch_id}")
    async def upload_batch_status(batch_id: str, user: UserDep):
        require_staff(user, "查看上传记录")
        batch = await app.state.uploads.batch(batch_id)
        if batch is None:
            raise HTTPException(404, "上传记录不存在")
        return batch

    @app.get("/api/documents/{document_id}")
    async def document(document_id: str, user: UserDep):
        async with app.state.db.sessions() as session:
            doc = await session.get(Document, document_id)
        if doc is None:
            raise HTTPException(404, "制度不存在")
        return public_document(doc)

    async def document_title(document_id):
        async with app.state.db.sessions() as session:
            title = await session.scalar(select(Document.title).where(Document.id == document_id))
        if title is None:
            raise HTTPException(404, "制度不存在")
        return title

    @app.get("/api/documents/{document_id}/chunk-preview")
    async def chunk_preview(document_id: str, user: UserDep):
        """片段正文就是制度全文，和原件一样记访问、限频率。"""
        await record_access(app.state.db, user, document_id, await document_title(document_id), "text")
        preview = await app.state.db.knowledge.preview(document_id, is_staff(user))
        if preview is None:
            raise HTTPException(404, "制度不存在")
        return preview

    @app.get("/api/documents/{document_id}/file")
    async def original_pdf(document_id: str, user: UserDep):
        await record_access(app.state.db, user, document_id, await document_title(document_id), "file")
        async with app.state.db.sessions() as session:
            raw = await session.scalar(select(Document.original).where(Document.id == document_id))
        if raw is None:
            raise HTTPException(404, "制度不存在")
        return Response(raw, media_type="application/pdf", headers={
            "Content-Disposition": 'inline; filename="document.pdf"',
            "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/conversations")
    async def conversations(user: UserDep):
        async with app.state.db.sessions() as session:
            rows = await session.scalars(select(Conversation).where(
                Conversation.user_id == user.id,
            ).order_by(Conversation.updated_at.desc()))
            return [{key: getattr(row, key) for key in ("id", "title", "status", "updated_at", "archived")}
                    for row in rows]

    @app.post("/api/conversations", status_code=201)
    async def new_conversation(user: UserDep):
        row = Conversation(user_id=user.id, model=settings.conversation_model)
        async with app.state.chat.lifecycle_lock, app.state.db.sessions() as session:
            session.add(row)
            await session.commit()
        return {**detail(row), "feedback": {}}

    @app.get("/api/conversations/{conversation_id}")
    async def conversation(conversation_id: str, user: UserDep):
        row = await owned(app.state.db, conversation_id, user.id)
        return {**detail(row), "feedback": await user_feedback(app.state.db, row.id)}

    @app.post("/api/conversations/{conversation_id}/turn")
    async def turn(conversation_id: str, body: Turn, user: UserDep):
        if any(len(value) > 12000 for value in body.answers.values()):
            raise HTTPException(422, "回答过长")
        # 解码和压缩图片占 CPU，放到线程里做，不阻塞其他请求。
        images = await asyncio.to_thread(prepare_images, body.images) if body.images else []
        stream = await app.state.chat.start(user, conversation_id, body.prompt, body.answers, images)
        return StreamingResponse(stream, media_type="text/event-stream", headers={
            "X-Accel-Buffering": "no", "Cache-Control": "no-cache",
        })

    @app.get("/api/conversations/{conversation_id}/images/{image_id}")
    async def conversation_image(conversation_id: str, image_id: str, user: UserDep):
        """提问时附带的图片：存在会话历史里，只有会话本人能取。"""
        row = await owned(app.state.db, conversation_id, user.id)
        image = find_image(ModelMessagesTypeAdapter.validate_python(row.history), image_id)
        if image is None:
            raise HTTPException(404, "图片不存在")
        return Response(image.data, media_type=image.media_type, headers={
            "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
        })

    @app.post("/api/conversations/{conversation_id}/archive")
    async def archive(conversation_id: str, body: ArchiveBody, user: UserDep):
        """归档或取消归档自己的对话；正在生成的对话要等这一轮结束。"""
        await owned(app.state.db, conversation_id, user.id)
        async with app.state.db.sessions.begin() as session:
            changed = await session.execute(update(Conversation).where(
                Conversation.id == conversation_id, Conversation.status != "running",
            ).values(archived=body.archived))
        if changed.rowcount != 1:
            raise HTTPException(409, "对话正在生成，等这一轮结束后再归档")
        return {"ok": True}

    @app.post("/api/conversations/{conversation_id}/stop")
    async def stop(conversation_id: str, user: UserDep):
        await owned(app.state.db, conversation_id, user.id)
        await app.state.chat.stop(conversation_id)
        return {"ok": True}

    app.include_router(access_router)
    app.include_router(experience_router)
    app.include_router(feedback_router)
    app.include_router(marks_router)
    app.include_router(forms_router)
    app.include_router(users_router)
    app.include_router(examples_router)

    frontend = ROOT / "frontend/dist"
    if frontend.exists():
        # Windows 的 MIME 注册表可能将 .mjs 识别为 text/plain，导致 PDF worker 无法加载。
        mimetypes.add_type("text/javascript", ".mjs")
        mimetypes.add_type("application/wasm", ".wasm")
        app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")
    return app
