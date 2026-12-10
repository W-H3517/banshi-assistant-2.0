"""资料库目录：新建、改名、移动、删除空目录，按上传文件夹的相对路径建目录，以及制度的显示名。"""

from pathlib import Path

from sqlalchemy import func, select

from ..db import Document, Folder, UploadItem

MAX_NAME = 100
MAX_TITLE = 200
ACTIVE_UPLOADS = ("waiting", "queued", "parsing")


class FolderError(ValueError):
    """目录操作不成立：名称不合法、重名、移动成环、目录非空等。"""


def clean_folder_name(name):
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise FolderError("目录名不能为空，也不能包含 / 或 \\")
    if len(name) > MAX_NAME:
        raise FolderError(f"目录名不能超过 {MAX_NAME} 个字")
    return name


def default_title(filename):
    """默认显示名：原始文件名去掉 .pdf。"""
    return Path(filename).stem


def clean_title(title):
    title = " ".join((title or "").split())
    if "/" in title or "\\" in title:
        raise FolderError("显示名不能包含 / 或 \\")
    if len(title) > MAX_TITLE:
        raise FolderError(f"显示名不能超过 {MAX_TITLE} 个字")
    return title


def public_folder(folder):
    return {"id": folder.id, "parent_id": folder.parent_id, "name": folder.name}


def folder_paths(folders):
    """目录 ID → 从根开始的完整路径（以 / 分隔）。"""
    by_id = {folder.id: folder for folder in folders}
    paths = {}

    def path(key):
        if key not in paths:
            folder = by_id[key]
            paths[key] = folder.name if folder.parent_id is None else f"{path(folder.parent_id)}/{folder.name}"
        return paths[key]

    for key in by_id:
        path(key)
    return paths


async def find_child(session, parent_id, name):
    return await session.scalar(select(Folder).where(
        Folder.parent_id.is_(None) if parent_id is None else Folder.parent_id == parent_id,
        Folder.name == name))


async def require_folder(session, folder_id):
    if folder_id is not None and await session.get(Folder, folder_id) is None:
        raise LookupError("目录不存在")


class Folders:
    async def folders(self):
        async with self.db.sessions() as session:
            rows = await session.scalars(select(Folder).order_by(Folder.name))
            return [public_folder(folder) for folder in rows]

    async def create_folder(self, name, parent_id):
        name = clean_folder_name(name)
        async with self.upload_lock, self.db.sessions() as session:
            await require_folder(session, parent_id)
            if await find_child(session, parent_id, name):
                raise FolderError(f"该目录下已有“{name}”")
            folder = Folder(name=name, parent_id=parent_id)
            session.add(folder)
            await session.commit()
            return public_folder(folder)

    async def update_folder(self, folder_id, name, parent_id):
        """改名或移动目录；不能移到自己或自己的下级目录中。"""
        name = clean_folder_name(name)
        async with self.upload_lock, self.db.sessions() as session:
            folder = await session.get(Folder, folder_id)
            if folder is None:
                raise LookupError("目录不存在")
            await require_folder(session, parent_id)
            ancestor = parent_id
            while ancestor is not None:
                if ancestor == folder_id:
                    raise FolderError("不能把目录移到它自己或它的下级目录中")
                ancestor = (await session.get(Folder, ancestor)).parent_id
            existing = await find_child(session, parent_id, name)
            if existing is not None and existing.id != folder_id:
                raise FolderError(f"目标目录下已有“{name}”")
            folder.name, folder.parent_id = name, parent_id
            await session.commit()
            return public_folder(folder)

    async def delete_folder(self, folder_id):
        """只删除空目录：没有下级目录、制度，也没有正在上传到这里的文件。"""
        async with self.upload_lock, self.db.sessions() as session:
            folder = await session.get(Folder, folder_id)
            if folder is None:
                raise LookupError("目录不存在")
            dirs = await session.scalar(select(func.count()).where(Folder.parent_id == folder_id))
            docs = await session.scalar(select(func.count()).where(Document.folder_id == folder_id))
            if dirs or docs:
                parts = "、".join(filter(None, (docs and f"{docs} 份制度", dirs and f"{dirs} 个下级目录")))
                raise FolderError(f"目录下还有 {parts}，不能删除，请先移走或删除")
            if await session.scalar(select(UploadItem.id).where(
                    UploadItem.folder_id == folder_id, UploadItem.status.in_(ACTIVE_UPLOADS)).limit(1)):
                raise FolderError("有文件正在上传到该目录，请等上传和解析结束后再删除")
            await session.delete(folder)
            await session.commit()

    async def move_document(self, document_id, folder_id):
        async with self.upload_lock, self.db.sessions() as session:
            document = await session.get(Document, document_id)
            if document is None:
                raise LookupError("制度不存在")
            await require_folder(session, folder_id)
            document.folder_id = folder_id
            await session.commit()

    async def rename_document(self, document_id, title):
        """改显示名；原始文件名不变。留空恢复为原始文件名去掉 .pdf；同一目录下不能重名。"""
        async with self.upload_lock, self.db.sessions() as session:
            document = await session.get(Document, document_id)
            if document is None:
                raise LookupError("制度不存在")
            title = clean_title(title) or default_title(document.filename)
            same = await session.scalar(select(Document.id).where(
                Document.folder_id.is_(None) if document.folder_id is None
                else Document.folder_id == document.folder_id,
                Document.title == title, Document.id != document_id).limit(1))
            if same:
                raise FolderError(f"该目录下已有显示名为“{title}”的制度")
            document.title = title
            await session.commit()
            return title

    @staticmethod
    async def ensure_path(session, parent_id, names):
        """在 parent_id 下按 names 逐级找到或新建目录，返回最末一级的 ID；同名目录合并。"""
        for name in names:
            folder = await find_child(session, parent_id, name)
            if folder is None:
                folder = Folder(name=name, parent_id=parent_id)
                session.add(folder)
                await session.flush()
            parent_id = folder.id
        return parent_id

    async def locations(self, digests):
        """内容指纹 → 已在库中的位置，只返回库里已有的。"""
        async with self.db.sessions() as session:
            documents = list(await session.scalars(select(Document).where(Document.sha256.in_(digests))))
            paths = folder_paths(list(await session.scalars(select(Folder))))
        return {doc.sha256: f"{paths[doc.folder_id]}/{doc.title}" if doc.folder_id else doc.title
                for doc in documents}

    @staticmethod
    async def location(session, document):
        """制度所在位置，如“人事/考勤/请假管理办法”；在根目录时只有标题。"""
        if document.folder_id is None:
            return document.title
        paths = folder_paths(list(await session.scalars(select(Folder))))
        return f"{paths[document.folder_id]}/{document.title}"
