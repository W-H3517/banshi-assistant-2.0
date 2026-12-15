"""整理制度库：按勾选的制度和目录删除、移动。

勾选的目录代表它下面的全部内容；document_ids 是单独勾选的制度。
删除先算计划：试删（dry_run）只返回计划摘要，执行时在维护锁内重新算一次计划再照着写库，
确认框里看到的就是实际会发生的。勾选目录里的内容按 keep 处理：为真时移到最近一个不被删除的
上级目录，同名目录合并；为假时一起删除。
"""

from dataclasses import dataclass

from sqlalchemy import distinct, func, select

from ..db import ChunkMark, Document, DocumentEvent, Folder, FormTemplate, UploadItem
from .folders import FolderError, folder_paths
from .library import purge_documents

ACTIVE_UPLOADS = ("waiting", "queued", "parsing")
ROOT_LABEL = "根目录"
MISSING = "要操作的制度或目录已不存在，请刷新后重试"


class Tree:
    """一次操作内的目录和制度（数据库对象）；移动时直接改 parent_id、folder_id，提交时写库。"""

    def __init__(self, folders, documents):
        self.folders = {folder.id: folder for folder in folders}
        self.documents = {document.id: document for document in documents}
        self.paths = folder_paths(folders)

    @classmethod
    async def load(cls, session):
        return cls(list(await session.scalars(select(Folder))), list(await session.scalars(select(Document))))

    def check(self, document_ids, folder_ids):
        if not set(document_ids) <= self.documents.keys() or not set(folder_ids) <= self.folders.keys():
            raise LookupError(MISSING)

    def child_folders(self, parent_id):
        return [folder for folder in self.folders.values() if folder.parent_id == parent_id]

    def documents_in(self, folder_id):
        return [document for document in self.documents.values() if document.folder_id == folder_id]

    def subtree(self, folder_id):
        """folder_id 及其全部下级目录的 ID，上级在前。"""
        ids = [folder_id]
        for key in ids:
            ids.extend(folder.id for folder in self.child_folders(key))
        return ids

    def depth(self, folder_id):
        depth = 0
        while folder_id is not None:
            folder_id, depth = self.folders[folder_id].parent_id, depth + 1
        return depth

    def path(self, folder_id):
        return self.paths[folder_id] if folder_id else ROOT_LABEL

    def location(self, document):
        return f"{self.paths[document.folder_id]}/{document.title}" if document.folder_id else document.title

    def survivor(self, folder_id, doomed):
        """folder_id 自己或最近一个不在 doomed 里的上级目录；None 为根目录。"""
        while folder_id in doomed:
            folder_id = self.folders[folder_id].parent_id
        return folder_id

    def place(self, folder, parent_id, doomed):
        """把目录移到 parent_id 下；那里已有同名目录时把内容合并进去，返回合并后要删掉的目录（上级在前）。"""
        same = next((other for other in self.child_folders(parent_id) if other.name == folder.name
                     and other.id != folder.id and other.id not in doomed), None)
        if same is None:
            folder.parent_id = parent_id
            return []
        for document in self.documents_in(folder.id):
            document.folder_id = same.id
        merged = [folder.id]
        for child in self.child_folders(folder.id):
            merged += self.place(child, same.id, doomed)
        return merged


@dataclass
class DeletionPlan:
    documents: list  # 要删除的制度
    folders: list  # 要删除的目录 ID，下级在前
    contents: int  # 勾选目录里（含各级下级目录）没有单独勾选的制度份数
    subfolders: int  # 勾选目录里没有勾选的下级目录数
    targets: list  # keep 时内容移入的目录路径
    blocked: str  # 有文件正在上传到这些目录时的说明；为空表示可以删除


async def plan_deletion(session, tree, document_ids, folder_ids, keep):
    tree.check(document_ids, folder_ids)
    selected = set(folder_ids)
    inside = {key for folder_id in selected for key in tree.subtree(folder_id)}
    contents = [doc for doc in tree.documents.values() if doc.folder_id in inside and doc.id not in document_ids]
    doomed = selected if keep else inside
    documents = [tree.documents[key] for key in dict.fromkeys(document_ids)] + ([] if keep else contents)
    targets = []
    if keep:
        targets = list(dict.fromkeys(
            tree.path(tree.survivor(folder_id, doomed)) for folder_id in selected
            if any(doc.folder_id == folder_id for doc in contents)
            or any(child.id not in doomed for child in tree.child_folders(folder_id))))
    busy = await session.scalar(select(UploadItem.folder_id).where(
        UploadItem.folder_id.in_(inside), UploadItem.status.in_(ACTIVE_UPLOADS)).limit(1))
    blocked = f"有文件正在上传到“{tree.path(busy)}”，请等上传和解析结束后再删除" if busy else ""
    return DeletionPlan(documents, sorted(doomed, key=tree.depth, reverse=True), len(contents),
                        len(inside - selected), targets, blocked)


async def count_documents(session, column, document_ids):
    return await session.scalar(select(func.count(distinct(column))).where(column.in_(document_ids)))


class Curation:
    async def delete_selection(self, document_ids, folder_ids, keep, actor_id, dry_run):
        """删除勾选的制度和目录，返回计划摘要；dry_run 为真时只算不删。"""
        if dry_run:
            async with self.db.sessions() as session:
                return await self._delete(session, document_ids, folder_ids, keep, actor_id, dry_run)
        async with self.upload_lock, self.db.sessions() as session:
            result = await self._delete(session, document_ids, folder_ids, keep, actor_id, dry_run)
        self.term_cache.clear()
        return result

    async def _delete(self, session, document_ids, folder_ids, keep, actor_id, dry_run):
        tree = await Tree.load(session)
        plan = await plan_deletion(session, tree, document_ids, folder_ids, keep)
        ids = [doc.id for doc in plan.documents]
        summary = {
            "documents": len(ids), "folders": len(plan.folders), "contents": plan.contents,
            "subfolders": plan.subfolders, "targets": plan.targets, "blocked": plan.blocked,
            "marked": await count_documents(session, ChunkMark.document_id, ids),
            "templated": await count_documents(session, FormTemplate.document_id, ids),
            "reviewed": sum(1 for doc in plan.documents if doc.reviewed_at),
        }
        if dry_run:
            return summary
        if plan.blocked:
            raise FolderError(plan.blocked)
        doomed = set(plan.folders)
        merged = []
        if keep:
            for folder_id in plan.folders:
                target = tree.survivor(folder_id, doomed)
                for document in tree.documents_in(folder_id):
                    document.folder_id = target
                for child in tree.child_folders(folder_id):
                    if child.id not in doomed:
                        merged += tree.place(child, target, doomed)
        session.add_all(DocumentEvent(document_id=doc.id, title=tree.location(doc), action="delete",
                                      actor_id=actor_id) for doc in plan.documents)
        await purge_documents(session, ids)
        # 合并掉的目录已清空，先删；其余按下级在前的顺序删，不违反上级目录外键。
        for folder_id in [*reversed(merged), *plan.folders]:
            await session.delete(tree.folders[folder_id])
            await session.flush()
        await session.commit()
        return summary

    async def move_selection(self, document_ids, folder_ids, target_id):
        """把勾选的制度和目录移到 target_id（None 为根目录）；目标下已有同名目录时不移动。"""
        async with self.upload_lock, self.db.sessions() as session:
            tree = await Tree.load(session)
            tree.check(document_ids, folder_ids)
            if target_id is not None and target_id not in tree.folders:
                raise LookupError("目标目录不存在")
            moving = [tree.folders[key] for key in dict.fromkeys(folder_ids)]
            names = {folder.name for folder in tree.child_folders(target_id) if folder.id not in folder_ids}
            for folder in moving:
                ancestor = target_id
                while ancestor is not None:
                    if ancestor == folder.id:
                        raise FolderError("不能把目录移到它自己或它的下级目录中")
                    ancestor = tree.folders[ancestor].parent_id
                if folder.name in names:
                    raise FolderError(f"“{tree.path(target_id)}”下已有“{folder.name}”")
                names.add(folder.name)
            for folder in moving:
                folder.parent_id = target_id
            for key in document_ids:
                tree.documents[key].folder_id = target_id
            await session.commit()
