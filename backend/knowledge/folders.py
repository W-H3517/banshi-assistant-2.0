"""资料库目录：新建、改名、移动，按上传文件夹的相对路径建目录，以及制度的显示名。

删除目录和批量移动见 curation.py。
"""

from pathlib import Path

from sqlalchemy import select

from ..db import Document, Folder
from ..indexing.kinds import KINDS, document_kind

MAX_NAME = 100
MAX_TITLE = 200


class FolderError(ValueError):
    """目录操作不成立：名称不合法、重名、移动成环、有文件正在上传到要删除的目录等。"""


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

    async def catalog(self):
        """给模型看的全库文件目录：按目录路径分组列出显示名和文件 id，根目录下的文件放最后。"""
        async with self.db.sessions() as session:
            paths = folder_paths(list(await session.scalars(select(Folder))))
            documents = (await session.execute(
                select(Document.id, Document.title, Document.folder_id))).all()
        groups = {}
        for document in documents:
            groups.setdefault(paths.get(document.folder_id, ""), []).append(document)
        lines = []
        for path in sorted(groups, key=lambda path: (path == "", path)):
            lines.append(f"{path or '根目录'}：")
            lines += [f"- {title}（id {key}）" for key, title, _ in sorted(groups[path], key=lambda d: d.title)]
        return "\n".join(lines)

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

    async def set_kind(self, document_id, kind):
        """改文件类型（决定切分规则）。返回实际类型是否改变：变了要重建这一份才按新规则切分。"""
        if kind not in KINDS:
            raise FolderError("文件类型不存在")
        async with self.upload_lock, self.db.sessions() as session:
            document = await session.get(Document, document_id)
            if document is None:
                raise LookupError("制度不存在")
            changed = document_kind(document.kind, document.filename) != kind
            document.kind = kind
            await session.commit()
            return changed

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
